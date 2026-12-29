"use strict";

(() => {
  for (const button of document.querySelectorAll(".category-toggle")) {
    const children = document.getElementById(button.getAttribute("aria-controls"));
    button.addEventListener("click", () => {
      children.hidden = !children.hidden;
      button.setAttribute("aria-expanded", String(!children.hidden));
      if (window.Chart) {
        dismiss();
        if (!children.hidden) drawMeters(children);
      }
    });
  }
  if (!window.Chart) return;

  const tooltip = document.createElement("div");
  tooltip.className = "report-tooltip";
  tooltip.hidden = true;
  tooltip.setAttribute("aria-hidden", "true");
  document.body.append(tooltip);
  const status = document.querySelector("#chart-status");
  const compact = new Intl.NumberFormat("ko-KR", {notation: "compact", maximumFractionDigits: 1});
  const colors = {income: "#067456", expense: "#b73542", net: "#2459ce",
                  total: "#067456", debt: "#b73542", prior: "#78869e"};
  const defaults = {
    responsive: true, maintainAspectRatio: false, animation: false, events: [],
    plugins: {legend: {display: false}, tooltip: {enabled: false}},
  };
  let active;

  function dismiss() {
    if (!active) return;
    const {chart} = active;
    active = null;
    tooltip.hidden = true;
    status.textContent = "";
    chart.setActiveElements([]);
    chart.draw();
  }

  function show(chart, index, title, lines, x, y, keyboard) {
    if (active?.chart === chart && active.index === index && active.keyboard === keyboard) return;
    if (active?.chart !== chart) dismiss();
    active = {chart, index, keyboard};
    const points = chart.data.datasets.flatMap((set, datasetIndex) =>
      set.data[index] == null ? [] : [{datasetIndex, index}]);
    chart.setActiveElements(points);
    chart.draw();

    const heading = document.createElement("strong");
    heading.textContent = title;
    tooltip.replaceChildren(heading);
    for (const [name, value, color] of lines) {
      const row = document.createElement("div");
      const label = document.createElement("span");
      if (color) label.style.setProperty("--dot", color);
      label.textContent = name;
      row.append(label, value ?? "—");
      tooltip.append(row);
    }
    if (keyboard) status.textContent = [title, ...lines.map(([n, v]) => n + " " + (v ?? "없음"))].join(", ");
    tooltip.hidden = false;
    const rect = chart.canvas.getBoundingClientRect();
    const left = rect.left + x;
    const top = rect.top + y;
    const {offsetWidth: width, offsetHeight: height} = tooltip;
    const rightLimit = document.documentElement.clientWidth - width - 8;
    const ring = chart.config.type === "doughnut";
    const right = (ring ? rect.right : left) + 14;
    const before = (ring ? rect.left : left) - width - 14;
    let tx = right <= rightLimit ? right : before;
    let ty = top - height / 2;
    if (tx < 8 || document.documentElement.clientWidth < 500) {
      tx = left - width / 2;
      ty = rect.top >= height + 20 ? rect.top - height - 10 : rect.bottom + 10;
    }
    tooltip.style.left = Math.max(8, Math.min(tx, rightLimit)) + "px";
    tooltip.style.top = Math.max(8, Math.min(ty, innerHeight - height - 8)) + "px";
  }

  function interact(chart, count, select) {
    const canvas = chart.canvas;
    const link = canvas.closest(".ring-card");
    function point(event) {
      if (link) {
        const [item] = chart.getElementsAtEventForMode(event, "point", {intersect: true}, false);
        if (item) select(item.index, false);
        else dismiss();
      } else {
        const index = chart.scales.x.getValueForPixel(event.offsetX);
        if (index >= 0 && index < count && chart.isPointInArea({x: event.offsetX, y: event.offsetY})) {
          select(index, false);
        } else dismiss();
      }
    }
    let touch = false;
    canvas.addEventListener("pointerdown", e => {
      touch = e.pointerType === "touch";
      point(e);
    });
    canvas.addEventListener("pointermove", point);
    canvas.addEventListener("pointerleave", e => { if (e.pointerType === "mouse") dismiss(); });
    // 터치로 조각을 확인할 때는 이동하지 않는다. 카드의 제목·금액과 Enter는 상세 링크를 유지한다.
    if (link) canvas.addEventListener("click", e => {
      if (touch && active?.chart === chart) e.preventDefault();
    });
    keyboard(link || canvas, chart, count, select);
  }

  function keyboard(control, chart, count, select) {
    control.setAttribute("aria-describedby", "chart-keys");
    control.addEventListener("blur", () => {
      if (active?.chart === chart) dismiss();
    });
    control.addEventListener("keydown", e => {
      const index = active?.chart === chart ? active.index : -1;
      const next = {ArrowLeft: index < 0 ? count - 1 : index - 1, ArrowRight: index + 1,
                    Home: 0, End: count - 1}[e.key];
      if (next == null) return;
      e.preventDefault();
      select(Math.max(0, Math.min(count - 1, next)), true);
    });
  }

  document.addEventListener("pointerdown", e => { if (e.target !== active?.chart.canvas) dismiss(); });
  document.addEventListener("pointercancel", dismiss);
  document.addEventListener("keydown", e => { if (e.key === "Escape") dismiss(); });
  window.addEventListener("scroll", dismiss, {passive: true});
  window.addEventListener("resize", dismiss);

  const plot = document.querySelector(".plot canvas");
  if (plot) {
    const {labels, plots, extras} = JSON.parse(document.querySelector("#trend-data").textContent);
    const datasets = plots.map(({label, style, values}) => {
      const bar = style === "income" || style === "expense";
      return {
        label, data: values.map(Number), type: bar ? "bar" : "line", order: bar ? 1 : 0,
        backgroundColor: colors[style] + (bar ? "c0" : ""), borderColor: colors[style],
        borderWidth: bar ? 0 : 2.5, borderRadius: 3, pointRadius: 2.5, pointHoverRadius: 5,
        borderDash: {prior: [7, 5], debt: [7, 5], total: [2, 4]}[style],
      };
    });
    const guide = {
      id: "dateGuide",
      beforeDatasetsDraw(chart) {
        if (active?.chart !== chart) return;
        const {ctx, chartArea, scales} = chart;
        ctx.save();
        ctx.strokeStyle = "#94a6c2";
        ctx.beginPath();
        const x = scales.x.getPixelForValue(active.index);
        ctx.moveTo(x, chartArea.top);
        ctx.lineTo(x, chartArea.bottom);
        ctx.stroke();
        ctx.restore();
      },
    };
    plot.closest(".trend").hidden = false;
    const chart = new Chart(plot, {
      type: "line", data: {labels, datasets}, plugins: [guide],
      options: {...defaults, scales: {
        x: {offset: true, grid: {display: false}, ticks: {maxRotation: 0, autoSkipPadding: 12,
          callback: i => labels[i].includes("-") ? Number(labels[i].slice(5, 7)) + "월" : labels[i]}},
        y: {beginAtZero: true, border: {display: false},
          grid: {color: ctx => ctx.tick.value === 0 ? "#a9b7ca" : "#e7edf7"},
          ticks: {maxTicksLimit: 6, precision: 0, callback: n => compact.format(n)}},
      }},
    });
    interact(chart, Math.max(...datasets.map(d => d.data.length)), (index, keyboard) => {
      const lines = plots.map(p => [p.label, p.values[index] == null ? "—" : won(BigInt(p.values[index])), colors[p.style]]);
      lines.push(...Object.entries(extras[index] || {}));
      show(chart, index, labels[index], lines, chart.scales.x.getPixelForValue(index), chart.height / 2, keyboard);
    });
    document.querySelector(".daily-data")?.classList.add("report-sr");
  }

  for (const canvas of document.querySelectorAll(".ring canvas")) {
    const rows = JSON.parse(canvas.closest(".ring-card").querySelector("script").textContent);
    const chart = new Chart(canvas, {
      type: "doughnut",
      data: {datasets: [{data: rows.map(r => Number(r.amount)), backgroundColor: rows.map(r => r.color),
                         borderWidth: 1, hoverOffset: 6}]},
      options: {...defaults, cutout: "66%", layout: {padding: 3}},
    });
    interact(chart, rows.length, (index, keyboard) => {
      const row = rows[index];
      const {x, y} = chart.getDatasetMeta(0).data[index].getCenterPoint();
      show(chart, index, row.name, [["금액", won(BigInt(row.amount)), row.color], ["구성비", row.share],
                                    ["거래 건수", row.count + "건"]], x, y, keyboard);
    });
  }

  function drawMeters(container) {
    for (const canvas of container.querySelectorAll(".meter canvas")) {
      if (!canvas.closest("[hidden]") && !Chart.getChart(canvas)) drawMeter(canvas);
    }
  }

  function drawMeter(canvas) {
    const child = canvas.closest(".subcategories");
    const {name, value, max, share, change} = canvas.dataset;
    const chart = new Chart(canvas, {
      type: "bar", data: {labels: [name], datasets: [{data: [Number(value)], backgroundColor: child ? "#82a9ef" : colors.net,
        borderRadius: 6, borderSkipped: false, barThickness: 6, minBarLength: 1}]},
      options: {...defaults, indexAxis: "y", scales: {
        x: {display: false, min: 0, max: Number(max)}, y: {display: false},
      }},
    });
    const lines = [["지출", won(BigInt(value))], [child ? "분류 내 비율" : "비율", share], ["전월 대비", change]];
    const display = e => show(chart, 0, name, lines, e.offsetX, 0, false);
    canvas.addEventListener("pointerenter", display);
    canvas.addEventListener("pointerdown", display);
    canvas.addEventListener("pointerleave", e => { if (e.pointerType === "mouse") dismiss(); });
    // 표의 기존 버튼·링크를 이용해 막대마다 별도의 탭 정지점을 만들지 않는다.
    const control = canvas.closest("summary") || canvas.closest("tr").querySelector("button, a");
    keyboard(control, chart, 1, () => show(chart, 0, name, lines, chart.width / 2, 0, true));
  }
  drawMeters(document);
})();
