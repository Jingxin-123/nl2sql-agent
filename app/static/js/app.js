/* 入口 + 控制器：把 store（数据）、render（视图）、api（网络）串起来。
 *
 * 这一层是唯一允许「改状态 + 调接口 + 重渲染」的地方。模块拆开之前，
 * 这三件事混在每个函数里，改一处渲染常常顺手改了数据，排查时无从下手。
 */
import { $, threadEl, welcomeEl, inputEl, sendBtn } from "./dom.js";
import * as api from "./api.js";
import {
  state, DEBUG_KEY, COLLAPSE_KEY,
  loadConvs, saveConvs, currentConv, createConv, removeConv,
} from "./store.js";
import { renderSidebar, renderThread, renderMsg, scrollToBottom, setSidebarHandlers } from "./render.js";
import { mountCharts } from "./chart.js";
import { esc } from "./format.js";

/* ---------------- 登录守卫 ---------------- */
// 页面路由不做服务端校验，由这里判：没有有效 token 就去登录页
if (!api.token()) {
  location.replace("/login?next=" + encodeURIComponent(location.pathname));
}

/* ---------------- 会话切换 ---------------- */

function newConv() {
  const c = createConv();
  saveConvs();
  renderSidebar();
  renderThread();
  $("topTitle").textContent = "新对话";
  inputEl.focus();
  return c;
}

function switchConv(id) {
  if (state.busy) return;
  state.curId = id;
  renderSidebar();
  renderThread();
  const c = currentConv();
  $("topTitle").textContent = c ? c.title : "新对话";
  scrollToBottom(false);
}

function deleteConv(id, ev) {
  ev.stopPropagation();
  const r = removeConv(id);
  if (!r) return;
  if (r.wasCurrent) {
    if (state.convs.length) {
      state.curId = state.convs[0].id;
      $("topTitle").textContent = state.convs[0].title;
    } else {
      newConv();
      return;
    }
  }
  saveConvs();
  renderSidebar();
  renderThread();
}

/* ---------------- 发送 ---------------- */

async function send() {
  const text = inputEl.value.trim();
  if (!text || state.busy) return;

  let c = currentConv();
  if (!c) { newConv(); c = currentConv(); }

  inputEl.value = "";
  inputEl.style.height = "auto";
  state.busy = true;
  sendBtn.disabled = true;

  c.messages.push({ role: "user", text: text });
  // 首条问题时用问题当标题，否则侧栏全是「新对话」
  if (c.title === "新对话") {
    c.title = text.length > 26 ? text.slice(0, 26) + "…" : text;
    $("topTitle").textContent = c.title;
    renderSidebar();
  }
  welcomeEl.style.display = "none";
  threadEl.appendChild(renderMsg(c.messages[c.messages.length - 1]));

  const loading = { role: "assistant", loading: true };
  c.messages.push(loading);
  const loadEl = renderMsg(loading);
  threadEl.appendChild(loadEl);
  scrollToBottom(true);

  try {
    const { ok, status, data } = await api.askQuestion({ question: text, sessionId: c.sid });

    loadEl.remove();
    c.messages = c.messages.filter(m => m !== loading);

    // 401 由 api 层统一处理（清 token + 跳登录），这里只管退出
    if (status === 401) return;

    if (!ok) {
      const detail = typeof data.detail === "string"
        ? data.detail
        : JSON.stringify(data.detail || "查询失败");
      const err = { role: "assistant", error: detail };
      c.messages.push(err);
      threadEl.appendChild(renderMsg(err));
    } else {
      if (data.session_id) c.sid = data.session_id;
      const msg = { role: "assistant", text: data.answer || "", data: data };
      c.messages.push(msg);
      threadEl.appendChild(renderMsg(msg));
      requestAnimationFrame(() => mountCharts(threadEl));
    }

    c.updated = Date.now();
    saveConvs();
    scrollToBottom(true);
  } catch (e) {
    // 走到这里说明是网络层异常（断网、DNS、CORS），后端 5xx 走的是上面的 !ok
    loadEl.remove();
    c.messages = c.messages.filter(m => m !== loading);
    const err = { role: "assistant", error: "网络错误：" + e };
    c.messages.push(err);
    threadEl.appendChild(renderMsg(err));
    scrollToBottom(true);
  } finally {
    state.busy = false;
    sendBtn.disabled = false;
    inputEl.focus();
  }
}

/* ---------------- 欢迎页示例 ---------------- */

const EXAMPLES = [
  ["每个类目的销售额", "按类目聚合，自动生成柱状图",
   '<path d="M4 19V9"/><path d="M10 19V5"/><path d="M16 19v-7"/><path d="M22 19V3"/>'],
  ["复购率是多少？", "下单次数 ≥ 2 的用户占比",
   '<path d="M17 2l4 4-4 4"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><path d="M7 22l-4-4 4-4"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/>'],
  ["销售额最高的 5 个商品", "Top-N 排序查询",
   '<path d="M3 3v18h18"/><path d="M7 15l4-5 3 3 5-7"/>'],
  ["按月统计销售额", "时间序列，自动切换折线图",
   '<rect x="3" y="4" width="18" height="18" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>'],
];

function renderExamples() {
  const box = $("cards");
  box.innerHTML = "";
  EXAMPLES.forEach(([q, d, icon]) => {
    const el = document.createElement("div");
    el.className = "card-q";
    el.innerHTML =
      '<div class="card-ic"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" ' +
      'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + icon + "</svg></div>" +
      '<div class="card-tx"><b>' + esc(q) + "</b><span>" + esc(d) + "</span></div>";
    el.addEventListener("click", () => { inputEl.value = q; send(); });
    box.appendChild(el);
  });
}

/* ---------------- 健康状态 ---------------- */

async function loadHealth() {
  try {
    const { data: d } = await api.health();
    const ok = d.db_connected && d.llm_configured;
    $("dot").className = "dot " + (ok ? "ok" : "err");
    const parts = [];
    parts.push(d.db_connected ? "数据库正常" : "数据库断开");
    parts.push(d.llm_configured ? "LLM 就绪" : "LLM 未配置");
    parts.push(d.redis_connected ? "缓存启用" : "缓存降级");
    $("dotText").textContent = parts.join(" · ");
    $("dotText").title = parts.join("\n");
  } catch (e) {
    $("dot").className = "dot err";
    $("dotText").textContent = "服务未连接";
  }
}

/* ---------------- 事件 ---------------- */

setSidebarHandlers({ onSwitch: switchConv, onDelete: deleteConv });

sendBtn.addEventListener("click", send);

inputEl.addEventListener("keydown", (e) => {
  // isComposing：中文输入法选词时的回车不能当成发送
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    send();
  }
});
inputEl.addEventListener("input", () => {
  inputEl.style.height = "auto";
  inputEl.style.height = Math.min(inputEl.scrollHeight, 160) + "px";
});

$("newBtn").addEventListener("click", () => { if (!state.busy) newConv(); });

$("collapseBtn").addEventListener("click", () => {
  document.body.classList.toggle("collapsed");
  localStorage.setItem(COLLAPSE_KEY, document.body.classList.contains("collapsed") ? "1" : "0");
});

$("debugBtn").addEventListener("click", () => {
  state.showDebug = !state.showDebug;
  localStorage.setItem(DEBUG_KEY, state.showDebug ? "1" : "0");
  $("debugBtn").classList.toggle("on", state.showDebug);
  renderThread();
});

$("userBtn").addEventListener("click", (e) => {
  e.stopPropagation();
  $("userMenu").classList.toggle("open");
});
document.addEventListener("click", () => $("userMenu").classList.remove("open"));

$("menuStats").addEventListener("click", async () => {
  $("userMenu").classList.remove("open");
  try {
    const { data } = await api.cacheStats();
    alert("缓存统计\n" + JSON.stringify(data, null, 2));
  } catch (e) { alert("读取失败：" + e); }
});

$("logoutBtn").addEventListener("click", async () => {
  // 先清后端会话再清 token：反过来的话请求就带不上鉴权头了
  const c = currentConv();
  if (c && c.sid) {
    try { await api.resetSession(c.sid); } catch (e) { /* 清空失败不影响本地退出 */ }
  }
  api.clearAuth();
  location.replace("/login");
});

/* ---------------- 初始化 ---------------- */

(function init() {
  state.showDebug = localStorage.getItem(DEBUG_KEY) === "1";
  $("debugBtn").classList.toggle("on", state.showDebug);
  if (localStorage.getItem(COLLAPSE_KEY) === "1") document.body.classList.add("collapsed");
  if (window.innerWidth < 860) document.body.classList.add("collapsed");

  state.convs = loadConvs();
  if (state.convs.length) {
    state.curId = state.convs[0].id;
    $("topTitle").textContent = state.convs[0].title;
  } else {
    newConv();
  }
  renderSidebar();
  renderThread();
  renderExamples();
  loadHealth();
  inputEl.focus();
})();
