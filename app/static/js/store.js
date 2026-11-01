/* 会话状态 + localStorage 持久化。
 *
 * 这一层只有数据操作，不碰 DOM、不做渲染——所以 newConv / switchConv
 * 这类「改状态 + 重渲染」的动作放在 app.js，由它组合 store 和 render。
 *
 * 状态统一挂在 state 对象上而不是模块顶层 let：ES module 的 `let` 是
 * 模块私有绑定，别的模块 import 进来只能读不能写（写了不报错但不生效，
 * 是最难查的一类 bug）。挂在对象属性上就没有这个问题。
 */
export const CONV_KEY = "nl2sql_convs_v1";
export const DEBUG_KEY = "nl2sql_debug";
export const COLLAPSE_KEY = "nl2sql_collapsed";

export const state = {
  convs: [],
  curId: null,
  busy: false,
  showDebug: false,
};

export function uid() {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 7);
}

/* 超出 localStorage 配额时放弃持久化，不影响当前会话——
 * 内存里的对话还在，只是刷新后丢。这比抛异常中断发送要好。 */
export function saveConvs() {
  try {
    const slim = state.convs.slice(0, 30).map(c => ({
      id: c.id, title: c.title, sid: c.sid, updated: c.updated,
      messages: c.messages.filter(m => !m.loading).map(m => {
        const out = { role: m.role, text: m.text, ...m.data };
        // 单条结果最多存 100 行：一个 1000 行的表格能直接撑爆 5MB 配额
        if (out.result && out.result.rows && out.result.rows.length > 100) {
          out.result = Object.assign({}, out.result, {
            rows: out.result.rows.slice(0, 100), truncated: true,
          });
        }
        return out;
      }),
    }));
    localStorage.setItem(CONV_KEY, JSON.stringify(slim));
  } catch (e) { /* 配额满：放弃持久化 */ }
}

export function loadConvs() {
  try {
    const raw = localStorage.getItem(CONV_KEY);
    return raw ? JSON.parse(raw) : [];
  } catch (e) { return []; }
}

export function currentConv() {
  return state.convs.find(c => c.id === state.curId) || null;
}

export function createConv() {
  const c = { id: uid(), title: "新对话", sid: null, updated: Date.now(), messages: [] };
  state.convs.unshift(c);
  state.curId = c.id;
  return c;
}

/* 只负责从数组里摘掉，不决定「删完该显示哪个」——那是控制层的策略。
 * 返回 wasCurrent，调用方据此决定是否切到别的会话。 */
export function removeConv(id) {
  const i = state.convs.findIndex(c => c.id === id);
  if (i < 0) return null;
  state.convs.splice(i, 1);
  return { wasCurrent: state.curId === id };
}

export function convGroup(ts) {
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  if (ts >= today) return "今天";
  if (ts >= today - 86400000) return "昨天";
  if (ts >= today - 7 * 86400000) return "7 天内";
  return "更早";
}
