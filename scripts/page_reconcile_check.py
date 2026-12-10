#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sparsemap-14 页面对账脚本：三页同挂回写禁 + 失败测甲/乙/争用的端到端核验。

默认在独立临时数据目录里以 http_core.handle 跑真实路由（含登录、升正钩子、
409 闸门、嗅探、对账、清理），并静态核验前端页面/JS/CSS 的必备标记与
单灯纪律。加 --http http://127.0.0.1:15113 可对正在运行的服务做同样对账。

输出每条 [PASS]/[FAIL]，末尾给「页面对账：GREEN/RED」与「耗时自检」，
任一红项退出码 1（验收口径：页面对账红不得收工）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
sys.path.insert(0, str(BACKEND))

SEAL_CORE = "正式报告期间试区段图回写口封死"
TRIAL_TEXT = "VOL VOL-A 65536\nEXT 16384 8\nEXT 16400 8\n"

checks: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks.append((name, bool(ok), detail))
    print(("  [PASS] " if ok else "  [FAIL] ") + name + ((" — " + detail) if detail and not ok else ""))
    return bool(ok)


class InProcClient:
    def __init__(self, data_dir: str):
        os.environ["SPARSEMAP_DATA"] = data_dir
        os.environ["LAB_FRONTEND"] = str(FRONTEND)
        import http_core
        http_core.boot()
        self.handle = http_core.handle
        self.token = self.login("admin", "admin123")

    def login(self, user: str, pwd: str) -> str:
        _st, raw, _ct, *_ = self.handle("POST", "/api/login", {"username": user, "password": pwd}, {}, {})
        return json.loads(raw)["token"]

    def call(self, method: str, path: str, body=None, token: str | None = None):
        headers = {"X-Sparsemap-Token": token or self.token}
        resp = self.handle(method, path, body or {}, {}, headers)
        status, raw = resp[0], resp[1]
        try:
            return status, json.loads(raw.decode("utf-8"))
        except Exception:
            return status, {"_raw": raw.decode("utf-8", "replace")}


class HttpClient:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.token = self.login("admin", "admin123")

    def login(self, user: str, pwd: str) -> str:
        return self._raw("POST", "/api/login", {"username": user, "password": pwd}, None)[1]["token"]

    def _raw(self, method, path, body, token):
        data = json.dumps(body or {}).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Sparsemap-Token"] = token
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            except Exception:
                return exc.code, {}

    def call(self, method: str, path: str, body=None, token: str | None = None):
        return self._raw(method, path, body, token or self.token)


def dynamic_reconcile(cli, mode: str) -> None:
    print("\n[1] 动态对账（%s）" % mode)
    # 失败测甲前置：开放态经两个口写 3 条影子试图。
    st0, state0 = cli.call("GET", "/api/gate/state?key=PRM-A")
    check("初始状态可读且未封板", st0 == 200 and state0.get("sealed") is False, str(st0))

    st, r1 = cli.call("POST", "/api/extents/trial-writeback", {"key": "VOL-A", "map_text": TRIAL_TEXT})
    check("区段口回写 2 边成功", st == 200 and r1.get("edge_count") == 2, str(r1)[:200])
    st, r2 = cli.call("POST", "/api/reports/writeback",
                      {"key": "PRM-A", "edges": [{"start": 16416, "length": 8}]})
    check("报告口回写 1 边成功（双口同键）", st == 200 and r2.get("edge_count") == 1, str(r2)[:200])

    # 走真实升正路由把 PRM-A 升到已升正（触发服务层封板钩子）。
    st, promos = cli.call("GET", "/api/promotes")
    prm = next((p for p in promos.get("items", []) if p.get("promo_code") == "PRM-A"), None)
    check("找到种子 PRM-A 放行行", prm is not None)
    if prm:
        st, up = cli.call("POST", "/api/promotes/%d/status" % prm["id"], {"status": "已升正"})
        check("PRM-A 经升正路由变已升正", st == 200 and up.get("item", {}).get("status") == "已升正", str(up)[:200])

    st, state = cli.call("GET", "/api/gate/state?key=SNP-A")  # 别名收敛
    check("别名 SNP-A 收敛到规范键 PRM-A", st == 200 and state.get("key") == "PRM-A", state.get("key", ""))
    check("封板且有 3 条试图", state.get("sealed") is True and state.get("trial_count") == 3,
          "sealed=%s count=%s" % (state.get("sealed"), state.get("trial_count")))
    badge = state.get("badge") or {}
    check("唯一试图灯（trial 亮 / go 灭）",
          badge.get("kind") == "trial" and badge.get("show_trial_lamp") is True
          and badge.get("show_go_lamp") is False and badge.get("single") is True, str(badge))
    check("横幅拒因含回写禁与核心文案",
          "回写禁" in (state.get("reject_reason") or "") and SEAL_CORE in (state.get("reject_reason") or ""),
          state.get("reject_reason", "")[:120])
    reasons = state.get("reasons") or {}
    check("三页拒因同源同核心",
          all(SEAL_CORE in reasons.get(k, "") for k in ("report_detail", "extents", "punches")),
          json.dumps(reasons, ensure_ascii=False)[:300])

    # 区段工作台看板（extents page bundle + surfaces）。
    st, board = cli.call("GET", "/api/gate/surfaces")
    row = next((i for i in board.get("items", []) if i.get("key") == "PRM-A"), None)
    check("看板含 PRM-A 红行且单灯 trial",
          st == 200 and row is not None and row.get("trial_count") == 3
          and (row.get("badge") or {}).get("kind") == "trial" and board.get("red_count", 0) >= 1,
          json.dumps(row, ensure_ascii=False)[:200])
    st, page = cli.call("GET", "/api/extents/page")
    check("区段页 bundle 挂闸门看板",
          st == 200 and (page.get("writeback_gate_board") or {}).get("count", 0) >= 1)

    # 失败测乙：嗅探（GET 与 POST 别名都试）。
    st, sniff = cli.call("GET", "/api/gate/sniff?key=PRM-A")
    check("GET 嗅探 200", st == 200)
    check("嗅探假绿计数为 0", sniff.get("fake_green_count") == 0, str(sniff.get("progress")))
    shadow = [e for e in sniff.get("edges", []) if e.get("source") == "trial_edge"]
    check("嗅探到 3 条影子试图且全部不可分配",
          len(shadow) == 3 and all(e.get("allocatable") is False for e in shadow),
          "shadow=%d" % len(shadow))
    st, sniff2 = cli.call("POST", "/api/punches/sniff-appendix",
                          {"key": "PRM-A", "map_text": TRIAL_TEXT})
    inline = [e for e in sniff2.get("edges", []) if e.get("source") == "inline_payload"]
    check("附页 POST 重嗅 + 随附非法回写仍零假绿",
          st == 200 and sniff2.get("fake_green_count") == 0 and len(inline) == 2
          and all(e.get("allocatable") is False for e in inline),
          "fake=%s inline=%d" % (sniff2.get("fake_green_count"), len(inline)))
    st, ppage = cli.call("GET", "/api/punches/page")
    check("打洞页 bundle 自带嗅探且零假绿",
          st == 200 and (ppage.get("sniff") or {}).get("fake_green_count") == 0)

    # 报告详情 + 对账。
    st, detail = cli.call("GET", "/api/gate/report-detail?key=PRM-A")
    rec = detail.get("reconcile") or {}
    check("报告详情 200 且主行为 PRM-A", st == 200 and detail.get("key") == "PRM-A"
          and (detail.get("report_main") or {}).get("promo_code") == "PRM-A")
    check("对账判红：影子试图当现行是硬不符",
          rec.get("consistent") is False
          and any(m.get("code") == "no_shadow_trial_under_official" for m in rec.get("mismatches", [])),
          json.dumps(rec.get("mismatches"), ensure_ascii=False)[:200])
    check("三处计数一致（试图=3）",
          rec.get("counts", {}).get("trial_edges") == 3
          and detail.get("gate", {}).get("trial_count") == 3
          and sniff.get("progress", {}).get("blocked", 0) >= 3)

    # 争用失败测：16 线程 × 32 次双口混抢，全部 409，计数不涨。
    def race(i):
        path = "/api/reports/writeback" if i % 2 else "/api/extents/trial-writeback"
        status, body = cli.call("POST", path, {"key": "PRM-A",
                                               "edges": [{"start": 60000 + i * 8, "length": 8}]})
        return status, body.get("code")
    with ThreadPoolExecutor(max_workers=16) as pool:
        race_results = list(pool.map(race, range(512)))
    check("争用 512 次双口抢写全部 409 WRITEBACK_SEALED",
          all(s == 409 and code == "WRITEBACK_SEALED" for s, code in race_results),
          "bad=%s" % [r for r in race_results if r != (409, "WRITEBACK_SEALED")][:3])
    st, state_after = cli.call("GET", "/api/gate/state?key=PRM-A")
    check("争用后试图计数仍为 3（被拒不涨边）", state_after.get("trial_count") == 3,
          "count=%s" % state_after.get("trial_count"))

    # 只读账号不得写。
    if mode == "inproc":
        obs = cli.login("observer", "admin123")
        st, _ = cli.call("POST", "/api/extents/trial-writeback", {"key": "PRM-A", "edges": []}, token=obs)
        check("observer 写回写口被 403", st == 403, str(st))
        st, _ = cli.call("GET", "/api/gate/sniff?key=PRM-A", token=obs)
        check("observer 可看嗅探（只读面开放）", st == 200)

    # 清理 → go 灯；封板依旧；再写仍 409；对账转绿。
    st, cleared = cli.call("POST", "/api/gate/clear-trial", {"key": "PRM-A"})
    check("清理 3 条试图", st == 200 and cleared.get("cleared") == 3, str(cleared)[:160])
    st, go_state = cli.call("GET", "/api/gate/state?key=PRM-A")
    gb = go_state.get("badge") or {}
    check("清理后切可推进灯（go 亮 / trial 灭）且仍封板",
          go_state.get("sealed") is True and gb.get("kind") == "go"
          and gb.get("show_go_lamp") is True and gb.get("show_trial_lamp") is False
          and go_state.get("can_writeback") is False, str(gb))
    st, _ = cli.call("POST", "/api/trial/writeback",
                     {"key": "PRM-A", "edges": [{"start": 70000, "length": 8}]})
    check("清理后试图意图仍不可分配（再写 409）", st == 409, str(st))
    st, rec_ok = cli.call("GET", "/api/gate/reconcile?key=PRM-A")
    check("清理后账实一致", st == 200 and rec_ok.get("consistent") is True,
          json.dumps(rec_ok.get("mismatches"), ensure_ascii=False)[:200])


def static_page_checks() -> None:
    print("\n[2] 前端页面/JS/CSS 静态对账")
    pages = ["volumes.html", "extents.html", "punches.html", "journals.html",
             "scrubs.html", "snaps.html", "promotes.html", "report.html"]
    for name in pages:
        text = (FRONTEND / name).read_text(encoding="utf-8")
        check(name + " 有一致性报告导航", 'href="/report.html"' in text)

    ext = (FRONTEND / "extents.html").read_text(encoding="utf-8")
    check("extents 引 gate.js", "/static/js/gate.js" in ext)
    check("extents 有列表闸门横幅/看板/区段口按钮",
          all(m in ext for m in ('id="list-gate-banner"', 'id="gate-board"', 'id="btn-trial-writeback"', "回写禁")))

    pun = (FRONTEND / "punches.html").read_text(encoding="utf-8")
    check("punches 引 gate.js 且有嗅探附页",
          "/static/js/gate.js" in pun and 'id="sniff-box"' in pun and 'id="btn-sniff"' in pun and "假绿" in pun)

    pro = (FRONTEND / "promotes.html").read_text(encoding="utf-8")
    check("promotes 有报告详情容器与封板按钮",
          "/static/js/gate.js" in pro and 'id="report-detail-box"' in pro and 'id="btn-report-seal"' in pro)

    rep = (FRONTEND / "report.html").read_text(encoding="utf-8")
    check("report.html 完整报告页三容器齐全",
          all(m in rep for m in ("/static/js/gate.js", 'id="report-detail-box"', 'id="sniff-box"', 'id="gate-board"')))
    rjs = (FRONTEND / "js" / "pages" / "report.js").read_text(encoding="utf-8")
    check("report.js 接报告口别名 /api/reports/writeback", "/api/reports/writeback" in rjs)

    gate_js = (FRONTEND / "js" / "gate.js").read_text(encoding="utf-8")
    check("gate.js 单灯纪律 data-single 且唯一 badge 模板",
          'data-single="1"' in gate_js and gate_js.count('class="gate-badge lamp-') == 1)
    for word in ("回写禁", "拒因", "清理试图", "可推进", "可分配", "假绿", "账实一致", "正式报告"):
        check("gate.js 含关键文案「%s」" % word, word in gate_js)

    css = (FRONTEND / "css" / "sparsemap.css").read_text(encoding="utf-8")
    check("CSS 有单灯/拒因/嗅探样式",
          all(m in css for m in (".gate-badge", ".lamp-trial", ".lamp-go", ".reject-box", ".sniff-table")))

    check("后端唯一闸门模块存在", (BACKEND / "services" / "writeback_gate.py").is_file())
    check("后端别名模块 trial_gate 存在", (BACKEND / "services" / "trial_gate.py").is_file())

    node = shutil.which("node")
    if node:
        for js in ("js/gate.js", "js/pages/report.js", "js/pages/extents.js",
                   "js/pages/punches.js", "js/pages/promotes.js", "js/pages/journals.js"):
            proc = subprocess.run([node, "--check", str(FRONTEND / js)], capture_output=True, text=True)
            check("node --check " + js, proc.returncode == 0, proc.stderr.strip()[:160])
    else:
        print("  [INFO] 未找到 node，跳过 JS 语法检查")


def main() -> int:
    t_start = time.perf_counter()
    print("=" * 72)
    print("sparsemap-14 页面对账（报告详情 / 区段工作台 / 打洞附页 三页同挂）")
    print("=" * 72)
    http_base = None
    if "--http" in sys.argv:
        http_base = sys.argv[sys.argv.index("--http") + 1]
        cli = HttpClient(http_base)
        mode = "http:" + http_base
    else:
        data_dir = tempfile.mkdtemp(prefix="sm14-reconcile-")
        print("临时数据目录:", data_dir)
        cli = InProcClient(data_dir)
        mode = "in-process"
    try:
        dynamic_reconcile(cli, mode)
    except Exception as exc:
        import traceback
        traceback.print_exc()
        check("动态对账未抛异常", False, repr(exc))
    static_page_checks()

    reds = [n for n, ok, _ in checks if not ok]
    elapsed = time.perf_counter() - t_start
    print("\n" + "=" * 72)
    print("检查项 %d · 通过 %d · 红 %d" % (len(checks), len(checks) - len(reds), len(reds)))
    if reds:
        print("页面对账：RED —— 红项：")
        for n in reds:
            print("  - " + n)
        print("耗时自检：失败（%.2fs）" % elapsed)
        return 1
    print("页面对账：GREEN —— 三页同挂回写禁、零假绿、争用零涨边、账实一致、单灯纪律成立")
    print("耗时自检：通过（%.2fs）" % elapsed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
