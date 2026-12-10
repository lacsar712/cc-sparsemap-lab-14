#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sparsemap-14 聚合吞吐压测 + 内存曲线自检。

两种模式：
  直连模式（默认）：在独立临时数据目录里起服务层，对已封板报告键用
      报告口/区段口双口并发抢写，统计拒绝吞吐、试图计数零增长、RSS 曲线；
  HTTP 模式（--http http://127.0.0.1:15113）：登录真实 uvicorn，走
      /api/extents/trial-writeback 与 /api/reports/writeback 双口，
      并周期性拉 /api/gate/metrics 采服务端 RSS。

验收口径（任一不满足即 FAIL，退出码 1）：
  * 封板键的抢写必须全部被拒（accepted=0、无异常），trial_count 恒为 0；
  * 聚合吞吐不塌：并发吞吐 >= --min-ops（默认 120 ops/s，远低于本机实测）；
  * 内存曲线稳：当前 RSS 增长 < --max-rss-growth-mb（默认 160MB），
    峰值 RSS < --max-rss-mb（默认 600MB），拒因环有界（<=256）。
结尾打印「耗时自检：通过/失败」。
"""
from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

RING_MAX = 256


def current_rss_mb() -> float:
    """当前常驻 RSS（MB），读 /proc 以免 ru_maxrss 只增不减。"""
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024.0, 2)
    except Exception:
        pass
    try:
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
    except Exception:
        return 0.0


class InProcClient:
    def __init__(self, data_dir: str, key: str):
        os.environ["SPARSEMAP_DATA"] = data_dir
        from seed import seed_data
        from services import writeback_gate as wb
        seed_data()
        wb.ensure_schema()
        wb.mark_official(key, actor="stress")
        self.wb = wb
        self.key = key

    def write(self, port: str, i: int, wid: int):
        try:
            self.wb.writeback(
                {"key": self.key,
                 "edges": [{"start": 40000 + (wid * 1009 + i * 8) % 80000, "length": 8}]},
                port=port, actor="stress")
            return "accepted"
        except self.wb.WritebackBlocked:
            return "blocked"

    def state(self):
        return self.wb.gate_state(self.key)

    def metrics(self):
        return self.wb.metrics()


class HttpClient:
    def __init__(self, base: str, key: str, user: str, password: str):
        self.base = base.rstrip("/")
        self.key = key
        self.token = self._login(user, password)

    def _req(self, method: str, path: str, body=None):
        data = None
        headers = {"X-Sparsemap-Token": self.token}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            except Exception:
                return exc.code, {}

    def _login(self, user: str, password: str) -> str:
        status, data = self._req_raw("/api/login", {"username": user, "password": password})
        if status != 200 or not data.get("token"):
            raise RuntimeError("登录失败 status=" + str(status))
        return data["token"]

    def _req_raw(self, path, body):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data,
                                      headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

    def seal(self):
        return self._req("POST", "/api/gate/seal", {"key": self.key, "status": "已升正"})

    def write(self, port: str, i: int, wid: int):
        path = "/api/reports/writeback" if port == "report" else "/api/extents/trial-writeback"
        status, body = self._req("POST", path, {"key": self.key,
                                                "edges": [{"start": 40000 + (wid * 1009 + i * 8) % 80000,
                                                           "length": 8}]})
        if status == 409 and body.get("code") == "WRITEBACK_SEALED":
            return "blocked"
        if status == 200:
            return "accepted"
        return "error:" + str(status) + ":" + str(body.get("error"))

    def state(self):
        _st, data = self._req("GET", "/api/gate/state?key=" + self.key)
        return data

    def metrics(self):
        _st, data = self._req("GET", "/api/gate/metrics")
        return data


def run(args) -> int:
    started = time.perf_counter()
    print("=" * 72)
    print("sparsemap-14 回写闸门 · 聚合吞吐/内存压测")
    print("模式: " + ("HTTP " + args.http if args.http else "进程内服务层"))
    print("参数: threads=%d rounds=%d key=%s" % (args.threads, args.rounds, args.key))
    print("=" * 72)

    if args.http:
        client = HttpClient(args.http, args.key, args.user, args.password)
        st, seal_body = client.seal()
        print("封板调用: HTTP", st, "official=", seal_body.get("official"))
    else:
        data_dir = args.data or tempfile.mkdtemp(prefix="sm14-stress-")
        print("数据目录:", data_dir)
        client = InProcClient(data_dir, args.key)

    rss0 = current_rss_mb()
    samples: list[dict] = []
    stop_sampler = threading.Event()

    def sampler():
        while not stop_sampler.wait(max(0.05, args.sample_interval)):
            try:
                m = client.metrics()
                samples.append({"t": round(time.perf_counter() - started, 2),
                                "rss_mb": current_rss_mb(),
                                "server_rss_mb": m.get("max_rss_mb"),
                                "denial_ring": m.get("denial_ring_size")})
            except Exception:
                samples.append({"t": round(time.perf_counter() - started, 2), "rss_mb": current_rss_mb()})

    sampler_thread = threading.Thread(target=sampler, daemon=True)
    sampler_thread.start()

    per_worker = max(1, args.rounds // args.threads)
    total = per_worker * args.threads
    barrier = threading.Barrier(args.threads)

    def worker(wid):
        barrier.wait()
        out = []
        for i in range(per_worker):
            port = "report" if (wid + i) % 2 else "segment"
            out.append(client.write(port, i, wid))
        return out

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.threads) as pool:
        results = list(pool.map(worker, range(args.threads)))
    elapsed = max(time.perf_counter() - t0, 1e-6)
    stop_sampler.set()
    sampler_thread.join(timeout=2)

    flat = [x for sub in results for x in sub]
    blocked = sum(1 for x in flat if x == "blocked")
    accepted = sum(1 for x in flat if x == "accepted")
    errors = [x for x in flat if x not in ("blocked", "accepted")]
    ops = total / elapsed

    st = client.state()
    trial_after = int(st.get("trial_count") or 0)
    metrics = client.metrics()
    rss_now = current_rss_mb()
    rss_peak = max([s.get("rss_mb", rss0) for s in samples] + [rss_now, rss0])
    rss_growth = round(rss_now - rss0, 2)
    ring_size = int(metrics.get("denial_ring_size") or 0)

    print("-" * 72)
    print("抢写总数      : %d（双口交替：报告口/区段口）" % total)
    print("被闸门拒绝    : %d" % blocked)
    print("误放行        : %d" % accepted)
    print("异常          : %d %s" % (len(errors), errors[:3]))
    print("耗时          : %.3f s" % elapsed)
    print("聚合吞吐      : %.1f ops/s（%d 线程）" % (ops, args.threads))
    print("封板后试图边  : %d（必须为 0，被拒写不得涨计数）" % trial_after)
    print("拒因环长度    : %d（有界上限 %d）" % (ring_size, RING_MAX))
    print("客户端 RSS    : 起 %.1f MB / 现 %.1f MB / 峰 %.1f MB / 增长 %.1f MB"
          % (rss0, rss_now, rss_peak, rss_growth))
    if samples:
        print("RSS 曲线采样  : " + " ".join("%.0f" % s.get("rss_mb", 0) for s in samples[-12:]))
    if metrics.get("max_rss_mb") is not None:
        print("服务端峰值RSS : %s MB（/api/gate/metrics）" % metrics.get("max_rss_mb"))
    print("闸门统计      : %s" % json.dumps(metrics.get("stats", {}), ensure_ascii=False))
    print("-" * 72)

    checks = [
        ("全部抢写被拒", blocked == total and accepted == 0 and not errors),
        ("试图边计数零增长", trial_after == 0),
        ("吞吐闸不塌(>=%d ops/s)" % args.min_ops, ops >= args.min_ops),
        ("内存增长稳定(<%.0f MB)" % args.max_rss_growth_mb, rss_growth < args.max_rss_growth_mb),
        ("内存峰值受控(<%.0f MB)" % args.max_rss_mb, rss_peak < args.max_rss_mb),
        ("拒因环有界", ring_size <= RING_MAX),
    ]
    failed = [name for name, ok in checks if not ok]
    for name, ok in checks:
        print(("  [PASS] " if ok else "  [FAIL] ") + name)

    total_elapsed = time.perf_counter() - started
    print("=" * 72)
    if failed:
        print("压测结论：RED —— 未达标项：" + "；".join(failed))
        print("耗时自检：失败（总耗时 %.2fs）" % total_elapsed)
        return 1
    print("压测结论：GREEN —— 吞吐闸未塌、内存曲线稳定、争用零涨边")
    print("耗时自检：通过（总耗时 %.2fs，聚合 %.1f ops/s）" % (total_elapsed, ops))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", default="", help="真实服务基址，如 http://127.0.0.1:15113")
    ap.add_argument("--data", default="", help="直连模式数据目录（默认临时目录）")
    ap.add_argument("--key", default="PRM-A")
    ap.add_argument("--user", default="admin")
    ap.add_argument("--password", default="admin123")
    ap.add_argument("--threads", type=int, default=16)
    ap.add_argument("--rounds", type=int, default=4000, help="抢写总次数（按线程均分）")
    ap.add_argument("--sample-interval", type=float, default=0.2)
    ap.add_argument("--min-ops", type=float, default=120.0)
    ap.add_argument("--max-rss-growth-mb", type=float, default=160.0)
    ap.add_argument("--max-rss-mb", type=float, default=600.0)
    args = ap.parse_args()
    try:
        sys.exit(run(args))
    except KeyboardInterrupt:
        print("\n中断")
        sys.exit(130)


if __name__ == "__main__":
    main()
