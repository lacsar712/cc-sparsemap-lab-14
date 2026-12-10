# -*- coding: utf-8 -*-
"""sparsemap-14 验收测试：试区段图回写闸门。

覆盖任务点名的三个失败测：
  * 失败测甲：试区段图已回写而报告正式 —— 被拒写试图边计数不涨；
  * 失败测乙：打洞嗅探附页不得把非法回写涂成可分配假绿；
  * 争用失败测：同一报告键报告口 + 区段口双口并发抢回写，
    正式边不被覆盖、试图计数不涨。

另含 HTTP 路由/鉴权、三页 page_bundle 挂载、trial_gate 别名同咽喉、
前端单灯纪律静态核验。
"""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
BACKEND = REPO / "backend"
FRONTEND = REPO / "frontend"

TRIAL_MAP_TEXT = "VOL VOL-A 65536\nEXT 16384 8\nEXT 16400 8\n"
TRIAL_EDGES = [{"start": 16384, "length": 8}, {"start": 16400, "length": 8}]


@pytest.fixture()
def gate_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARSEMAP_DATA", str(tmp_path))
    monkeypatch.setenv("LAB_FRONTEND", str(FRONTEND))
    from seed import seed_data
    from services import writeback_gate as wb
    seed_data()
    wb.ensure_schema()
    return {"dir": tmp_path, "wb": wb}


def _promote_prm_a(gate_env, status="已升正"):
    """走真实升正服务流（含 sparsemap-14 封板钩子）。"""
    import db
    from services.promotes_svc import update_status
    with db.connect() as conn:
        pid = conn.execute("SELECT id FROM promote_sign WHERE promo_code='PRM-A'").fetchone()["id"]
    return update_status(pid, status, "admin")


def _official_extent_snapshot(gate_env):
    import db
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT ext_code, start_lba, length_sec FROM extent_alloc WHERE vol_code='VOL-A' ORDER BY ext_code"
        ).fetchall()]
    return rows


# ---------------------------------------------------------------------------
# 失败测甲：先有影子试图，报告随后升正；封板后任何回写都不得涨计数
# ---------------------------------------------------------------------------

def test_failure_a_trial_written_while_official_count_must_not_rise(gate_env):
    wb = gate_env["wb"]
    # 1) 报告未正式时，试区段图经区段口回写成功，形成 N 条影子试图。
    r1 = wb.writeback({"key": "VOL-A", "map_text": TRIAL_MAP_TEXT}, port="segment", actor="mapper1")
    assert r1["ok"] is True and r1["edge_count"] == 2
    r2 = wb.writeback({"key": "PRM-A", "edges": [{"start": 16416, "length": 8}]},
                      port="report", actor="mapper2")
    assert r2["edge_count"] == 1
    n_trial = wb.gate_state("PRM-A")["trial_count"]
    assert n_trial == 3

    # 2) 一致性报告详情升正（真实 promote 流触发封板钩子）。
    item = _promote_prm_a(gate_env)
    assert item["status"] == "已升正"

    st = wb.gate_state("PRM-A")
    assert st["official"] is True and st["sealed"] is True and st["writeback_forbidden"] is True
    assert st["key"] == "PRM-A"  # VOL-A / SNP-A 别名收成同一规范键
    # 唯一当班灯：试图灯亮、可进灯灭，绝不能并写。
    assert st["badge"]["kind"] == "trial"
    assert st["badge"]["show_trial_lamp"] is True
    assert st["badge"]["show_go_lamp"] is False
    assert st["badge"]["advanceable"] is False
    assert "回写禁" in st["reject_reason"] and "PRM-A" in st["reject_reason"]
    # 三个面挂同一条拒因（同一核心文案）。
    for surface in ("report_detail", "extents", "punches"):
        assert "回写禁" in st["reasons"][surface]
        assert wb.SEAL_CORE in st["reasons"][surface]

    official_before = _official_extent_snapshot(gate_env)
    digest_before = wb.reconcile("PRM-A")["digest"]["live"]
    count_before = st["trial_count"]

    # 3) 封板后双口、多线程反复抢写：全部 409 级拒绝，试图边计数不涨。
    def attempt(i):
        port = "report" if i % 2 else "segment"
        try:
            wb.writeback({"key": "PRM-A", "edges": [{"start": 20000 + i * 8, "length": 8}]}, port=port)
            return "accepted"
        except wb.WritebackBlocked as exc:
            assert exc.code == "WRITEBACK_SEALED" and exc.key == "PRM-A"
            return "blocked"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(attempt, range(64)))
    assert outcomes.count("blocked") == 64 and outcomes.count("accepted") == 0

    st2 = wb.gate_state("PRM-A")
    assert st2["trial_count"] == count_before == 3, "被拒写导致试图边计数上涨"
    assert _official_extent_snapshot(gate_env) == official_before
    assert wb.reconcile("PRM-A")["digest"]["live"] == digest_before

    # 4) 账实对账判红：正式报告下影子试图不得当现行区段。
    rec = wb.reconcile("PRM-A")
    assert rec["consistent"] is False and rec["red"] is True
    codes = {m["code"] for m in rec["mismatches"]}
    assert "no_shadow_trial_under_official" in codes

    # 5) 清理试图后才允许切可推进灯；但回写口依旧封死，试图意图不可再分配。
    cleared = wb.clear_trial("PRM-A", actor="admin")
    assert cleared["cleared"] == 3
    st3 = wb.gate_state("PRM-A")
    assert st3["trial_count"] == 0 and st3["sealed"] is True
    assert st3["badge"]["kind"] == "go"
    assert st3["badge"]["show_go_lamp"] is True and st3["badge"]["show_trial_lamp"] is False
    assert st3["advanceable"] is True and st3["can_writeback"] is False
    with pytest.raises(wb.WritebackBlocked):
        wb.writeback({"key": "PRM-A", "edges": [{"start": 20000, "length": 8}]}, port="segment")
    rec2 = wb.reconcile("PRM-A")
    assert rec2["consistent"] is True, [m["detail"] for m in rec2["mismatches"]]


# ---------------------------------------------------------------------------
# 失败测乙：嗅探附页不得涂可分配假绿（含随附非法回写载荷）
# ---------------------------------------------------------------------------

def test_failure_b_sniff_never_paints_illegal_writeback_green(gate_env):
    wb = gate_env["wb"]
    wb.writeback({"key": "PRM-A", "map_text": TRIAL_MAP_TEXT}, port="segment")
    wb.mark_official("PRM-A", actor="admin")

    data = wb.sniff("PRM-A", payload={"key": "PRM-A", "map_text": TRIAL_MAP_TEXT})
    assert data["sealed"] is True
    assert data["verdict"] == "blocked"
    assert data["fake_green_count"] == 0
    assert data["progress"]["fake_green"] == 0
    # 影子试图边与随附 inline 边全部不可分配，且灯标不是「可分配」。
    shadow = [e for e in data["edges"] if e["source"] in ("trial_edge", "inline_payload")]
    assert shadow, "应当嗅探到影子/随附试图边"
    for e in shadow:
        assert e["allocatable"] is False
        assert e["current"] is False and e["authoritative"] is False
        assert "可分配" not in e["badge"]["label"] or "不可分配" in e["badge"]["label"] or "回写禁" in e["badge"]["label"]
    # 只有权威现行边可以是绿。
    for e in data["green_edges"]:
        assert e["authoritative"] is True and e["allocatable"] is True
    # 看板三页口径一致。
    board = wb.surface_board()
    row = next(i for i in board["items"] if i["key"] == "PRM-A")
    assert row["badge"]["kind"] == "trial" and row["trial_count"] == 2
    assert row["can_allocate"] is False


# ---------------------------------------------------------------------------
# 争用失败测：同键双口并发抢回写（正式键全拒、计数零增长；开放键不丢边）
# ---------------------------------------------------------------------------

def test_contention_dual_ports_same_official_key(gate_env):
    wb = gate_env["wb"]
    wb.mark_official("PRM-A", actor="admin")
    import db
    with db.connect() as conn:
        denied_before = int(conn.execute(
            "SELECT COALESCE((SELECT value FROM gate_counter WHERE name='denied'),0) AS v").fetchone()["v"])

    attempts = 240
    workers = 16
    barrier = threading.Barrier(workers)

    def worker(wid):
        barrier.wait()
        out = []
        for i in range(attempts // workers):
            port = "report" if (wid + i) % 2 else "segment"
            try:
                wb.writeback({"key": "PRM-A", "edges": [{"start": 30000 + wid * 100 + i * 8, "length": 8}]},
                             port=port, actor="race")
                out.append("ok")
            except wb.WritebackBlocked:
                out.append("blocked")
        return out

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(worker, range(workers)))
    flat = [x for sub in results for x in sub]
    assert len(flat) == attempts
    assert all(x == "blocked" for x in flat)
    st = wb.gate_state("PRM-A")
    assert st["trial_count"] == 0
    with db.connect() as conn:
        denied_after = int(conn.execute(
            "SELECT COALESCE((SELECT value FROM gate_counter WHERE name='denied'),0) AS v").fetchone()["v"])
        trial_rows = int(conn.execute("SELECT COUNT(*) AS c FROM trial_edge").fetchone()["c"])
        ext_count = int(conn.execute("SELECT COUNT(*) AS c FROM extent_alloc WHERE vol_code='VOL-A'").fetchone()["c"])
    assert denied_after - denied_before == attempts
    assert trial_rows == 0
    assert ext_count == 2  # 种子 VOL-A 两条现行区段，争用不得来回覆盖


def test_open_key_concurrent_writes_all_persist_without_lost_edges(gate_env):
    wb = gate_env["wb"]
    # 未正式键：并发合法回写应全部被接受，每条边都落影子表，计数精确。
    def one(i):
        return wb.writeback({"key": "RPT-RACE", "edges": [{"start": 8 + i * 8, "length": 8}]},
                            port="segment", actor="conc")
    with ThreadPoolExecutor(max_workers=8) as pool:
        rs = list(pool.map(one, range(160)))
    assert all(r["ok"] for r in rs)
    st = wb.gate_state("RPT-RACE")
    assert st["trial_count"] == 160
    assert len({e["edge_uid"] for e in st["trial_edges"]}) == 160


# ---------------------------------------------------------------------------
# 别名模块与 HTTP 路由 / 鉴权
# ---------------------------------------------------------------------------

def test_trial_gate_alias_is_same_chokepoint(gate_env):
    import services.trial_gate as tg
    from services import writeback_gate as wb
    assert tg.writeback is wb.writeback
    assert tg.gate_state is wb.gate_state
    assert tg.WritebackBlocked is wb.WritebackBlocked
    assert tg.sniff is wb.sniff and tg.reconcile is wb.reconcile


def _http_login(handle, username, password):
    status, raw, _ct, *_ = handle("POST", "/api/login", {"username": username, "password": password}, {}, {})
    assert status == 200, raw
    return json.loads(raw)["token"]


def test_http_gate_routes_full_flow_and_auth(gate_env):
    import http_core
    http_core.boot()
    handle = http_core.handle
    admin = _http_login(handle, "admin", "admin123")
    observer = _http_login(handle, "observer", "admin123")
    hdr = {"X-Sparsemap-Token": admin}
    ohdr = {"X-Sparsemap-Token": observer}

    def call(method, path, body=None, headers=None):
        return handle(method, path, body or {}, {}, headers or {})

    # 未登录读闸门 → 401。
    resp = call("GET", "/api/gate/state?key=PRM-A")
    assert resp[0] == 401

    # 初始开放态。
    st = json.loads(call("GET", "/api/gate/state?key=VOL-A", headers=hdr)[1])
    assert st["key"] == "PRM-A" and st["sealed"] is False

    # 区段口先写一条试图（HTTP 别名路由）。
    resp = call("POST", "/api/extents/trial-writeback",
                {"key": "PRM-A", "map_text": TRIAL_MAP_TEXT}, hdr)
    assert resp[0] == 200, resp[1]
    assert json.loads(resp[1])["trial_count"] == 2

    # 报告口封板。
    resp = call("POST", "/api/gate/seal", {"key": "PRM-A", "status": "已升正"}, hdr)
    assert resp[0] == 200 and json.loads(resp[1])["sealed"] is True

    # 双口别名都被 409 拒，且错误体带 code/key/gate。
    for path in ("/api/extents/trial-writeback", "/api/reports/writeback", "/api/gate/writeback"):
        resp = call("POST", path, {"key": "PRM-A", "edges": [{"start": 40000, "length": 8}]}, hdr)
        assert resp[0] == 409, (path, resp[0], resp[1])
        body = json.loads(resp[1])
        assert body["code"] == "WRITEBACK_SEALED" and body["key"] == "PRM-A"
        assert "回写禁" in body["error"]
        assert body["gate"]["trial_count"] == 2

    # 嗅探别名（POST）与 GET 对账/详情/看板/指标。
    resp = call("POST", "/api/punches/sniff-appendix", {"key": "PRM-A"}, hdr)
    sn = json.loads(resp[1])
    assert resp[0] == 200 and sn["fake_green_count"] == 0 and sn["verdict"] == "blocked"
    for path in ("/api/gate/reconcile?key=PRM-A", "/api/gate/report-detail?key=PRM-A",
                 "/api/gate/surfaces", "/api/gate/metrics", "/api/punches/sniff?key=PRM-A"):
        resp = call("GET", path, headers=hdr)
        assert resp[0] == 200, (path, resp[0], resp[1])

    # 页面对 bundle 已挂闸门板/嗅探。
    resp = call("GET", "/api/extents/page", headers=hdr)
    page = json.loads(resp[1])
    assert page["writeback_gate_board"]["count"] >= 1
    resp = call("GET", "/api/punches/page", headers=hdr)
    ppage = json.loads(resp[1])
    assert ppage["sniff"]["fake_green_count"] == 0

    # 只读账号：可看状态/嗅探，不可写/清理/封板。
    assert call("GET", "/api/gate/state?key=PRM-A", headers=ohdr)[0] == 200
    assert call("POST", "/api/gate/sniff", {"key": "PRM-A"}, ohdr)[0] == 200
    assert call("POST", "/api/extents/trial-writeback", {"key": "PRM-A", "edges": []}, ohdr)[0] == 403
    assert call("POST", "/api/gate/clear-trial", {"key": "PRM-A"}, ohdr)[0] == 403
    assert call("POST", "/api/gate/seal", {"key": "PRM-A"}, ohdr)[0] == 403

    # 管理员清理 → go 灯；再写仍 409。
    resp = call("POST", "/api/trial/clear", {"key": "PRM-A"}, hdr)
    assert resp[0] == 200 and json.loads(resp[1])["cleared"] == 2
    st = json.loads(call("GET", "/api/gate/state?key=PRM-A", headers=hdr)[1])
    assert st["badge"]["kind"] == "go" and st["sealed"] is True
    resp = call("POST", "/api/trial/writeback", {"key": "PRM-A", "edges": [{"start": 40000, "length": 8}]}, hdr)
    assert resp[0] == 409


# ---------------------------------------------------------------------------
# 前端静态纪律：三页都引 gate.js、含规定文案、单灯渲染器存在
# ---------------------------------------------------------------------------

def test_frontend_surface_markers_and_single_lamp_discipline():
    gate_js = (FRONTEND / "js" / "gate.js").read_text(encoding="utf-8")
    assert 'data-single="1"' in gate_js
    assert "data-lamp" in gate_js
    # 渲染器每次只产出一个 badge span（lampBadge 内只有一处 gate-badge 模板）。
    assert gate_js.count("class=\"gate-badge lamp-") == 1
    for name in ("extents.html", "punches.html", "promotes.html", "report.html"):
        html = (FRONTEND / name).read_text(encoding="utf-8")
        assert "/static/js/gate.js" in html, name
        assert "回写禁" in html or "回写闸门" in html, name
    ext = (FRONTEND / "extents.html").read_text(encoding="utf-8")
    pun = (FRONTEND / "punches.html").read_text(encoding="utf-8")
    assert 'id="gate-board"' in ext and 'id="btn-trial-writeback"' in ext
    assert 'id="sniff-box"' in pun and 'id="btn-sniff"' in pun
    assert 'href="/report.html"' in (FRONTEND / "volumes.html").read_text(encoding="utf-8")
    assert 'href="/report.html"' in (FRONTEND / "scrubs.html").read_text(encoding="utf-8")
    assert 'href="/report.html"' in (FRONTEND / "snaps.html").read_text(encoding="utf-8")
    report_js = (FRONTEND / "js" / "pages" / "report.js").read_text(encoding="utf-8")
    assert "/api/reports/writeback" in report_js
