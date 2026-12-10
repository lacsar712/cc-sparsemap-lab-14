/* sparsemap-14 · 回写闸门共享前端面（报告详情 / 区段工作台 / 打洞嗅探附页）。
 * 所有裁定都来自后端 services.writeback_gate 的同一份状态；本文件只负责
 * 把唯一徽标（试图灯 / 可进灯互斥）、同一条拒因、嗅探进度与对账渲染出来，
 * 不在前端自行判定「可分配」，从根上杜绝假绿与双灯并写。
 */
(function () {
  "use strict";
  const G = (window.SMGate = window.SMGate || {});
  let role = "";
  let clearBound = false;

  function esc(s) {
    return String(s === null || s === undefined ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  G.esc = esc;

  async function me() {
    if (role) return role;
    try {
      const r = await SM.get("/api/me");
      role = (r.user && r.user.role) || "";
    } catch (e) { role = ""; }
    return role;
  }
  G.me = me;

  function applyRole(root) {
    const ro = role;
    (root || document).querySelectorAll("[data-gate-write]").forEach((btn) => {
      if (ro === "observer") { btn.disabled = true; btn.title = "只读账号不可操作"; }
    });
  }
  G.applyRole = applyRole;

  // ---- API 薄封装：所有入口最终打到同一个闸门咽喉 ----
  G.state = (key) => SM.get("/api/gate/state?key=" + encodeURIComponent(key || ""));
  G.surfaces = () => SM.get("/api/gate/surfaces");
  G.reconcile = (key) => SM.get("/api/gate/reconcile?key=" + encodeURIComponent(key || ""));
  G.reportDetail = (key) => SM.get("/api/gate/report-detail?key=" + encodeURIComponent(key || ""));
  G.sniff = (key, payload) => SM.post("/api/gate/sniff", Object.assign({ key: key || "" }, payload || {}));
  G.clearTrial = (key) => SM.post("/api/gate/clear-trial", { key: key });
  G.seal = (key, status) => SM.post("/api/gate/seal", { key: key, status: status || "已升正" });
  G.writeback = (url, payload) => SM.post(url || "/api/gate/writeback", payload || {});
  G.metrics = () => SM.get("/api/gate/metrics");

  /* 唯一徽标：后端 badge 已保证 XOR；这里再按 kind 只渲染一个灯，
   * 并带 data-single="1" 供静态/对账脚本核验「试图灯与可进灯禁并写」。 */
  function lampBadge(badge) {
    const b = badge || { kind: "open", label: "回写口状态未知", tone: "steel" };
    const kind = b.kind || "open";
    const tone = b.tone || "steel";
    const icon = kind === "trial" ? "⛔" : kind === "go" ? "✅" : kind === "trial_draft" ? "🕓" : "🔓";
    return '<span class="gate-badge lamp-' + esc(kind) + ' tone-' + esc(tone) +
      '" data-lamp="' + esc(b.lamp || kind) + '" data-kind="' + esc(kind) +
      '" data-single="1"><span class="gate-lamp-dot" aria-hidden="true"></span>' +
      icon + " " + esc(b.label || "") + "</span>";
  }
  G.lampBadge = lampBadge;

  function sealChip(st) {
    if (st.sealed) {
      return '<span class="gate-seal-chip sealed" data-seal="1">🔒 回写禁 · 正式报告封板</span>';
    }
    return '<span class="gate-seal-chip open" data-seal="0">🔓 回写口开放 · 报告未正式</span>';
  }

  function clearButton(key, count) {
    if (!count) return "";
    return '<button type="button" class="btn-gate-clear" data-gate-clear="' + esc(key) +
      '" data-gate-write="1">清理试图（' + Number(count) + ' 条影子边）</button>';
  }

  /* 页面顶部横幅：封板chip + 唯一灯 + 三页共挂的同一条拒因 + 清理动作。 */
  G.renderStateBanner = function (el, st) {
    if (!el || !st) return;
    const reason = st.reject_reason || "";
    const notice = st.notice || "";
    el.setAttribute("data-gate-banner", st.key || "");
    el.innerHTML =
      '<div class="gate-banner" data-gate-banner-inner="' + esc(st.key || "") + '">' +
        '<div class="gate-banner-head">' + sealChip(st) + lampBadge(st.badge) +
          '<span class="gate-key">报告键：<b>' + esc(st.key) + '</b>' +
            (st.aliases && st.aliases.length > 1 ? ' <span class="muted">（别名 ' + esc(st.aliases.join(" / ")) + "）</span>" : "") +
          "</span>" +
        "</div>" +
        (reason ? '<div class="reject-box" data-gate-reject="1"><b>拒因（报告详情 / 区段工作台 / 打洞附页同源）：</b>' + esc(reason) + "</div>" : "") +
        (notice ? '<div class="gate-notice" data-gate-notice="1">' + esc(notice) + "</div>" : "") +
        '<div class="gate-banner-meta">试图边 <b data-gate-trial-count="' + esc(st.key) + '">' +
          Number(st.trial_count || 0) + '</b> · 现行区段 ' + Number(st.segment_edge_count || 0) +
          " · 打洞边 " + Number(st.punch_edge_count || 0) +
          " · 可推进：" + (st.advanceable ? "是（仅按正式现行图）" : "否") +
          (st.writeback_forbidden ? " · 试区段图回写口：<b class='gate-word-ban'>封死</b>" : " · 试区段图回写口：开放") +
        "</div>" +
        '<div class="gate-banner-actions">' + clearButton(st.key, st.trial_count) +
          '<a class="gate-link" href="/report.html?key=' + encodeURIComponent(st.key) + '">查看一致性报告详情 →</a>' +
        "</div>" +
      "</div>";
    applyRole(el);
  };

  /* 三页共用的键看板：每个键一行，一行里只有一个灯。 */
  G.renderBoard = function (el, board) {
    if (!el || !board) return;
    const items = board.items || [];
    el.setAttribute("data-gate-board", "1");
    if (!items.length) { el.innerHTML = '<p class="muted">暂无报告键闸门状态。</p>'; return; }
    const rows = items.map((it) => {
      const reason = it.reject_reason || "";
      return '<div class="gate-row' + (it.sealed && it.trial_count > 0 ? " is-red" : "") +
        '" data-gate-row="' + esc(it.key) + '">' +
        '<div class="gate-row-main"><span class="gate-row-key"><b>' + esc(it.key) + "</b></span>" +
          sealChip(it) + lampBadge(it.badge) +
          '<span class="gate-counts">试图 <b>' + Number(it.trial_count || 0) + "</b> · 区段 " +
            Number(it.segment_edge_count || 0) + " · 打洞 " + Number(it.punch_edge_count || 0) + "</span>" +
        "</div>" +
        (reason ? '<div class="reject-box compact" data-gate-reject="1">' + esc(reason) + "</div>" : "") +
        '<div class="gate-row-actions">' + clearButton(it.key, it.trial_count) +
          '<a class="gate-link" href="/report.html?key=' + encodeURIComponent(it.key) + '">报告详情</a>' +
          '<a class="gate-link" href="/punches.html?key=' + encodeURIComponent(it.key) + '">打洞嗅探附页</a>' +
        "</div>" +
      "</div>";
    }).join("");
    el.innerHTML =
      '<div class="gate-board-head">回写闸门看板 · 共 ' + board.count +
        " 键 · 封板 " + Number(board.sealed_count || 0) + " · 挂回写禁且有未清试图 " +
        "<b class='" + (board.red_count ? "gate-word-ban" : "") + "'>" + Number(board.red_count || 0) + "</b> 键（红）</div>" +
      '<div class="gate-board">' + rows + "</div>";
    applyRole(el);
  };

  /* 打洞嗅探附页：进度条 + 逐边裁定表；假绿计数必须显式为 0。 */
  G.renderSniff = function (el, data) {
    if (!el || !data) return;
    const p = data.progress || {};
    const total = Number(p.total || 0);
    const pct = Number(p.percent || (total ? Math.round(100 * Number(p.checked || 0) / total) : 100));
    const fake = Number(data.fake_green_count || p.fake_green || 0);
    const verdictZh = data.verdict === "blocked"
      ? "<span class='chip warn'>嗅探裁定：发现非法回写/影子试图 —— 不得亮可分配假绿</span>"
      : data.verdict === "clean"
        ? "<span class='chip ok'>嗅探裁定：正式报告账实一致 —— 现行边可推进</span>"
        : "<span class='chip'>嗅探裁定：报告未正式 —— 试图在途，不作为现行</span>";
    const rows = (data.edges || []).map((e) => {
      const alloc = e.allocatable
        ? '<span class="chip ok">可分配</span>'
        : (e.authoritative ? '<span class="chip warn">不可分配/异常</span>'
                           : '<span class="chip warn">不可分配（影子试图 · 回写禁）</span>');
      const bd = e.badge || {};
      return "<tr" + (e.authoritative ? "" : ' class="row-shadow"') + ">" +
        "<td>" + esc(e.layer) + "</td>" +
        "<td>" + esc(e.ref || "") + "</td>" +
        "<td>" + (e.start === null || e.start === undefined ? "—" : esc(e.start)) + "</td>" +
        "<td>" + (e.length === null || e.length === undefined ? "—" : esc(e.length)) + "</td>" +
        "<td>" + esc(e.source || "") + "</td>" +
        "<td>" + alloc + "</td>" +
        "<td>" + lampBadge({ kind: bd.kind, label: bd.label, tone: bd.tone, lamp: bd.kind }) + "</td>" +
        "<td class='sniff-reason'>" + esc(e.reason || "") + "</td>" +
      "</tr>";
    }).join("");
    el.setAttribute("data-gate-sniff", data.key || "");
    el.innerHTML =
      '<div class="sniff-head">' + verdictZh + lampBadge(data.badge) + "</div>" +
      '<div class="sniff-progress">' +
        '<div class="progress-track"><div class="progress-fill' + (fake ? " bad" : "") +
          '" style="width:' + Math.max(0, Math.min(100, pct)) + '%"></div></div>' +
        '<div class="sniff-stats">扫描 ' + Number(p.checked || 0) + "/" + total +
          " · 现行正常 " + Number(p.current_ok || 0) +
          " · 拦截/影子 " + Number(p.blocked || 0) +
          " · 真绿（权威现行可分配）" + Number(p.green || 0) +
          ' · <b data-fake-green="1">假绿 ' + fake + "</b>" +
          (fake ? ' <span class="chip warn">假绿未消除 · 失败</span>' : ' <span class="chip ok">假绿 0</span>') +
        "</div>" +
      "</div>" +
      (data.reject_reason ? '<div class="reject-box" data-gate-reject="1"><b>拒因：</b>' + esc(data.reject_reason) + "</div>" : "") +
      '<div class="table-wrap sniff-table-wrap"><table class="sniff-table"><thead><tr>' +
        "<th>层</th><th>边/编号</th><th>起点LBA</th><th>长度</th><th>来源</th><th>可分配判定</th><th>当班灯</th><th>原因</th>" +
        "</tr></thead><tbody>" + (rows || '<tr><td colspan="8" class="muted">无嗅探边</td></tr>') + "</tbody></table></div>";
    applyRole(el);
  };

  /* 一致性报告详情：主行 + 唯一灯 + 账实计数 + 对账检查 + 三页拒因。 */
  G.renderReportDetail = function (el, data) {
    if (!el || !data) return;
    const rec = data.reconcile || {};
    const gate = data.gate || {};
    const main = data.report_main || {};
    const counts = rec.counts || {};
    const checks = rec.checks || [];
    const checkHtml = checks.map((c) =>
      '<li class="check-' + (c.ok ? "ok" : "bad") + '"><span class="chip ' + (c.ok ? "ok" : "warn") + '">' +
        (c.ok ? "通过" : "对不齐") + "</span> <b>" + esc(c.code) + "</b> · " + esc(c.surface) +
        " — " + esc(c.detail) + "</li>").join("");
    const mismatchHtml = (rec.mismatches || []).length
      ? '<div class="reject-box" data-gate-reject="1"><b>账实不一致项：</b><ul>' +
        rec.mismatches.map((m) => "<li>" + esc(m.code) + "（" + esc(m.surface) + "）：" + esc(m.detail) + "</li>").join("") +
        "</ul></div>"
      : '<div class="gate-notice"><b>账实一致：</b>报告主行、区段边、打洞边与影子试图计数全部对得上。</div>';
    el.setAttribute("data-gate-detail", data.key || "");
    el.innerHTML =
      '<div class="report-detail-top">' +
        "<div><h3>报告主行 · " + esc(data.key) + '</h3>' +
          '<table class="kv-table"><tbody>' +
            "<tr><th>状态</th><td>" + SM.chipForStatus(main.status || gate.official ? (gate.official ? "已升正" : (main.status || "草稿")) : (main.status || "草稿")) + "</td></tr>" +
            "<tr><th>正式标记</th><td>" + (gate.official ? '<span class="chip ok">official=1 / 已升正</span>' : '<span class="chip">未正式</span>') + "</td></tr>" +
            "<tr><th>卷册</th><td>" + esc(gate.vol_code || main.vol_code || "") + "</td></tr>" +
            "<tr><th>快照</th><td>" + esc(gate.snap_code || main.snap_code || "") + "</td></tr>" +
            "<tr><th>放行编号</th><td>" + esc(gate.promo_code || main.promo_code || "") + "</td></tr>" +
            "<tr><th>钉印摘要</th><td class='mono'>" + esc((rec.digest && rec.digest.live) || "") +
              (rec.digest && rec.digest.match === true ? ' <span class="chip ok">钉印一致</span>' : "") + "</td></tr>" +
          "</tbody></table></div>" +
        '<div class="report-badge-col">' + sealChip(gate) + lampBadge(data.badge || gate.badge) +
          '<div class="gate-banner-actions">' + clearButton(data.key, counts.trial_edges || gate.trial_count) +
            '<button type="button" class="btn-gate-seal" data-gate-seal="' + esc(data.key) + '" data-gate-write="1">标记正式封板</button>' +
          "</div>" +
        "</div>" +
      "</div>" +
      mismatchHtml +
      '<div class="reconcile-counts">' +
        countCard("报告主行", counts.report_main) + countCard("钉住区段", counts.pinned_edges) +
        countCard("区段边", counts.segment_edges) + countCard("打洞边", counts.punch_edges) +
        countCard("影子试图", counts.trial_edges, counts.trial_edges > 0 && gate.official) +
      "</div>" +
      '<ul class="reconcile-checks">' + checkHtml + "</ul>" +
      '<div class="surface-reasons"><h4>三页同挂拒因（同一报告键 · 同一条裁定）</h4>' +
        reasonBlock("报告详情", (data.reasons || {}).report_detail) +
        reasonBlock("区段分配工作台列表", (data.reasons || {}).extents) +
        reasonBlock("打洞嗅探附页进度", (data.reasons || {}).punches) +
      "</div>";
    applyRole(el);
  };

  function countCard(label, n, red) {
    return '<div class="count-card' + (red ? " red" : "") + '"><span class="count-num">' + Number(n || 0) +
      '</span><span class="count-label">' + esc(label) + "</span></div>";
  }
  function reasonBlock(surface, text) {
    return '<div class="reason-line"><b>' + esc(surface) + "：</b>" +
      (text ? '<span data-gate-reason="1">' + esc(text) + "</span>" : '<span class="muted">（无拒因）</span>') + "</div>";
  }

  /* 清理/封板后统一刷新页面上所有闸门容器，保证三页状态一起换边。 */
  G.refreshAll = async function () {
    const jobs = [];
    document.querySelectorAll("[data-gate-banner]").forEach((el) => {
      const key = el.getAttribute("data-gate-banner") || "";
      jobs.push(G.state(key).then((st) => G.renderStateBanner(el, st)).catch(() => {}));
    });
    document.querySelectorAll("[data-gate-board]").forEach((el) => {
      jobs.push(G.surfaces().then((b) => G.renderBoard(el, b)).catch(() => {}));
    });
    document.querySelectorAll("[data-gate-sniff]").forEach((el) => {
      const key = el.getAttribute("data-gate-sniff") || "";
      jobs.push(G.sniff(key).then((d) => G.renderSniff(el, d)).catch(() => {}));
    });
    document.querySelectorAll("[data-gate-detail]").forEach((el) => {
      const key = el.getAttribute("data-gate-detail") || "";
      jobs.push(G.reportDetail(key).then((d) => G.renderReportDetail(el, d)).catch(() => {}));
    });
    await Promise.all(jobs);
    return me();
  };

  function bindGlobalClicks() {
    if (clearBound) return;
    clearBound = true;
    document.addEventListener("click", async (ev) => {
      const clearBtn = ev.target.closest ? ev.target.closest("[data-gate-clear]") : null;
      const sealBtn = ev.target.closest ? ev.target.closest("[data-gate-seal]") : null;
      if (clearBtn) {
        ev.preventDefault();
        const key = clearBtn.getAttribute("data-gate-clear");
        clearBtn.disabled = true;
        try {
          const r = await G.clearTrial(key);
          if (window.SM && SM.flash) SM.flash("已清理 " + (r.cleared || 0) + " 条试图边，两侧徽标切换为可推进（回写口仍封死）", false);
          await G.refreshAll();
          document.dispatchEvent(new CustomEvent("smgate:changed", { detail: { key: key, action: "clear" } }));
        } catch (e) {
          clearBtn.disabled = false;
          if (window.SM && SM.flash) SM.flash(e, true);
        }
        return;
      }
      if (sealBtn) {
        ev.preventDefault();
        const key = sealBtn.getAttribute("data-gate-seal");
        sealBtn.disabled = true;
        try {
          await G.seal(key);
          if (window.SM && SM.flash) SM.flash("报告 " + key + " 已标记正式封板，试区段图回写口封死", false);
          await G.refreshAll();
          document.dispatchEvent(new CustomEvent("smgate:changed", { detail: { key: key, action: "seal" } }));
        } catch (e) {
          sealBtn.disabled = false;
          if (window.SM && SM.flash) SM.flash(e, true);
        }
      }
    });
  }

  G.init = function () {
    bindGlobalClicks();
    me().then(() => applyRole(document));
  };

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", G.init);
  else G.init();
})();
