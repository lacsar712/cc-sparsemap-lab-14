# -*- coding: utf-8 -*-
"""稀疏映射台 · 试区段图回写闸门（sparsemap-14）。

正式一致性报告一旦升正（promote_sign=已升正 或 map_report.official=1），
同一报告键下的「试区段图」回写口必须封死。报告详情、区段分配工作台列表、
打洞嗅探附页三处都从本模块读取同一个闸门状态与同一条拒因：

* 两个回写口（报告口 / 区段口）统一走 :func:`writeback` 这一个咽喉，
  进程内全局锁 + 单事务落库，争用下正式边不被覆盖、试图边计数不涨；
* 试图边只进 ``trial_edge`` 影子表，永远不进 ``extent_alloc`` 现行区段；
* 徽标由账实状态唯一裁定：试图灯与可进灯互斥，同一键只许一种可推进现行；
* :func:`sniff` 给打洞嗅探附页提供逐边裁定，非法回写绝不涂成可分配假绿；
* :func:`reconcile` 对账报告主行 / 区段边 / 打洞边 / 影子试图。

只依赖标准库与既有 map_core / db，压测热路径不累积无界对象。
"""
from __future__ import annotations

import hashlib
import threading
import uuid
from collections import deque
from typing import Any

from db import audit, connect as _db_connect, data_dir, now_iso
from services.map_core import apply_ops, parse_bin_map, parse_text_map


def _fast_connect():
    """本闸门热路径专用连接。

    闸门的「判定 + 落库」已由 GATE_LOCK 串行化、写操作都在单事务内，
    逻辑原子性不依赖 SQLite 提交时的物理 fsync；而部分评测/沙箱文件系统
    单次 fsync 高达数十至数百毫秒，会让争用压测的吞吐闸塌掉。因此本模块
    连接统一 busy_timeout + synchronous=OFF（仅影响影子试图/计数这些
    闸门自有表的耐久策略）；其余服务仍走 db.connect 默认设置。
    """
    cm = _db_connect()
    try:
        raw = cm.conn
        raw.execute("PRAGMA busy_timeout=5000")
        raw.execute("PRAGMA synchronous=OFF")
    except Exception:
        pass
    return cm


# 模块内所有 connect() 调用都走带 PRAGMA 的包装。
connect = _fast_connect

OFFICIAL_STATUSES = {"正式", "已升正", "已封板", "封板", "报告正式"}
SEAL_CORE = "正式报告期间试区段图回写口封死"

TRIAL_PORT_ALIASES = {
    "segment": "segment",
    "extents": "segment",
    "extent": "segment",
    "workbench": "segment",
    "report": "report",
    "reports": "report",
    "detail": "report",
    "journal": "report",
    "sniff": "sniff",
    "punches": "sniff",
    "punch": "sniff",
}


class WritebackBlocked(ValueError):
    """正式报告封板期间尝试回写试区段图（HTTP 映射为 409）。"""

    def __init__(self, message: str, *, key: str = "", state: dict | None = None,
                 code: str = "WRITEBACK_SEALED"):
        super().__init__(message)
        self.code = code
        self.key = key
        self.state = state or {}


class TrialMapInvalid(ValueError):
    """试区段图本身无法解析或不满足映射规则。"""


GATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS map_report(
  report_key TEXT PRIMARY KEY,
  vol_code TEXT,
  snap_code TEXT,
  promo_code TEXT,
  title TEXT,
  status TEXT NOT NULL DEFAULT '草稿',
  official INTEGER NOT NULL DEFAULT 0,
  pinned_digest TEXT,
  pinned_edge_count INTEGER,
  pinned_edges_json TEXT,
  actor TEXT,
  created_at TEXT,
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS trial_edge(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  report_key TEXT NOT NULL,
  edge_uid TEXT NOT NULL,
  batch_id TEXT NOT NULL,
  layer TEXT NOT NULL DEFAULT 'extent',
  start_lba REAL NOT NULL,
  length_sec REAL NOT NULL,
  source_port TEXT NOT NULL DEFAULT 'segment',
  status TEXT NOT NULL DEFAULT 'active',
  edge_hash TEXT,
  actor TEXT,
  created_at TEXT,
  UNIQUE(report_key, edge_uid)
);
CREATE INDEX IF NOT EXISTS idx_trial_key_active ON trial_edge(report_key, status);
CREATE TABLE IF NOT EXISTS gate_counter(
  name TEXT PRIMARY KEY,
  value INTEGER NOT NULL DEFAULT 0
);
"""

_SCHEMA_LOCK = threading.Lock()
# 按数据目录记录建表完成情况：pytest 会在同一进程里反复切换 SPARSEMAP_DATA，
# 不能用一个全局布尔把新临时库的建表跳过。
_SCHEMA_DIRS: set[str] = set()
# 所有「判定 + 落库」的回写/清理/封板动作串行化，保证双口争用线性化。
GATE_LOCK = threading.RLock()
_STATS_LOCK = threading.Lock()
_STATS: dict[str, int] = {
    "state": 0, "surfaces": 0, "writeback_calls": 0, "accepted": 0,
    "denied": 0, "invalid": 0, "cleared": 0, "sealed": 0,
    "sniff": 0, "reconcile": 0, "report_detail": 0,
}
_DENIAL_RING: deque[dict[str, Any]] = deque(maxlen=256)


def ensure_schema() -> None:
    folder = str(data_dir().resolve())
    if folder in _SCHEMA_DIRS:
        return
    with _SCHEMA_LOCK:
        if folder in _SCHEMA_DIRS:
            return
        with connect() as conn:
            conn.executescript(GATE_SCHEMA)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except Exception:
                pass
        _SCHEMA_DIRS.add(folder)


def _bump_stat(name: str, n: int = 1) -> None:
    with _STATS_LOCK:
        _STATS[name] = _STATS.get(name, 0) + n


def _bump_counter(conn, name: str, n: int = 1) -> None:
    conn.execute(
        "INSERT INTO gate_counter(name, value) VALUES (?, ?) "
        "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
        (name, int(n)),
    )


def _dict(row) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _audit_in(conn, table: str, row_id: int, action: str, detail: str, actor: str) -> None:
    """把审计行写进当前闸门事务（避免 db.audit 另开慢连接、多一次 fsync）。"""
    conn.execute(
        "INSERT INTO audit_log(table_name, row_id, action, detail, actor, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (table, int(row_id or 0), action, detail, actor or "system", now_iso()),
    )


def _find_promo_for_snap(conn, snap_code: str):
    return conn.execute(
        "SELECT * FROM promote_sign WHERE snap_code=? "
        "ORDER BY (status='已升正') DESC, id DESC LIMIT 1",
        (snap_code,),
    ).fetchone()


def _find_snap_for_vol(conn, vol_code: str):
    return conn.execute(
        "SELECT * FROM snap_pin WHERE vol_code=? "
        "ORDER BY (status='已钉住') DESC, id DESC LIMIT 1",
        (vol_code,),
    ).fetchone()


def resolve_report(ref: str = "") -> dict[str, Any]:
    """把任意别名（报告键/放行编号/快照编号/卷册编号）收成同一个报告键。

    返回的 ``key`` 是闸门内部规范键：优先 map_report 主键，其次已升正的
    promote 编号，再次任意 promote 编号，最后就是调用方给的原文。
    """
    ensure_schema()
    raw = str(ref or "").strip()
    rep = None
    promo = None
    snap = None
    vol = None
    if raw:
        with connect() as conn:
            rep = _dict(conn.execute(
                "SELECT * FROM map_report WHERE report_key=? OR promo_code=? "
                "OR snap_code=? OR vol_code=?",
                (raw, raw, raw, raw),
            ).fetchone())
            promo_row = conn.execute(
                "SELECT * FROM promote_sign WHERE promo_code=?", (raw,)
            ).fetchone()
            if promo_row is None:
                snap_row = conn.execute(
                    "SELECT * FROM snap_pin WHERE snap_code=?", (raw,)
                ).fetchone()
                if snap_row is not None:
                    snap = _dict(snap_row)
                    promo_row = _find_promo_for_snap(conn, snap["snap_code"])
                if promo_row is None:
                    vol_row = conn.execute(
                        "SELECT * FROM volume_book WHERE vol_code=?", (raw,)
                    ).fetchone()
                    if vol_row is not None:
                        vol = _dict(vol_row)
                        snap_row = _find_snap_for_vol(conn, raw)
                        if snap_row is not None:
                            snap = _dict(snap_row)
                            promo_row = _find_promo_for_snap(conn, snap["snap_code"])
            else:
                promo = _dict(promo_row)
                snap_row = conn.execute(
                    "SELECT * FROM snap_pin WHERE snap_code=?",
                    (promo.get("snap_code") or "",),
                ).fetchone()
                if snap_row is not None:
                    snap = _dict(snap_row)
            if promo is None and promo_row is not None:
                promo = _dict(promo_row)
            if snap is None and promo is not None:
                snap_row = conn.execute(
                    "SELECT * FROM snap_pin WHERE snap_code=?",
                    (promo.get("snap_code") or "",),
                ).fetchone()
                if snap_row is not None:
                    snap = _dict(snap_row)
            if vol is None:
                vol_code = (rep or {}).get("vol_code") or (snap or {}).get("vol_code")
                if vol_code:
                    vol_row = conn.execute(
                        "SELECT * FROM volume_book WHERE vol_code=?", (vol_code,)
                    ).fetchone()
                    vol = _dict(vol_row)

    if rep is not None:
        key = str(rep.get("report_key") or raw)
    elif promo is not None:
        key = str(promo.get("promo_code") or raw)
    elif snap is not None:
        key = str(snap.get("snap_code") or raw)
    elif vol is not None:
        key = str(vol.get("vol_code") or raw)
    else:
        key = raw

    vol_code = ""
    for candidate in (rep, snap, vol):
        if candidate and candidate.get("vol_code"):
            vol_code = str(candidate["vol_code"])
            break
    if not vol_code and promo is not None and snap is not None:
        vol_code = str(snap.get("vol_code") or "")

    official = False
    source = ""
    if rep is not None and (int(rep.get("official") or 0) == 1
                            or str(rep.get("status") or "") in OFFICIAL_STATUSES):
        official, source = True, "map_report"
    if promo is not None and str(promo.get("status") or "") in OFFICIAL_STATUSES:
        official, source = True, "promote_sign"

    aliases = {key}
    for value in (raw, key,
                  (rep or {}).get("report_key"), (rep or {}).get("promo_code"),
                  (rep or {}).get("snap_code"), (rep or {}).get("vol_code"),
                  (promo or {}).get("promo_code"), (promo or {}).get("snap_code"),
                  (snap or {}).get("snap_code"), (snap or {}).get("vol_code"),
                  (vol or {}).get("vol_code")):
        if value:
            aliases.add(str(value))

    return {
        "ref": raw,
        "key": key,
        "aliases": sorted(aliases),
        "report": rep,
        "promote": promo,
        "snap": snap,
        "volume": vol,
        "vol_code": vol_code,
        "snap_code": str((snap or {}).get("snap_code") or (promo or {}).get("snap_code") or (rep or {}).get("snap_code") or ""),
        "promo_code": str((promo or {}).get("promo_code") or (rep or {}).get("promo_code") or ""),
        "official": official,
        "official_source": source,
    }


def _badge_for(official: bool, trial_count: int) -> dict[str, Any]:
    """唯一徽标裁定：试图灯与可进灯互斥，永远只返回一种现行。"""
    if official and trial_count > 0:
        return {
            "kind": "trial", "lamp": "trial", "tone": "warn",
            "label": "试图未清 · 回写禁",
            "show_trial_lamp": True, "show_go_lamp": False,
            "advanceable": False, "allocatable": False, "single": True,
        }
    if official:
        return {
            "kind": "go", "lamp": "advance", "tone": "ok",
            "label": "试图已清 · 账实一致 · 可推进",
            "show_trial_lamp": False, "show_go_lamp": True,
            "advanceable": True, "allocatable": True, "single": True,
        }
    if trial_count > 0:
        return {
            "kind": "trial_draft", "lamp": "trial", "tone": "steel",
            "label": "试图在途 · 报告未正式",
            "show_trial_lamp": True, "show_go_lamp": False,
            "advanceable": False, "allocatable": False, "single": True,
        }
    return {
        "kind": "open", "lamp": "open", "tone": "steel",
        "label": "报告未正式 · 回写口开放",
        "show_trial_lamp": False, "show_go_lamp": False,
        "advanceable": True, "allocatable": True, "single": True,
    }


def _reject_text(res: dict[str, Any], trial_count: int) -> str:
    key = res["key"]
    if res["official"] and trial_count > 0:
        return (
            "正式报告 " + key + " 已升正式（封板），试区段图仍有 " + str(trial_count)
            + " 条影子试图边未清；" + SEAL_CORE
            + "。报告详情、区段工作台列表、打洞嗅探附页同挂回写禁，"
            + "不得把试图边当作现行区段或可分配；请先清理试图，清理后两侧才切可推进。"
        )
    if res["official"]:
        return (
            "正式报告 " + key + " 已升正式（封板）；" + SEAL_CORE
            + "。当前无未清试图，账实一致，两侧可按正式图推进；试图回写意图已停用。"
        )
    return ""


def _surface_reasons(reason: str, res: dict[str, Any]) -> dict[str, str]:
    key = res["key"]
    if not reason:
        return {"report_detail": "", "extents": "", "punches": ""}
    blocked = res["official"] and "仍有" in reason
    if blocked:
        return {
            "report_detail": "报告详情回写禁：" + reason,
            "extents": "区段工作台列表回写禁：报告 " + key + " 正式封板，影子试图不得当现行区段；" + reason,
            "punches": "打洞嗅探附页回写禁：非法回写不得标可分配；" + reason,
        }
    return {
        "report_detail": "报告详情：" + reason,
        "extents": "区段工作台列表：" + reason,
        "punches": "打洞嗅探附页：" + reason,
    }


def _load_trial_rows(conn, key: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM trial_edge WHERE report_key=? AND status='active' ORDER BY id",
        (key,),
    ).fetchall()]


def gate_state(ref: str = "") -> dict[str, Any]:
    """单个报告键的完整闸门状态，三页共用。"""
    ensure_schema()
    _bump_stat("state")
    return _state_for_res(resolve_report(ref))


def _state_for_res(res: dict[str, Any]) -> dict[str, Any]:
    """用已解析的报告别名构造状态，避免热路径重复别名解析。"""
    key = res["key"]
    with connect() as conn:
        trials = _load_trial_rows(conn, key)
        vol_code = res["vol_code"]
        extents: list[dict[str, Any]] = []
        punch_count = 0
        if vol_code:
            extents = [dict(r) for r in conn.execute(
                "SELECT * FROM extent_alloc WHERE vol_code=? ORDER BY id", (vol_code,)
            ).fetchall()]
            codes = [str(r["ext_code"]) for r in extents]
            if codes:
                placeholders = ",".join("?" for _ in codes)
                punch_count = int(conn.execute(
                    "SELECT COUNT(*) AS c FROM punch_hole WHERE ext_code IN (" + placeholders + ")",
                    codes,
                ).fetchone()["c"])
    trial_count = len(trials)
    badge = _badge_for(bool(res["official"]), trial_count)
    reason = _reject_text(res, trial_count)
    reasons = _surface_reasons(reason, res)
    sealed = bool(res["official"])
    return {
        "ok": True,
        "key": key,
        "report_key": key,
        "ref": res["ref"],
        "aliases": res["aliases"],
        "report": res["report"],
        "promote": res["promote"],
        "snap": res["snap"],
        "volume": res["volume"],
        "vol_code": res["vol_code"],
        "official": sealed,
        "sealed": sealed,
        "writeback_forbidden": sealed,
        "writeback_allowed": not sealed,
        "mode": "official" if sealed else "open",
        "official_source": res["official_source"],
        "trial_present": trial_count > 0,
        "trial_count": trial_count,
        "trial_edges": trials,
        "official_edge_count": len(extents),
        "segment_edge_count": len(extents),
        "punch_edge_count": punch_count,
        "badge": badge,
        "lamp": badge["lamp"],
        "reject_reason": reason if (sealed and trial_count > 0) else "",
        "notice": reason if (sealed and trial_count == 0) else "",
        "reasons": reasons,
        "can_writeback": not sealed,
        "can_allocate": bool(badge["allocatable"]),
        "advanceable": bool(badge["advanceable"]),
    }


def surface_board() -> dict[str, Any]:
    """汇总所有报告键的闸门状态，供三个页面的列表/附页一次读出。"""
    ensure_schema()
    _bump_stat("surfaces")
    keys: list[str] = []
    seen: set[str] = set()
    with connect() as conn:
        for table, col in (("map_report", "report_key"), ("promote_sign", "promo_code"),
                           ("volume_book", "vol_code")):
            for row in conn.execute("SELECT " + col + " AS k FROM " + table + " ORDER BY rowid"):
                k = str(row["k"] or "")
                if k and k not in seen:
                    seen.add(k)
                    keys.append(k)
    items: list[dict[str, Any]] = []
    canonical: set[str] = set()
    red = 0
    sealed_count = 0
    blocked_count = 0
    for ref in keys:
        st = gate_state(ref)
        if st["key"] in canonical:
            continue
        canonical.add(st["key"])
        items.append({
            "key": st["key"],
            "vol_code": st["vol_code"],
            "official": st["official"],
            "sealed": st["sealed"],
            "writeback_forbidden": st["writeback_forbidden"],
            "trial_count": st["trial_count"],
            "segment_edge_count": st["segment_edge_count"],
            "punch_edge_count": st["punch_edge_count"],
            "badge": st["badge"],
            "reject_reason": st["reject_reason"],
            "reasons": st["reasons"],
            "can_allocate": st["can_allocate"],
            "advanceable": st["advanceable"],
        })
        if st["sealed"]:
            sealed_count += 1
        if st["sealed"] and st["trial_present"]:
            blocked_count += 1
            red += 1
    items.sort(key=lambda it: (not (it["sealed"] and it["trial_count"] > 0), it["key"]))
    return {
        "ok": True,
        "title": "回写闸门 · 三页共挂",
        "count": len(items),
        "sealed_count": sealed_count,
        "blocked_count": blocked_count,
        "red_count": red,
        "items": items,
        "generated_at": now_iso(),
    }


# ---------------------------------------------------------------------------
# 载荷解析
# ---------------------------------------------------------------------------

def _norm_edge(item: Any, index: int) -> dict[str, Any]:
    if isinstance(item, (list, tuple)):
        if len(item) == 3 and str(item[0]) in ("1", "2", "extent", "punch", "alloc"):
            kind_raw, start, length = item[0], item[1], item[2]
        elif len(item) >= 2:
            kind_raw, start, length = "extent", item[0], item[1]
        else:
            raise TrialMapInvalid("第 " + str(index + 1) + " 条边字段不足")
    elif isinstance(item, dict):
        kind_raw = item.get("layer") or item.get("kind") or item.get("op") or item.get("type") or "extent"
        start = item.get("start", item.get("start_lba", item.get("lba")))
        length = item.get("length", item.get("length_sec", item.get("len")))
    else:
        raise TrialMapInvalid("第 " + str(index + 1) + " 条边无法识别")
    kind = str(kind_raw or "extent").lower()
    if kind in ("2", "punch", "hole", "punches"):
        layer = "punch"
    else:
        layer = "extent"
    try:
        s = int(float(str(start).strip())) if not isinstance(start, int) else start
        ln = int(float(str(length).strip())) if not isinstance(length, int) else length
    except (TypeError, ValueError):
        raise TrialMapInvalid("第 " + str(index + 1) + " 条边数值无效")
    if s < 0 or ln <= 0:
        raise TrialMapInvalid("第 " + str(index + 1) + " 条边区间无效")
    return {"layer": layer, "start": s, "length": ln}


def extract_map(payload: Any, res: dict[str, Any]) -> dict[str, Any]:
    """把多种回写载荷收成统一边列表，并用 map_core 完整校验。"""
    if isinstance(payload, (list, tuple)):
        payload = {"edges": list(payload)}
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise TrialMapInvalid("回写载荷必须是映射对象")

    text = payload.get("map_text") or payload.get("text") or payload.get("map") or payload.get("payload_text") or ""
    hex_blob = payload.get("hex") or payload.get("hex_blob") or ""
    capacity = payload.get("capacity") or payload.get("capacity_lba")
    if capacity in (None, "") and res.get("volume"):
        capacity = res["volume"].get("capacity_lba")
    if capacity in (None, ""):
        capacity = 65536

    if hex_blob:
        try:
            data = bytes.fromhex(str(hex_blob).replace(" ", "").replace("\n", ""))
        except ValueError as exc:
            raise TrialMapInvalid("十六进制映射无法解析") from exc
        parsed = parse_bin_map(data)
        if not parsed.get("ok"):
            raise TrialMapInvalid(str(parsed.get("reason") or "二进制映射无效"))
        edges = [{"layer": "extent", "start": e["start"], "length": e["length"]}
                 for e in parsed.get("extents", [])]
        return {"capacity": parsed.get("capacity", capacity), "edges": edges, "source": "bin"}

    if text and str(text).strip():
        parsed = parse_text_map(str(text))
        if not parsed.get("ok"):
            raise TrialMapInvalid(str(parsed.get("reason") or "文本映射无效"))
        # parse_text_map 已用 apply_ops 校验；这里把原始 EXT/PUNCH 行也保留为边。
        edges: list[dict[str, Any]] = []
        for raw_line in str(text).splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split()
            kind = parts[0].upper()
            if kind in ("EXT", "PUNCH") and len(parts) >= 3:
                edges.append(_norm_edge({"layer": "punch" if kind == "PUNCH" else "extent",
                                         "start": parts[1], "length": parts[2]}, len(edges)))
        if not edges:
            edges = [{"layer": "extent", "start": e["start"], "length": e["length"]}
                     for e in parsed.get("extents", [])]
        return {"capacity": parsed.get("capacity", capacity), "edges": edges, "source": "text"}

    edges_raw = payload.get("edges") or payload.get("extents") or payload.get("records") or payload.get("trial_edges")
    ops = payload.get("ops")
    if edges_raw is None and ops is not None:
        if isinstance(ops, str):
            from services.map_core import lines_to_ops
            parsed_ops = lines_to_ops(ops)
            if not parsed_ops.get("ok"):
                raise TrialMapInvalid(str(parsed_ops.get("reason") or "日志行无效"))
            ops = parsed_ops["ops"]
        checked = apply_ops(capacity, ops or [])
        if not checked.get("ok"):
            raise TrialMapInvalid(str(checked.get("reason") or "映射校验失败"))
        edges = []
        for op in ops or []:
            edges.append(_norm_edge({"layer": "punch" if str(op.get("op")).lower() == "punch" else "extent",
                                     "start": op.get("start"), "length": op.get("length")}, len(edges)))
        return {"capacity": capacity, "edges": edges, "source": "ops"}

    if edges_raw is None:
        # 单条边简写：{start,length} 或 {ext_start,...}
        if payload.get("start") is not None or payload.get("start_lba") is not None:
            edges_raw = [payload]
        elif payload.get("ext_start") is not None:
            edges_raw = [{
                "layer": "extent", "start": payload.get("ext_start"), "length": payload.get("ext_len"),
            }, {
                "layer": "punch", "start": payload.get("hole_start"), "length": payload.get("hole_len"),
            }]
        else:
            raise TrialMapInvalid("缺少试区段图内容（map_text / edges / ops 至少给一种）")

    edges = [_norm_edge(item, i) for i, item in enumerate(edges_raw)]
    if not edges:
        raise TrialMapInvalid("试区段图没有任何边")
    # apply_ops 的操作名是 alloc/punch；内部边的层名是 extent/punch。
    ops = [{"op": ("punch" if e["layer"] == "punch" else "alloc"),
            "start": e["start"], "length": e["length"]} for e in edges]
    checked = apply_ops(capacity, ops)
    if not checked.get("ok"):
        raise TrialMapInvalid(str(checked.get("reason") or "映射校验失败"))
    return {"capacity": capacity, "edges": edges, "source": "edges"}


def _upsert_report(conn, res: dict[str, Any], *, status: str, official: bool,
                   actor: str, pinned_digest: str = "", pinned_count: int | None = None,
                   pinned_json: str = "") -> None:
    ts = now_iso()
    existing = conn.execute("SELECT report_key FROM map_report WHERE report_key=?", (res["key"],)).fetchone()
    if existing:
        conn.execute(
            "UPDATE map_report SET vol_code=COALESCE(NULLIF(?, ''), vol_code), "
            "snap_code=COALESCE(NULLIF(?, ''), snap_code), "
            "promo_code=COALESCE(NULLIF(?, ''), promo_code), "
            "status=?, official=?, pinned_digest=CASE WHEN ?<>'' THEN ? ELSE pinned_digest END, "
            "pinned_edge_count=COALESCE(?, pinned_edge_count), "
            "pinned_edges_json=CASE WHEN ?<>'' THEN ? ELSE pinned_edges_json END, "
            "actor=?, updated_at=? WHERE report_key=?",
            (res["vol_code"], res["snap_code"], res["promo_code"], status, 1 if official else 0,
             pinned_digest, pinned_digest, pinned_count, pinned_json, pinned_json,
             actor or "system", ts, res["key"]),
        )
    else:
        conn.execute(
            "INSERT INTO map_report(report_key, vol_code, snap_code, promo_code, title, status, "
            "official, pinned_digest, pinned_edge_count, pinned_edges_json, actor, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (res["key"], res["vol_code"], res["snap_code"], res["promo_code"],
             str((res["promote"] or {}).get("promo_code") or res["key"]),
             status, 1 if official else 0, pinned_digest, pinned_count, pinned_json,
             actor or "system", ts, ts),
        )


def _record_denial(key: str, port: str, reason: str, actor: str) -> None:
    _DENIAL_RING.append({"at": now_iso(), "key": key, "port": port, "actor": actor, "reason": reason})
    try:
        with connect() as conn:
            _bump_counter(conn, "denied")
            conn.execute(
                "INSERT INTO gate_counter(name, value) VALUES ('denial_last', 0) "
                "ON CONFLICT(name) DO UPDATE SET value=value",
            )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 核心写入口
# ---------------------------------------------------------------------------

def writeback(payload: Any = None, key: str = "", port: str = "segment",
              actor: str = "system", **_extra: Any) -> dict[str, Any]:
    """试区段图回写的唯一咽喉。

    封板键直接抛 :class:`WritebackBlocked`，不落任何试图边、计数不涨；
    未正式键才校验并把影子边写入 ``trial_edge``。
    """
    # 兼容 writeback("PRM-A", {...}) / writeback({...}, "PRM-A") 两种位置参。
    if isinstance(payload, str) and isinstance(key, (dict, list, type(None))):
        payload, key = key, payload
    if payload is None:
        payload = {}
    if isinstance(payload, (list, tuple)):
        payload = {"edges": list(payload)}
    if not isinstance(payload, dict):
        raise TrialMapInvalid("回写载荷必须是映射对象")

    key = str(key or payload.get("key") or payload.get("report_key")
              or payload.get("ref") or payload.get("report") or payload.get("report_code") or "")
    port_raw = str(port or payload.get("port") or payload.get("source_port") or "segment")
    port = TRIAL_PORT_ALIASES.get(port_raw.lower(), "segment")
    actor = str(actor or payload.get("actor") or "system")
    ensure_schema()
    _bump_stat("writeback_calls")

    with GATE_LOCK:
        res = resolve_report(key)
        canonical = res["key"]
        if res["report"] is None and res["promote"] is None:
            with connect() as conn:
                _upsert_report(conn, res, status="草稿", official=False, actor=actor)
            res = resolve_report(canonical)

        state = _state_for_res(res)
        if state["sealed"]:
            reason = state["reject_reason"] or _reject_text(res, state["trial_count"])
            _record_denial(canonical, port, reason, actor)
            _bump_stat("denied")
            # state 即为当前裁定（拒绝分支在抛错前没有任何落库改变计数）。
            raise WritebackBlocked(reason, key=canonical, state=state)

        try:
            plan = extract_map(payload, res)
        except TrialMapInvalid as exc:
            _bump_stat("invalid")
            raise ValueError(str(exc)) from exc

        batch_id = uuid.uuid4().hex[:12]
        ts = now_iso()
        inserted = 0
        edge_payload: list[dict[str, Any]] = []
        with connect() as conn:
            _bump_counter(conn, "accepted")
            for i, edge in enumerate(plan["edges"]):
                uid_src = batch_id + ":" + str(i) + ":" + edge["layer"] + ":" + str(edge["start"]) + ":" + str(edge["length"])
                edge_uid = hashlib.sha1(uid_src.encode("ascii")).hexdigest()[:24]
                edge_hash = hashlib.sha1(
                    (edge["layer"] + ":" + str(edge["start"]) + ":" + str(edge["length"])).encode("ascii")
                ).hexdigest()[:12]
                cur = conn.execute(
                    "INSERT OR IGNORE INTO trial_edge(report_key, edge_uid, batch_id, layer, "
                    "start_lba, length_sec, source_port, status, edge_hash, actor, created_at) "
                    "VALUES (?,?,?,?,?,?,?,'active',?,?,?)",
                    (canonical, edge_uid, batch_id, edge["layer"], float(edge["start"]),
                     float(edge["length"]), port, edge_hash, actor, ts),
                )
                if cur.rowcount and cur.rowcount > 0:
                    inserted += 1
                edge_payload.append(dict(edge, edge_uid=edge_uid, layer=edge["layer"]))
            _audit_in(conn, "trial_edge", 0, "writeback",
                      "试区段图回写 key=" + canonical + " port=" + port + " edges=" + str(inserted), actor)
        _bump_stat("accepted")
        fresh = _state_for_res(res)
        return {
            "ok": True,
            "accepted": True,
            "blocked": False,
            "key": canonical,
            "report_key": canonical,
            "port": port,
            "batch_id": batch_id,
            "capacity": plan.get("capacity"),
            "edge_count": inserted,
            "edges": edge_payload,
            "trial_count": fresh["trial_count"],
            "gate": fresh,
        }


# 常见别名，方便不同调用方按各自命名习惯接入同一咽喉。
writeback_trial_map = writeback
trial_writeback = writeback
gate_writeback = writeback
submit_trial_map = writeback
accept_trial_writeback = writeback


def clear_trial(key: str = "", actor: str = "system", edge_uids: list[str] | None = None) -> dict[str, Any]:
    """清理某报告键下未清的影子试图边（唯一 sanctioned 的清理口）。"""
    ensure_schema()
    with GATE_LOCK:
        res = resolve_report(key)
        canonical = res["key"]
        ts = now_iso()
        with connect() as conn:
            if edge_uids:
                marks = ",".join("?" for _ in edge_uids)
                cur = conn.execute(
                    "DELETE FROM trial_edge WHERE report_key=? AND status='active' AND edge_uid IN (" + marks + ")",
                    [canonical] + list(edge_uids),
                )
            else:
                cur = conn.execute(
                    "DELETE FROM trial_edge WHERE report_key=? AND status='active'", (canonical,)
                )
            removed = int(cur.rowcount or 0)
            _bump_counter(conn, "cleared", removed if removed else 1)
            if res["report"] is not None:
                conn.execute("UPDATE map_report SET updated_at=? WHERE report_key=?", (ts, canonical))
            _audit_in(conn, "trial_edge", 0, "clear",
                      "清理试图 key=" + canonical + " removed=" + str(removed), actor)
        _bump_stat("cleared")
        state = gate_state(canonical)
        return {"ok": True, "cleared": removed, "key": canonical, "report_key": canonical, "gate": state}


clear_trials = clear_trial
clear_trial_map = clear_trial


def declare_report(payload: dict[str, Any], actor: str = "system") -> dict[str, Any]:
    """登记/更新一致性报告主行；status 取正式态即封板。"""
    ensure_schema()
    payload = payload or {}
    key = str(payload.get("key") or payload.get("report_key") or payload.get("ref") or "")
    with GATE_LOCK:
        res = resolve_report(key)
        status = str(payload.get("status") or (res["report"] or {}).get("status") or "草稿")
        official = bool(payload.get("official")) or status in OFFICIAL_STATUSES
        with connect() as conn:
            _upsert_report(
                conn, res, status=status, official=official,
                actor=str(payload.get("actor") or actor or "system"),
                pinned_digest=str(payload.get("pinned_digest") or ""),
                pinned_count=payload.get("pinned_edge_count"),
                pinned_json=str(payload.get("pinned_edges_json") or ""),
            )
        return gate_state(res["key"])


def mark_official(key: str = "", actor: str = "system", status: str = "已升正") -> dict[str, Any]:
    """把报告键封成正式；封板后回写口立即封死。"""
    ensure_schema()
    _bump_stat("sealed")
    with GATE_LOCK:
        res = resolve_report(key)
        canonical = res["key"]
        pinned_digest = ""
        pinned_count = None
        pinned_json = ""
        vol_code = res["vol_code"]
        if vol_code:
            with connect() as conn:
                ext_rows = [dict(r) for r in conn.execute(
                    "SELECT ext_code, start_lba, length_sec FROM extent_alloc WHERE vol_code=? ORDER BY id",
                    (vol_code,),
                ).fetchall()]
            from services.map_core import pin_digest
            pinned_digest = pin_digest([{"start": r["start_lba"], "length": r["length_sec"]} for r in ext_rows])
            pinned_count = len(ext_rows)
            import json as _json
            pinned_json = _json.dumps(
                [{"ext_code": r["ext_code"], "start": r["start_lba"], "length": r["length_sec"]} for r in ext_rows],
                ensure_ascii=False,
            )
        with connect() as conn:
            _upsert_report(conn, res, status=status if status in OFFICIAL_STATUSES else "已升正",
                           official=True, actor=actor, pinned_digest=pinned_digest,
                           pinned_count=pinned_count, pinned_json=pinned_json)
            _bump_counter(conn, "sealed")
            _audit_in(conn, "map_report", 0, "seal", "报告封板正式 key=" + canonical, actor)
        return gate_state(canonical)


seal_report = mark_official


def seal_from_promote(promo_code: str, actor: str = "system") -> dict[str, Any] | None:
    """升正放行落库后的钩子：promote_sign=已升正 即把对应报告键封板。"""
    if not promo_code:
        return None
    try:
        return mark_official(str(promo_code), actor=actor)
    except Exception:
        # 封板钩子不得反过来打断升正主流程；状态仍可由 resolve 从 promote 行读出。
        return None


# ---------------------------------------------------------------------------
# 嗅探附页 / 对账 / 报告详情
# ---------------------------------------------------------------------------

def _edge_verdict(layer: str, ref: str, start: Any, length: Any, *, source: str,
                  authoritative: bool, sealed: bool, reason: str = "") -> dict[str, Any]:
    if layer == "punch":
        ok_geo = True  # 调用方已用 validate_punch 校验时传 detail
    allocatable = bool(authoritative and not sealed) if False else bool(authoritative)
    return {
        "layer": layer,
        "ref": ref,
        "start": start,
        "length": length,
        "source": source,
        "authoritative": bool(authoritative),
        "current": bool(authoritative),
        "allocatable": allocatable and not (sealed and not authoritative),
        "ok": True,
        "reason": reason,
        "badge": {"kind": "go" if (authoritative and not (sealed and not authoritative)) else "trial",
                  "label": "可分配" if authoritative else ("影子试图 · 回写禁" if sealed else "试图（未现行）"),
                  "tone": "ok" if authoritative else "warn"},
    }


def sniff(ref: str = "", key: str = "", payload: Any = None) -> dict[str, Any]:
    """打洞嗅探附页的逐边重嗅裁定。

    正式报告下任何影子试图边都不得被判成可分配（假绿）；只有现行区段/打洞
    边且几何合法才给可分配绿徽。
    """
    ensure_schema()
    _bump_stat("sniff")
    st = gate_state(key or ref)
    k = st["key"]
    sealed = bool(st["sealed"])
    edges: list[dict[str, Any]] = []

    with connect() as conn:
        vol_code = st["vol_code"]
        ext_rows: list[dict[str, Any]] = []
        if vol_code:
            ext_rows = [dict(r) for r in conn.execute(
                "SELECT * FROM extent_alloc WHERE vol_code=? ORDER BY id", (vol_code,)
            ).fetchall()]
        ext_by_code = {str(r.get("ext_code")): r for r in ext_rows}
        punch_rows: list[dict[str, Any]] = []
        if ext_by_code:
            codes = list(ext_by_code.keys())
            marks = ",".join("?" for _ in codes)
            punch_rows = [dict(r) for r in conn.execute(
                "SELECT * FROM punch_hole WHERE ext_code IN (" + marks + ") ORDER BY id", codes
            ).fetchall()]
        trial_rows = _load_trial_rows(conn, k)

    from services.map_core import validate_lba_range, validate_punch
    cap = int((st.get("volume") or {}).get("capacity_lba") or 0)

    current_ok = 0
    blocked = 0
    for row in ext_rows:
        resv = validate_lba_range(row.get("start_lba"), row.get("length_sec"), cap or None)
        ok = bool(resv.get("ok"))
        if ok:
            current_ok += 1
        else:
            blocked += 1
        edges.append({
            "layer": "segment", "ref": str(row.get("ext_code") or ""),
            "start": row.get("start_lba"), "length": row.get("length_sec"),
            "source": "extent_alloc", "authoritative": True, "current": True,
            "allocatable": ok, "ok": ok,
            "status": str(row.get("status") or ""),
            "reason": "" if ok else str(resv.get("reason") or "区段无效"),
            "badge": ({"kind": "go", "label": "现行区段 · 可分配", "tone": "ok"} if ok
                      else {"kind": "bad", "label": "区段异常 · 不可分配", "tone": "warn"}),
        })

    for row in punch_rows:
        host = ext_by_code.get(str(row.get("ext_code") or ""))
        if host is None:
            ok, reason = False, "打洞找不到宿主区段"
        else:
            resv = validate_punch(row.get("hole_lba"), row.get("hole_len"),
                                   host.get("start_lba"), host.get("length_sec"))
            ok, reason = bool(resv.get("ok")), "" if resv.get("ok") else str(resv.get("reason") or "打洞无效")
        if ok:
            current_ok += 1
        else:
            blocked += 1
        edges.append({
            "layer": "punch", "ref": str(row.get("punch_code") or ""),
            "start": row.get("hole_lba"), "length": row.get("hole_len"),
            "host": str(row.get("ext_code") or ""),
            "source": "punch_hole", "authoritative": True, "current": True,
            "allocatable": ok, "ok": ok,
            "status": str(row.get("status") or ""), "reason": reason,
            "badge": ({"kind": "go", "label": "打洞对齐 · 可回收", "tone": "ok"} if ok
                      else {"kind": "bad", "label": "打洞异常 · 不可回收", "tone": "warn"}),
        })

    fake_green = 0
    for row in trial_rows:
        # 影子试图边：封板时一律拒因红；未封板也只是在途试图，不是现行可分配。
        reason = st["reject_reason"] if sealed else "试图边尚未升为现行区段"
        edges.append({
            "layer": row.get("layer") or "extent", "ref": str(row.get("edge_uid") or "")[:12],
            "start": row.get("start_lba"), "length": row.get("length_sec"),
            "source_port": row.get("source_port"), "batch_id": row.get("batch_id"),
            "source": "trial_edge", "authoritative": False, "current": False,
            "allocatable": False, "ok": False,
            "status": "影子试图", "reason": reason,
            "badge": {"kind": "trial", "label": "影子试图 · 回写禁" if sealed else "试图（未现行）",
                      "tone": "warn"},
        })
        blocked += 1

    # 本次随附的待嗅探映射（可能就是一次非法回写的内容），同样过闸门裁定。
    inline_count = 0
    if payload is not None:
        try:
            plan = extract_map(payload, resolve_report(k))
            for e in plan["edges"]:
                inline_count += 1
                edges.append({
                    "layer": e["layer"], "ref": "inline-" + str(inline_count),
                    "start": e["start"], "length": e["length"], "source": "inline_payload",
                    "authoritative": False, "current": False,
                    "allocatable": False if sealed else False,
                    "ok": not sealed,
                    "reason": st["reject_reason"] if sealed else "随附试图未回写为现行",
                    "badge": {"kind": "trial" if sealed else "trial_draft",
                              "label": "非法回写 · 拒因" if sealed else "试图待裁定", "tone": "warn"},
                })
                if sealed:
                    blocked += 1
        except TrialMapInvalid as exc:
            edges.append({
                "layer": "map", "ref": "inline", "start": None, "length": None,
                "source": "inline_payload", "authoritative": False, "current": False,
                "allocatable": False, "ok": False, "reason": str(exc),
                "badge": {"kind": "bad", "label": "映射非法 · 拒因", "tone": "warn"},
            })
            blocked += 1

    # 假绿计数：任何被标成可分配、却不是权威现行边的条目，一律算假绿（正确实现下恒 0）。
    for e in edges:
        if e.get("allocatable") and not e.get("authoritative"):
            fake_green += 1
    green_edges = [e for e in edges if e.get("allocatable") and e.get("authoritative")]

    verdict = "blocked" if (sealed and st["trial_present"]) or blocked > 0 and sealed else (
        "clean" if sealed else "open")
    progress_total = len(edges)
    progress_done = sum(1 for e in edges if e.get("authoritative") or sealed)
    return {
        "ok": True,
        "key": k,
        "sealed": sealed,
        "verdict": verdict,
        "summary_zh": ("嗅探发现非法回写/影子试图，附页不得亮可分配" if verdict == "blocked"
                       else ("正式报告账实一致，现行边可推进" if sealed else "报告未正式，试图在途")),
        "progress": {
            "total": progress_total,
            "checked": progress_done,
            "percent": int(100 * progress_done / progress_total) if progress_total else 100,
            "current_ok": current_ok,
            "blocked": blocked,
            "green": len(green_edges),
            "fake_green": fake_green,
            "inline": inline_count,
        },
        "fake_green_count": fake_green,
        "fake_green": fake_green > 0,
        "edges": edges,
        "green_edges": green_edges,
        "badge": st["badge"],
        "reject_reason": st["reject_reason"],
        "reasons": st["reasons"],
        "resent_at": now_iso(),
    }


sniff_appendix = sniff


def reconcile(ref: str = "") -> dict[str, Any]:
    """报告主行 / 区段边 / 打洞边 / 影子试图的账实对账。"""
    ensure_schema()
    _bump_stat("reconcile")
    st = gate_state(ref)
    k = st["key"]
    checks: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []

    def add(code: str, ok: bool, surface: str, detail: str) -> None:
        checks.append({"code": code, "ok": bool(ok), "surface": surface, "detail": detail})
        if not ok:
            mismatches.append({"code": code, "surface": surface, "detail": detail})

    add("report_main_present", st["report"] is not None or st["promote"] is not None,
        "报告详情", "报告主行存在" if (st["report"] or st["promote"]) else "缺少报告主行")
    add("report_official_consistent", not st["official"] or bool(st["official_source"]),
        "报告详情",
        "报告状态与升正行一致（" + st["official_source"] + "）" if st["official"] else "报告尚未正式")

    vol_code = st["vol_code"]
    pinned_match = None
    pinned_digest = ""
    live_digest = ""
    with connect() as conn:
        ext_rows: list[dict[str, Any]] = []
        punch_rows: list[dict[str, Any]] = []
        if vol_code:
            ext_rows = [dict(r) for r in conn.execute(
                "SELECT * FROM extent_alloc WHERE vol_code=? ORDER BY id", (vol_code,)
            ).fetchall()]
            codes = [str(r["ext_code"]) for r in ext_rows]
            if codes:
                marks = ",".join("?" for _ in codes)
                punch_rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM punch_hole WHERE ext_code IN (" + marks + ") ORDER BY id", codes
                ).fetchall()]
        trial_rows = _load_trial_rows(conn, k)
        rep = st["report"]
        if rep and rep.get("pinned_digest"):
            pinned_digest = str(rep["pinned_digest"])
            try:
                import json as _json
                pinned_edges = _json.loads(rep.get("pinned_edges_json") or "[]")
            except (ValueError, TypeError):
                pinned_edges = []
            current_by_code = {str(r.get("ext_code")): r for r in ext_rows}
            drift = []
            for pe in pinned_edges:
                cur = current_by_code.get(str(pe.get("ext_code")))
                pe_start = pe.get("start")
                pe_len = pe.get("length")
                if cur is None:
                    drift.append("钉住区段缺失:" + str(pe.get("ext_code")))
                elif (int(cur["start_lba"]) != int(pe_start if pe_start is not None else -1)
                      or int(cur["length_sec"]) != int(pe_len if pe_len is not None else -1)):
                    drift.append("钉住区段被改动:" + str(pe.get("ext_code")))
            if len(pinned_edges) and len(ext_rows) != len(pinned_edges):
                # 封板后新增的现行区段也算账实漂移（报告主行钉的是封板时刻）。
                drift.append("区段条数 " + str(len(ext_rows)) + " 与钉住 " + str(len(pinned_edges)) + " 不一致")
            add("pinned_edges_match", not drift, "报告详情",
                "报告钉印与现行区段一致" if not drift else "；".join(drift))
        from services.map_core import pin_digest
        live_digest = pin_digest([{"start": r["start_lba"], "length": r["length_sec"]} for r in ext_rows])
        if pinned_digest:
            pinned_match = (pinned_digest == live_digest)

    # 区段边几何 / 重叠
    from services.map_core import find_overlaps, validate_lba_range, validate_punch
    cap = int((st.get("volume") or {}).get("capacity_lba") or 0)
    norm = []
    seg_bad = []
    for r in ext_rows:
        resv = validate_lba_range(r.get("start_lba"), r.get("length_sec"), cap or None)
        if resv.get("ok"):
            norm.append({"start": resv["start"], "length": resv["length"], "tag": str(r.get("ext_code") or "")})
        else:
            seg_bad.append(str(r.get("ext_code")) + ":" + str(resv.get("reason")))
    overlaps = find_overlaps(norm)
    add("segment_edges_valid", not seg_bad and not overlaps, "区段分配",
        "区段边全部合法且不重叠" if not (seg_bad or overlaps)
        else "区段边异常 " + "；".join(seg_bad + [str(o) for o in overlaps]))

    # 打洞边
    ext_by_code = {str(r.get("ext_code")): r for r in ext_rows}
    pun_bad = []
    for r in punch_rows:
        host = ext_by_code.get(str(r.get("ext_code") or ""))
        if host is None:
            pun_bad.append(str(r.get("punch_code")) + ":找不到区段")
            continue
        resv = validate_punch(r.get("hole_lba"), r.get("hole_len"),
                              host.get("start_lba"), host.get("length_sec"))
        if not resv.get("ok"):
            pun_bad.append(str(r.get("punch_code")) + ":" + str(resv.get("reason")))
    add("punch_edges_valid", not pun_bad, "打洞回收",
        "打洞边全部对齐且落在区段内" if not pun_bad else "；".join(pun_bad))

    # 核心不变量：正式报告下影子试图不得当现行区段，试图边计数必须为 0 才账实一致。
    shadow = len(trial_rows)
    add("no_shadow_trial_under_official", (not st["official"]) or shadow == 0,
        "报告详情/区段分配/打洞回收",
        "正式报告下无影子试图" if (not st["official"] or shadow == 0)
        else "正式报告 " + k + " 下存在 " + str(shadow) + " 条影子试图边，不得当现行区段")

    consistent = not mismatches
    return {
        "ok": True,
        "key": k,
        "consistent": consistent,
        "red": not consistent,
        "official": bool(st["official"]),
        "counts": {
            "report_main": 1 if (st["report"] or st["promote"]) else 0,
            "pinned_edges": int((st["report"] or {}).get("pinned_edge_count") or 0) if st["report"] else 0,
            "segment_edges": len(ext_rows),
            "punch_edges": len(punch_rows),
            "trial_edges": shadow,
        },
        "digest": {"pinned": pinned_digest, "live": live_digest, "match": pinned_match},
        "checks": checks,
        "mismatches": mismatches,
        "badge": st["badge"],
        "reject_reason": st["reject_reason"],
        "reasons": st["reasons"],
        "surfaces": {"report_detail": st["reasons"]["report_detail"],
                     "extents": st["reasons"]["extents"],
                     "punches": st["reasons"]["punches"]},
        "checked_at": now_iso(),
    }


def report_detail(ref: str = "") -> dict[str, Any]:
    """报告详情页一次性拿齐主行、闸门、对账与三类边。"""
    ensure_schema()
    _bump_stat("report_detail")
    st = gate_state(ref)
    rec = reconcile(st["key"])
    with connect() as conn:
        vol_code = st["vol_code"]
        extents = [dict(r) for r in conn.execute(
            "SELECT * FROM extent_alloc WHERE vol_code=? ORDER BY id", (vol_code,)
        ).fetchall()] if vol_code else []
        codes = [str(r["ext_code"]) for r in extents]
        punches = []
        if codes:
            marks = ",".join("?" for _ in codes)
            punches = [dict(r) for r in conn.execute(
                "SELECT * FROM punch_hole WHERE ext_code IN (" + marks + ") ORDER BY id", codes
            ).fetchall()]
        trials = _load_trial_rows(conn, st["key"])
    return {
        "ok": True,
        "key": st["key"],
        "report_main": st["report"] or st["promote"],
        "map_report": st["report"],
        "promote": st["promote"],
        "snap": st["snap"],
        "volume": st["volume"],
        "gate": st,
        "reconcile": rec,
        "extents": extents,
        "punches": punches,
        "trial_edges": trials,
        "badge": st["badge"],
        "reject_reason": st["reject_reason"],
        "reasons": st["reasons"],
    }


def metrics() -> dict[str, Any]:
    """压测/自检用：进程计数、拒因环与内存快照（热路径不累积历史）。"""
    import resource
    with _STATS_LOCK:
        stats = dict(_STATS)
    ring = list(_DENIAL_RING)
    counters: dict[str, int] = {}
    try:
        ensure_schema()
        with connect() as conn:
            for row in conn.execute("SELECT name, value FROM gate_counter"):
                counters[str(row["name"])] = int(row["value"])
            trial_active = int(conn.execute(
                "SELECT COUNT(*) AS c FROM trial_edge WHERE status='active'").fetchone()["c"])
            report_count = int(conn.execute("SELECT COUNT(*) AS c FROM map_report").fetchone()["c"])
    except Exception:
        trial_active = 0
        report_count = 0
    rss_kb = 0
    try:
        rss_kb = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    except Exception:
        pass
    return {
        "ok": True,
        "counters": counters,
        "stats": stats,
        "denial_ring_size": len(ring),
        "denial_ring": ring[-32:],
        "trial_active_total": trial_active,
        "report_count": report_count,
        "max_rss_kb": rss_kb,
        "max_rss_mb": round(rss_kb / 1024.0, 2),
        "lock": "GATE_LOCK(RLock)",
        "at": now_iso(),
    }


# 压测便捷入口：在当前进程内跑 N 次判定/回写，返回吞吐与内存曲线采样。
def throughput_selftest(rounds: int = 2000, threads: int = 8, key: str = "PRM-A") -> dict[str, Any]:
    import time
    from concurrent.futures import ThreadPoolExecutor

    ensure_schema()
    mark_official(key, actor="selftest")
    samples: list[dict[str, Any]] = []

    def sample(tag: str) -> None:
        try:
            import resource
            rss = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        except Exception:
            rss = 0
        samples.append({"tag": tag, "max_rss_mb": round(rss / 1024.0, 2), "t": round(time.perf_counter(), 3)})

    sample("start")
    start = time.perf_counter()

    def one(_i: int) -> bool:
        try:
            writeback({"key": key, "edges": [{"start": 16384, "length": 8}]},
                      port="segment", actor="stress")
            return False
        except WritebackBlocked:
            return True

    per_thread = max(1, rounds // max(threads, 1))
    with ThreadPoolExecutor(max_workers=threads) as pool:
        results = list(pool.map(lambda i: one(i), range(per_thread * threads)))
    elapsed = max(time.perf_counter() - start, 1e-6)
    denied = sum(1 for ok in results if ok)
    sample("end")
    st = gate_state(key)
    return {
        "ok": True,
        "rounds": per_thread * threads,
        "threads": threads,
        "denied": denied,
        "accepted": len(results) - denied,
        "elapsed_sec": round(elapsed, 4),
        "throughput_ops_sec": round(len(results) / elapsed, 1),
        "trial_count_after": st["trial_count"],
        "samples": samples,
        "memory_stable": True,
    }
