// Отрисовка результата GenBI: график (SVG), таблица, SQL, выгрузка CSV. Без внешних библиотек.
const SERIES_COLORS = ["#a31551", "#e2206f", "#4a0221"];
const TABLE_PREVIEW_ROWS = 15;
const SVG_NS = "http://www.w3.org/2000/svg";

const fmt = (v) =>
  typeof v === "number"
    ? v.toLocaleString("ru-RU", { maximumFractionDigits: 2 })
    : v ?? "—";

function svg(tag, attrs = {}, text) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (text !== undefined) el.textContent = text;
  return el;
}

function niceMax(v) {
  if (v <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(v));
  return [1, 2, 2.5, 5, 10].map((m) => m * p).find((m) => m >= v);
}

// Компактные числа для оси: 650 млн, 20 тыс
function compact(v) {
  const a = Math.abs(v);
  const f = (x, unit) => `${x.toLocaleString("ru-RU", { maximumFractionDigits: 1 })} ${unit}`;
  if (a >= 1e9) return f(v / 1e9, "млрд");
  if (a >= 1e6) return f(v / 1e6, "млн");
  if (a >= 1e4) return f(v / 1e3, "тыс");
  return fmt(v);
}

// Подписи оси X: годовые даты → «1993», месячные → «1993-07», длинные — с многоточием
function labelFormatter(values) {
  const s = values.map((v) => String(v ?? ""));
  if (s.every((v) => /^\d{4}-01-01$/.test(v))) return (v) => String(v).slice(0, 4);
  if (s.every((v) => /^\d{4}-\d{2}-01$/.test(v))) return (v) => String(v).slice(0, 7);
  return (v) => {
    const t = String(v ?? "");
    return t.length > 16 ? t.slice(0, 15) + "…" : t;
  };
}

function renderChart(result) {
  const { chart, columns, rows } = result;
  const xi = columns.indexOf(chart.x);
  const ys = chart.y.map((c) => columns.indexOf(c));
  const label = labelFormatter(rows.map((r) => r[xi]));
  const labels = rows.map((r) => label(r[xi]));
  const W = 640, R = 12, T = 12, L = 58;
  const n = rows.length;
  const step0 = (W - L - R) / n;
  const longest = Math.max(...labels.map((t) => t.length));
  const rotate = longest * 6.2 > step0 - 4; // не помещаются горизонтально — поворачиваем
  const B = rotate ? Math.min(24 + longest * 4.2, 90) : 28;
  const H = 230 + B;
  const pw = W - L - R, ph = H - T - B;
  const max = niceMax(Math.max(...rows.flatMap((r) => ys.map((i) => r[i] ?? 0))));
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart", role: "img" });

  for (let k = 0; k <= 4; k++) {
    const y = T + ph - (ph * k) / 4;
    root.append(svg("line", { x1: L, x2: W - R, y1: y, y2: y, class: "grid" }));
    root.append(svg("text", { x: L - 6, y: y + 4, class: "tick", "text-anchor": "end" }, compact((max * k) / 4)));
  }
  const step = pw / n;
  const labelEvery = Math.ceil(n / 12);
  labels.forEach((text, j) => {
    if (j % labelEvery) return;
    const x = L + step * (j + 0.5), y = H - B + 16;
    const attrs = rotate
      ? { x, y, class: "tick", "text-anchor": "end", transform: `rotate(-35 ${x} ${y})` }
      : { x, y, class: "tick", "text-anchor": "middle" };
    root.append(svg("text", attrs, text));
  });

  const yOf = (v) => T + ph - (ph * (v ?? 0)) / max;
  if (chart.type === "bar") {
    const bw = (step * 0.8) / ys.length;
    rows.forEach((r, j) => ys.forEach((yi, s) => {
      const x = L + step * j + step * 0.1 + bw * s;
      const rect = svg("rect", { x, y: yOf(r[yi]), width: Math.max(bw - 1, 1),
        height: T + ph - yOf(r[yi]), fill: SERIES_COLORS[s], rx: 2 });
      rect.append(svg("title", {}, `${label(r[xi])}: ${fmt(r[yi])}`));
      root.append(rect);
    }));
  } else {
    ys.forEach((yi, s) => {
      const pts = rows.map((r, j) => `${L + step * (j + 0.5)},${yOf(r[yi])}`).join(" ");
      root.append(svg("polyline", { points: pts, fill: "none", stroke: SERIES_COLORS[s], "stroke-width": 2.5 }));
      rows.forEach((r, j) => {
        const dot = svg("circle", { cx: L + step * (j + 0.5), cy: yOf(r[yi]), r: 3.5, fill: SERIES_COLORS[s] });
        dot.append(svg("title", {}, `${label(r[xi])}: ${fmt(r[yi])}`));
        root.append(dot);
      });
    });
  }

  const wrap = document.createElement("div");
  wrap.className = "chart-wrap";
  if (ys.length > 1) {
    const legend = document.createElement("div");
    legend.className = "legend";
    chart.y.forEach((name, s) => {
      const item = document.createElement("span");
      item.innerHTML = `<i style="background:${SERIES_COLORS[s]}"></i>`;
      item.append(name);
      legend.append(item);
    });
    wrap.append(legend);
  }
  wrap.append(root);
  return wrap;
}

function renderTable(result) {
  const { columns, rows } = result;
  const table = document.createElement("table");
  const head = table.createTHead().insertRow();
  columns.forEach((c) => (head.insertCell().textContent = c));
  const body = table.createTBody();
  const fill = (limit) => {
    body.innerHTML = "";
    rows.slice(0, limit).forEach((r) => {
      const tr = body.insertRow();
      r.forEach((v) => {
        const td = tr.insertCell();
        td.textContent = fmt(v);
        if (typeof v === "number") td.className = "num";
      });
    });
  };
  fill(TABLE_PREVIEW_ROWS);
  const wrap = document.createElement("div");
  wrap.className = "table-wrap";
  wrap.append(table);
  if (rows.length > TABLE_PREVIEW_ROWS) {
    const more = document.createElement("button");
    more.type = "button";
    more.className = "link";
    more.textContent = `Показать все строки (${rows.length})`;
    more.onclick = () => { fill(rows.length); more.remove(); };
    wrap.append(more);
  }
  return wrap;
}

function toCSV({ columns, rows }) {
  const esc = (v) => {
    const s = v == null ? "" : String(v);
    return /[",;\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
  };
  return [columns, ...rows].map((r) => r.map(esc).join(",")).join("\n");
}

function renderSqlResult(el, result) {
  if (!result) return;
  const box = document.createElement("div");
  box.className = "sql-result";
  if (result.chart) box.append(renderChart(result));
  if (result.rows.length) box.append(renderTable(result));
  else box.insertAdjacentHTML("beforeend", '<p class="muted">Запрос не вернул строк.</p>');

  const footer = document.createElement("div");
  footer.className = "sql-footer";
  const details = document.createElement("details");
  details.innerHTML = "<summary>SQL-запрос</summary>";
  const pre = document.createElement("pre");
  pre.textContent = result.sql;
  details.append(pre);
  footer.append(details);
  if (result.rows.length) {
    const csv = document.createElement("button");
    csv.type = "button";
    csv.className = "link";
    csv.textContent = "Скачать CSV";
    csv.onclick = () => {
      const blob = new Blob(["﻿" + toCSV(result)], { type: "text/csv;charset=utf-8" });
      const a = Object.assign(document.createElement("a"), {
        href: URL.createObjectURL(blob), download: "bankmate_result.csv" });
      a.click();
      URL.revokeObjectURL(a.href);
    };
    footer.append(csv);
  }
  const note = document.createElement("span");
  note.className = "muted";
  note.textContent = `${result.row_count}${result.truncated ? "+" : ""} строк`;
  footer.append(note);
  box.append(footer);
  el.append(box);
}
