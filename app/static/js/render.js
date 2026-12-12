/* 渲染层：把消息 / 会话列表变成 DOM。
 *
 * 只读状态、只写 DOM，不调接口、不改数据。唯一的「外部动作」是点会话
 * 和点删除，用回调交给 app.js——若直接 import app.js 里的 switchConv，
 * render 和 app 就形成循环依赖，加载顺序一变就会拿到 undefined。
 */
import { $, threadEl, welcomeEl, scrollEl } from "./dom.js";
import { esc, mdToHtml, tableHtml } from "./format.js";
import { state, currentConv, convGroup } from "./store.js";
import { mountCharts } from "./chart.js";

// 由 app.js 注入：点会话切换 / 点 × 删除
let handlers = { onSwitch: () => {}, onDelete: () => {} };

export function setSidebarHandlers(h) {
  Object.assign(handlers, h);
}

export function renderSidebar() {
  const list = $("convList");
  list.innerHTML = "";
  $("listLabel").style.display = state.convs.length ? "block" : "none";

  const sorted = state.convs.slice().sort((a, b) => (b.updated || 0) - (a.updated || 0));
  let lastGroup = "";
  sorted.forEach(c => {
    const g = convGroup(c.updated || Date.now());
    if (g !== lastGroup) {
      const lab = document.createElement("div");
      lab.className = "group-label";
      lab.textContent = g;
      list.appendChild(lab);
      lastGroup = g;
    }
    const el = document.createElement("div");
    el.className = "conv" + (c.id === state.curId ? " active" : "");
    el.innerHTML = '<span class="conv-title">' + esc(c.title) + '</span>' +
                   '<span class="conv-del" title="删除">×</span>';
    el.querySelector(".conv-title").title = c.title;
    el.addEventListener("click", () => handlers.onSwitch(c.id));
    el.querySelector(".conv-del").addEventListener("click", (e) => handlers.onDelete(c.id, e));
    list.appendChild(el);
  });
}

export function renderThread() {
  const c = currentConv();
  threadEl.innerHTML = "";
  const msgs = c ? c.messages : [];
  welcomeEl.style.display = msgs.length ? "none" : "flex";
  msgs.forEach(m => threadEl.appendChild(renderMsg(m)));
  requestAnimationFrame(() => mountCharts(threadEl));
}

export function renderMsg(m) {
  const el = document.createElement("div");
  el.className = "msg " + m.role;

  if (m.role === "user") {
    const b = document.createElement("div");
    b.className = "bubble";
    b.textContent = m.text;
    el.appendChild(b);
    return el;
  }

  const head = document.createElement("div");
  head.className = "a-head";
  head.innerHTML =
    '<div class="a-avatar">' +
      '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2.4" stroke-linecap="round">' +
        '<path d="M4 19V9"/><path d="M10 19V5"/><path d="M16 19v-7"/><path d="M22 19V3"/>' +
      "</svg>" +
    "</div>" +
    '<span class="a-name">数据分析助手</span>';
  el.appendChild(head);

  const body = document.createElement("div");
  body.className = "a-body";

  if (m.loading) {
    body.innerHTML = '<span class="typing"><i></i><i></i><i></i></span>';
    el.appendChild(body);
    return el;
  }

  if (m.error) {
    body.innerHTML = '<div class="error-box">' + esc(m.error) + "</div>";
    el.appendChild(body);
    return el;
  }

  const d = m.data || {};

  body.innerHTML = mdToHtml(m.text || d.answer || "");

  if (d.rewritten_question && d.rewritten_question !== d.question) {
    body.innerHTML += '<div style="font-size:12px;color:#8a919f;margin-top:8px">改写为：' +
                      esc(d.rewritten_question) + "</div>";
  }

  if (d.sql) {
    body.appendChild(collapsible("执行的 SQL", '<pre class="sql-pre">' + esc(d.sql) + "</pre>", false));
  }

  if (d.chart_type === "number" && d.chart) {
    const num = document.createElement("div");
    num.style.margin = "14px 0";
    num.innerHTML = '<div class="bignum">' + esc(String(d.chart.value)) +
                    "<small>" + esc(d.chart.label || "") + "</small></div>";
    body.appendChild(num);
  } else if (d.chart && d.chart.series && d.chart.series.length) {
    const wrap = document.createElement("div");
    wrap.style.margin = "14px 0";
    const ch = document.createElement("div");
    ch.className = "chart";
    ch.setAttribute("data-chart", "1");
    wrap.appendChild(ch);
    body.appendChild(wrap);
  }

  if (d.result && d.result.rows && d.result.rows.length) {
    const rows = d.result.rows;
    // 超过 12 行折叠：长表格会把结论挤到屏幕外
    const many = rows.length > 12;
    const html = tableHtml(d.result);
    if (many) {
      body.appendChild(collapsible("查询结果（" + rows.length + " 行）", html, false));
    } else {
      const t = document.createElement("div");
      t.style.marginTop = "14px";
      t.innerHTML = html;
      body.appendChild(t);
    }
  } else if (d.chart_type) {
    const n = document.createElement("div");
    n.className = "trunc-note";
    n.textContent = "查询结果为空（0 行）";
    body.appendChild(n);
  }

  const meta = document.createElement("div");
  meta.className = "meta";
  const bits = [];
  if (d.latency_ms != null) bits.push("⏱ " + (d.latency_ms / 1000).toFixed(1) + "s");
  if (d.cached) bits.push("⚡ 缓存命中");
  if (d.usage && d.usage.total_tokens != null) {
    // 拆开展示：total 含缓存命中部分，只看它无法判断「贵是因为内容胖，
    // 还是缓存没命中」。命中量单独标出来，缓存是否生效一眼可见
    const u = d.usage;
    const hit = u.cached_tokens || 0;
    const inp = u.prompt_tokens || 0;
    const out = u.completion_tokens || 0;
    bits.push(hit > 0
      ? u.total_tokens + " tokens（命中 " + hit + " / 输入 " + inp + " / 输出 " + out + "）"
      : u.total_tokens + " tokens（输入 " + inp + " / 输出 " + out + "）");
  }
  if (d.tool_names && d.tool_names.length) bits.push(d.tool_names.join(" → "));
  if (d.fast_path) bits.push("快速路径");
  if (d.planner) bits.push("计划路径");
  if (d.subqueries) bits.push("探路查询 " + d.subqueries);
  meta.innerHTML = bits.map(b => "<span>" + esc(b) + "</span>").join("");
  body.appendChild(meta);

  // 操作条：复制回答 / 复制 SQL
  const acts = document.createElement("div");
  acts.className = "msg-acts";
  const copyBtn = actBtn("复制");
  copyBtn.addEventListener("click", () => copyText(m.text || d.answer || "", copyBtn));
  acts.appendChild(copyBtn);
  if (d.sql) {
    const sqlBtn = actBtn("复制 SQL");
    sqlBtn.addEventListener("click", () => copyText(d.sql, sqlBtn));
    acts.appendChild(sqlBtn);
  }
  body.appendChild(acts);

  if (state.showDebug && d.steps && d.steps.length) {
    body.appendChild(collapsible("工具调用过程（" + d.steps.length + " 步）", stepsHtml(d.steps), false));
  }

  el.appendChild(body);
  return el;
}

export function scrollToBottom(smooth) {
  requestAnimationFrame(() => {
    scrollEl.scrollTo({ top: scrollEl.scrollHeight, behavior: smooth ? "smooth" : "auto" });
  });
}

/* ---------------- 内部工具 ---------------- */

function actBtn(label) {
  const b = document.createElement("button");
  b.type = "button";
  b.className = "act";
  b.innerHTML =
    '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' +
      '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>' +
    "</svg><span>" + label + "</span>";
  return b;
}

function copyText(text, btn) {
  const done = () => {
    const label = btn.querySelector("span");
    const old = label.textContent;
    label.textContent = "已复制";
    btn.classList.add("done");
    setTimeout(() => { label.textContent = old; btn.classList.remove("done"); }, 1400);
  };
  // clipboard API 只在 https / localhost 可用，内网 http 部署会退化
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(() => fallbackCopy(text, done));
  } else {
    fallbackCopy(text, done);
  }
}

function fallbackCopy(text, done) {
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.cssText = "position:fixed;top:-9999px;opacity:0";
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand("copy"); done(); } catch (e) { /* 浏览器不支持时静默 */ }
  ta.remove();
}

function collapsible(title, innerHtml, open) {
  const d = document.createElement("details");
  d.className = "block";
  if (open) d.open = true;
  d.innerHTML = "<summary>" + esc(title) + '</summary><div class="block-body">' + innerHtml + "</div>";
  return d;
}

function stepsHtml(steps) {
  let h = '<div class="steps">';
  steps.forEach((s, i) => {
    h += '<div class="step"><span class="idx">' + (i + 1) + "</span><div>" +
      '<span class="name">' + esc(s.tool) + "</span>" +
      '<span class="lat">' + (s.latency_ms != null ? s.latency_ms + "ms" : "") + "</span>" +
      '<div class="prev">' + esc(s.result_preview || "") + "</div></div></div>";
  });
  return h + "</div>";
}
