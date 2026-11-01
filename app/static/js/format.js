/* 纯函数：转义、轻量 Markdown、数字格式化、表格 HTML。
 *
 * 这一层不碰 DOM、不读全局状态，给定输入就有确定输出——所以要写单测
 * 也是最容易下手的模块。
 */
export function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

/* 只覆盖模型实际会输出的那几种：代码块、行内代码、加粗、标题、列表。
 * 不引 Markdown 库——多 30KB 换几个用不上的语法不值得。 */
export function mdToHtml(src) {
  const blocks = [];
  let t = esc(src || "").replace(/```[a-zA-Z]*\n?([\s\S]*?)```/g, (m, code) => {
    blocks.push(code.replace(/\n+$/, ""));
    return "\u0000" + (blocks.length - 1) + "\u0000";
  });
  t = t.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  t = t.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  t = t.replace(/^#{1,4}\s+(.+)$/gm, "<h4>$1</h4>");
  t = t.replace(/^\s*[-*]\s+(.+)$/gm, '<div class="li">· $1</div>');
  t = t.replace(/\n/g, "<br>");
  t = t.replace(/\u0000(\d+)\u0000/g, (m, i) => '<pre class="code">' + blocks[+i] + "</pre>");
  return t;
}

export function fmtNum(v) {
  if (typeof v !== "number" || !isFinite(v)) return String(v);
  return Number.isInteger(v)
    ? v.toLocaleString("zh-CN")
    : v.toLocaleString("zh-CN", { maximumFractionDigits: 2 });
}

export function tableHtml(result) {
  const cols = result.columns || [];
  const rows = result.rows || [];
  if (!cols.length || !rows.length) return "";
  // 数值列右对齐，读起来更像报表
  const isNum = cols.map(c => rows.some(r => typeof r[c] === "number"));
  let h = '<div class="tbl-wrap"><table><thead><tr>';
  cols.forEach((c, i) => {
    h += "<th" + (isNum[i] ? ' class="num"' : "") + ">" + esc(c) + "</th>";
  });
  h += "</tr></thead><tbody>";
  rows.forEach(r => {
    h += "<tr>";
    cols.forEach((c, i) => {
      const v = r[c];
      const txt = (v === null || v === undefined) ? "-"
        : (typeof v === "number" ? fmtNum(v) : v);
      h += "<td" + (isNum[i] ? ' class="num"' : "") + ">" + esc(txt) + "</td>";
    });
    h += "</tr>";
  });
  h += "</tbody></table></div>";
  if (result.truncated) {
    h += '<div class="trunc-note">共 ' + result.row_count + " 行，仅展示前 " + rows.length + " 行</div>";
  }
  return h;
}
