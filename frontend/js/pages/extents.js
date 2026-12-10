(function () {
  const api = "/api/extents";
  const title = "区段分配";
  async function refreshGate() {
    try {
      const key = (document.getElementById("trial-key") || {}).value || "VOL-A";
      const st = await SMGate.state(key.trim());
      SMGate.renderStateBanner(document.getElementById("list-gate-banner"), st);
    } catch (e) {
      const box = document.getElementById("list-gate-banner");
      if (box) box.innerHTML = "<div class='reject-box'>回写闸门状态读取失败：" + SMGate.esc(e.message || e) + "</div>";
    }
    try {
      const board = await SMGate.surfaces();
      SMGate.renderBoard(document.getElementById("gate-board"), board);
    } catch (e) {
      const box = document.getElementById("gate-board");
      if (box) box.textContent = "闸门看板读取失败：" + (e.message || e);
    }
  }
  async function refresh() {
    const rows = await SM.get(api);
    SM.renderTable(document.getElementById("data-table"), rows.items || [], ["id", "status", "ext_code"]);
    const sum = await SM.get(api + "/summary");
    const bundle = await SM.get(api + "/bundle");
    const page = await SM.get(api + "/page");
    document.getElementById("summary-box").textContent = JSON.stringify({
      summary: sum,
      page: page,
      bundle_head: (bundle.lines || []).slice(0, 2),
      writeback_gate_board_red: (page.writeback_gate_board || {}).red_count
    }, null, 2);
    await refreshGate();
  }
  function bind() {
    SM.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((e) => SM.flash(e, true));
    document.getElementById("action-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const fd = new FormData(e.target);
        const body = {};
        fd.forEach((v, k) => { body[k] = v; });
        await SM.post(api, body);
        SM.flash(title + "已写入", false);
        e.target.reset();
        await refresh();
      } catch (ex) { SM.flash(ex, true); }
    };
    document.getElementById("btn-cross").onclick = async () => {
      try {
        const ref = document.getElementById("cross-ref").value.trim();
        const out = await SM.get("/api/gate/snapshot?ref=" + encodeURIComponent(ref));
        document.getElementById("cross-out").textContent = JSON.stringify(out, null, 2);
        SM.renderReadiness(document.getElementById("readiness-box"), out.readiness);
      } catch (ex) { SM.flash(ex, true); }
    };

    const bp = document.getElementById("btn-probe");
    if (bp) bp.onclick = async () => {
      try {
        const out = await SM.post("/api/map/probe", { text: document.getElementById("probe-text").value });
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { SM.flash(ex, true); }
    };

    const tw = document.getElementById("btn-trial-writeback");
    if (tw) tw.onclick = async () => {
      const key = (document.getElementById("trial-key").value || "").trim() || "VOL-A";
      const mapText = document.getElementById("probe-text").value;
      const out = document.getElementById("trial-writeback-out");
      tw.disabled = true;
      try {
        // 区段口别名路由；后端同一咽喉按报告键裁定，正式键返回 409 + 回写禁拒因。
        const res = await SM.post("/api/extents/trial-writeback", { key: key, map_text: mapText, port: "segment" });
        out.textContent = JSON.stringify({ ok: true, key: res.key, batch_id: res.batch_id, edge_count: res.edge_count, trial_count: res.trial_count }, null, 2);
        SM.flash("试区段图已回写（在途试图 " + res.trial_count + " 条，未进现行区段）", false);
        await refreshGate();
      } catch (ex) {
        out.textContent = "回写被闸门拒绝：\n" + (ex.message || ex);
        SM.flash(ex, true);
        // 被拒后必须立刻重读闸门：页面要亮回写禁/试图灯，而不是残留可分配假象。
        await refreshGate();
      } finally {
        tw.disabled = false;
      }
    };

    document.addEventListener("smgate:changed", (ev) => {
      if (ev.detail && ev.detail.key) refreshGate().catch(() => {});
    });
  }
  function start() {
    bind();
    setTimeout(async () => {
      try { await SM.boot(title); await refresh(); }
      catch (e) { SM.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
