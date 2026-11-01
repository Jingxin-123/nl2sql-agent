/* DOM 引用集中在这里。
 *
 * 原来这些 const 全在页面顶部，谁都直接用；拆成模块后各取一份会出现
 * 「两个模块各存一个引用」的问题——引用本身没问题，但改 id 时要改多处。
 * 集中一处，改 id 只改这里。
 *
 * 注意：`<script type="module">` 默认 defer，执行时 DOM 已解析完，
 * 所以顶层取元素是安全的。
 */
export const $ = (id) => document.getElementById(id);

export const scrollEl = $("scroll");
export const threadEl = $("thread");
export const welcomeEl = $("welcome");
export const inputEl = $("input");
export const sendBtn = $("sendBtn");
