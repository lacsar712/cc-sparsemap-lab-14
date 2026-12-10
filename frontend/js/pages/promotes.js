(function () {
  const api = "/api/promotes";
  const title = "升正放行";
  async function loadReport() {
    const key = ((document.getElementById("report-key") || {}).value || "PRM-A").trim();
    const box = document.getElementById("report-detail-box");
    const full = document.getElementById("btn-report-full");
    if (full) full.setAttribute("href", "/report.html?key=" + encodeURIComponent(key));
    try {
      const data = await SMGate.reportDetail(key);
      SMGate.renderReportDetail(box, data);
    } catch (e) {
      if (box) box.innerHTML = "<div class='reject-box'>报告详情读取失败：" + SMGate.esc(e.message || e) + "</div>";
      SM.flash(e, true);
    }
  }
  async function refreshGateBoard() {
    try {
      const board = await SMGate.surfaces();
      SMGate.renderBoard(document.getElementById("gate-board"), board);
    } catch (e) { /* 看板失败不阻塞升正表 */ }
  }
  async function refresh() {
    const rows = await SM.get(api);
    SM.renderTable(document.getElementById("data-table"), rows.items || [], ["id", "status", "promo_code"]);
    const sum = await SM.get(api + "/summary");
    const bundle = await SM.get(api + "/bundle");
    const page = await SM.get(api + "/page");
    document.getElementById("summary-box").textContent = JSON.stringify({
      summary: sum,
      page: page,
      bundle_head: (bundle.lines || []).slice(0, 2)
    }, null, 2);
    await refreshGateBoard();
    await loadReport();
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

    const rl = document.getElementById("btn-report-load");
    if (rl) rl.onclick = () => loadReport().catch((e) => SM.flash(e, true));
    const rs = document.getElementById("btn-report-seal");
    if (rs) rs.onclick = async () => {
      const key = ((document.getElementById("report-key") || {}).value || "PRM-A").trim();
      rs.disabled = true;
      try {
        await SMGate.seal(key, "已升正");
        SM.flash("报告 " + key + " 已封板：试区段图回写口封死，三页同挂回写禁", false);
        await refresh();
      } catch (ex) { SM.flash(ex, true); } finally { rs.disabled = false; }
    };
    const rk = document.getElementById("report-key");
    if (rk) rk.addEventListener("keydown", (e) => { if (e.key === "Enter") loadReport().catch((x) => SM.flash(x, true)); });
    document.addEventListener("smgate:changed", () => { refreshGateBoard().catch(() => {}); loadReport().catch(() => {}); });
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
