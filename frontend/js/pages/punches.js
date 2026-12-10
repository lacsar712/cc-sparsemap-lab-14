(function () {
  const api = "/api/punches";
  const title = "打洞回收";
  async function refreshGate() {
    const key = ((document.getElementById("sniff-key") || {}).value || "VOL-A").trim();
    try {
      const st = await SMGate.state(key);
      SMGate.renderStateBanner(document.getElementById("list-gate-banner"), st);
    } catch (e) {
      const box = document.getElementById("list-gate-banner");
      if (box) box.innerHTML = "<div class='reject-box'>回写闸门状态读取失败：" + SMGate.esc(e.message || e) + "</div>";
    }
    try {
      const board = await SMGate.surfaces();
      SMGate.renderBoard(document.getElementById("gate-board"), board);
    } catch (e) { /* 看板失败不阻塞打洞主表 */ }
  }
  async function runSniff() {
    const key = ((document.getElementById("sniff-key") || {}).value || "VOL-A").trim();
    const box = document.getElementById("sniff-box");
    try {
      const data = await SMGate.sniff(key);
      SMGate.renderSniff(box, data);
      const out = document.getElementById("sniff-out");
      if (out) out.textContent = JSON.stringify({
        key: data.key, verdict: data.verdict, progress: data.progress,
        fake_green_count: data.fake_green_count, reject_reason: data.reject_reason
      }, null, 2);
      if (data.fake_green_count > 0) SM.flash("嗅探出现可分配假绿 " + data.fake_green_count + " 条", true);
    } catch (e) {
      if (box) box.innerHTML = "<div class='reject-box'>嗅探失败：" + SMGate.esc(e.message || e) + "</div>";
      SM.flash(e, true);
    }
  }
  async function refresh() {
    const rows = await SM.get(api);
    SM.renderTable(document.getElementById("data-table"), rows.items || [], ["id", "status", "punch_code"]);
    const sum = await SM.get(api + "/summary");
    const bundle = await SM.get(api + "/bundle");
    const page = await SM.get(api + "/page");
    document.getElementById("summary-box").textContent = JSON.stringify({
      summary: sum,
      page: page,
      bundle_head: (bundle.lines || []).slice(0, 2),
      sniff_fake_green: ((page.sniff || {}).progress || {}).fake_green
    }, null, 2);
    await refreshGate();
    await runSniff();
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
        const out = await SM.post("/api/map/punch", {
          ext_start: document.getElementById("ext-start").value,
          ext_len: document.getElementById("ext-len").value,
          hole_start: document.getElementById("hole-start").value,
          hole_len: document.getElementById("hole-len").value
        });
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { SM.flash(ex, true); }
    };

    const bs = document.getElementById("btn-sniff");
    if (bs) bs.onclick = () => runSniff().catch((e) => SM.flash(e, true));
    const sk = document.getElementById("sniff-key");
    if (sk) sk.addEventListener("change", () => { refreshGate().catch(() => {}); runSniff().catch(() => {}); });
    document.addEventListener("smgate:changed", () => {
      refreshGate().catch(() => {});
      runSniff().catch(() => {});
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
