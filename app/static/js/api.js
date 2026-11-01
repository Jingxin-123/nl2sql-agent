/* 网络层：token 管理 + 所有后端调用。
 *
 * 拆出来之前，四处 fetch 各自拼 header、各自判 401。现在只有这里知道
 * 接口路径和鉴权格式：换地址、加公共请求头、改 401 处理，都是改一个文件。
 *
 * 约定：不抛异常，统一返回 {ok, status, data}。网络错误由调用方 catch——
 * 这是刻意保留的，因为「网络断了」和「后端返回 500」在 UI 上要显示不同的话。
 */
export const TOKEN_KEY = "nl2sql_token";
export const EXP_KEY = "nl2sql_token_exp";

export function token() {
  const t = localStorage.getItem(TOKEN_KEY);
  const exp = Number(localStorage.getItem(EXP_KEY) || 0);
  if (!t) return "";
  if (exp && Date.now() > exp) { clearAuth(); return ""; }
  return t;
}

export function clearAuth() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(EXP_KEY);
}

export async function request(path, { method = "GET", body } = {}) {
  const headers = {};
  if (body) headers["Content-Type"] = "application/json";
  const t = token();
  if (t) headers["Authorization"] = "Bearer " + t;

  const r = await fetch(path, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });

  // 401 集中处理：token 过期就清掉并踢回登录页，调用方不用各自判
  if (r.status === 401) {
    clearAuth();
    location.replace("/login");
    return { ok: false, status: 401, data: {} };
  }

  const data = await r.json().catch(() => ({}));
  return { ok: r.ok, status: r.status, data };
}

/* debug 恒为 true：steps 只在「调用过程」开关打开时才渲染，
 * 但开关是随时可切的，请求时不知道用户下一秒会不会打开。
 * trace 的传输成本远小于「打开开关发现历史消息没有 trace」。 */
export function askQuestion({ question, sessionId }) {
  return request("/api/query", {
    method: "POST",
    body: { question, debug: true, session_id: sessionId || null },
  });
}

export function health() {
  return request("/health");
}

export function cacheStats() {
  return request("/api/cache/stats");
}

export function resetSession(sid) {
  return request("/api/session/reset", {
    method: "POST",
    body: { question: "-", session_id: sid },
  });
}
