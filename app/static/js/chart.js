/* ECharts 渲染。
 *
 * 依赖全局 echarts：index.html 用普通 <script> 引入
 * /static/vendor/echarts.min.js（本地内置，离线可用）。
 * 模块里直接读 window.echarts 即可，不需要 import。
 */
import { currentConv } from "./store.js";

export function mountCharts(root) {
  if (!window.echarts) return;
  const c = currentConv();
  if (!c) return;
  const holders = root.querySelectorAll("[data-chart]");
  let done = 0;
  c.messages.forEach(m => {
    if (m.loading || m.error || !m.data || !m.data.chart) return;
    const d = m.data;
    if (!d.chart.series || !d.chart.series.length) return;
    const el = holders[done++];
    if (!el) return;
    const isLine = d.chart_type === "line";
    const xs = d.chart.x || [];
    const inst = echarts.init(el);
    inst.setOption({
      tooltip: { trigger: "axis" },
      legend: { show: d.chart.series.length > 1, top: 0, textStyle: { fontSize: 11, color: "#8a919f" } },
      // containLabel：不让 Y 轴大数字（1,800,000）被裁成 ,800,000
      grid: { left: 8, right: 16, top: 26, bottom: 8, containLabel: true },
      xAxis: {
        type: "category",
        data: xs,
        axisLine: { lineStyle: { color: "#ebedf0" } },
        axisTick: { show: false },
        axisLabel: {
          fontSize: 11, color: "#8a919f",
          // 超过 6 个标签就斜排，8 个以上会重叠
          rotate: xs.length > 6 ? 30 : 0,
          interval: 0,
        },
      },
      yAxis: {
        type: "value",
        axisLabel: {
          fontSize: 11, color: "#8a919f",
          formatter: (v) => {
            const n = Number(v);
            if (!isFinite(n)) return v;
            if (Math.abs(n) >= 1e8) return (n / 1e8).toFixed(1).replace(/\.0$/, "") + "亿";
            if (Math.abs(n) >= 1e4) return (n / 1e4).toFixed(1).replace(/\.0$/, "") + "万";
            return n;
          },
        },
        splitLine: { lineStyle: { color: "#f2f3f5" } },
      },
      series: d.chart.series.map(s => ({
        name: s.name, type: isLine ? "line" : "bar",
        smooth: isLine, symbolSize: 5, data: s.data, barMaxWidth: 34,
        itemStyle: { color: "#4d6bfe", borderRadius: isLine ? 0 : [4, 4, 0, 0] },
      })),
    });
    window.addEventListener("resize", () => inst.resize());
  });
}
