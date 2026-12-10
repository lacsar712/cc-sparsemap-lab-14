/* sparsemap-14 · 一致性报告详情页：对账 + 嗅探 + 报告口回写 + 全键看板。 */
(function () {
  "use strict";
  const title = "一致性报告";

  function currentKey() {
    const el = document.getElementById("report-key");
    return ((el && el.value) || "PRM-A").trim();
  }

  async function loadDetail() {
    const key = currentKey();
    const box = document.getElementById("report-detail-box");
    try {
      const data = await SMGate.reportDetail(key);
      SMGate.renderReportDetail(box, data);
      return data;
    } catch (e) {
      if (box) box.innerHTML = "<div class='reject-box'>报告详情读取失败：" + SMGate.esc(e.message || e) + "</div>";
      throw e;
    }
  }

  async function loadSniff() {
    const key = currentKey();
    const box = document.getElementById("sniff-box");
    try {
      const data = await SMGate.sniff(key);
      SMGate.renderSniff(box, data);
      const out = document.getElementById("sniff-out");
      if (out) {
        out.textContent = JSON.stringify({
          key: data.key, verdict: data.verdict, progress: data.progress,
          fake_green_count: data.fake_green_count, reject_reason: data.reject_reason
        }, null, 2);
      }
      return data;
    } catch (e) {
      if (box) box.innerHTML = "<div class='reject-box'>嗅探失败：" + SMGate.esc(e.message || e) + "</div>";
      throw e;
    }
  }

  async function loadBoard() {
    const board = await SMGate.surfaces();
    SMGate.renderBoard(document.getElementById("gate-board"), board);
    return board;
  }

  async function reloadAll() {
    await Promise.allSettled([loadDetail(), loadSniff(), loadBoard()]);
  }

  function bind() {
    SM.wireChrome();
    const params = new URLSearchParams(location.search);
    const qkey = params.get("key");
    if (qkey) document.getElementById("report-key").value = qkey;

    document.getElementById("btn-report-load").onclick = () => {
      reloadAll().catch((e) => SM.flash(e, true));
    };
    document.getElementById("report-key").addEventListener("keydown", (e) => {
      if (e.key === "Enter") reloadAll().catch((x) => SM.flash(x, true));
    });
    document.getElementById("btn-sniff").onclick = () => {
      loadSniff().catch((e) => SM.flash(e, true));
    };
    document.getElementById("btn-report-seal").onclick = async () => {
      const key = currentKey();
      const btn = document.getElementById("btn-report-seal");
      btn.disabled = true;
      try {
        await SMGate.seal(key, "已升正");
        SM.flash("报告 " + key + " 已标记正式封板，回写口封死", false);
        await reloadAll();
      } catch (e) {
        SM.flash(e, true);
      } finally {
        btn.disabled = false;
      }
    };
    document.getElementById("btn-report-writeback").onclick = async () => {
      const key = currentKey();
      const mapText = document.getElementById("report-map-text").value;
      const out = document.getElementById("report-writeback-out");
      const btn = document.getElementById("btn-report-writeback");
      btn.disabled = true;
      try {
        const res = await SM.post("/api/reports/writeback", { key: key, map_text: mapText, port: "report" });
        out.textContent = JSON.stringify({ ok: true, key: res.key, batch_id: res.batch_id, edge_count: res.edge_count, trial_count: res.trial_count }, null, 2);
        SM.flash("报告口回写被接受为在途试图（未进现行图）", false);
      } catch (ex) {
        out.textContent = "报告口回写被闸门拒绝：\n" + (ex.message || ex);
        SM.flash(ex, true);
      } finally {
        btn.disabled = false;
        await reloadAll();
      }
    };
    document.addEventListener("smgate:changed", () => { reloadAll().catch(() => {}); });
  }

  function start() {
    bind();
    setTimeout(async () => {
      try {
        await SM.boot(title);
        await reloadAll();
      } catch (e) { SM.flash(e, true); }
    }, 50);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
