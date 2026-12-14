/* RedCat Studio — графики и таблицы (charts.js).
   Инлайн-SVG, без библиотек. Все цвета берутся из CSS-переменных
   (:root → --chart-*), поэтому светлая тема и смена темы перекрашивают
   графики автоматически. Загружается после ui.js, до app.js. */

function lineChart(title, labels, series, unit = '') {
  const pal = UI.chart();
  const W = 520, H = 210, P = { l: 56, r: 12, t: 10, b: 26 };
  const all = (series || []).flatMap((s) => s.values || []).filter((v) => v !== null && !isNaN(v));
  if (!all.length) return el('div', { class: 'empty tiny' }, 'нет числовых данных');
  let lo = Math.min(...all), hi = Math.max(...all);
  if (lo === hi) { lo -= 1; hi += 1; }
  const pad = (hi - lo) * 0.08; lo -= pad; hi += pad;
  const x = (i) => P.l + (i * (W - P.l - P.r)) / Math.max(1, labels.length - 1);
  const y = (v) => H - P.b - ((v - lo) / (hi - lo)) * (H - P.t - P.b);
  const colors = pal.colors;
  let svg = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(title)}">`;
  for (let i = 0; i <= 4; i++) {
    const v = lo + ((hi - lo) * i) / 4, yy = y(v);
    svg += `<line x1="${P.l}" x2="${W - P.r}" y1="${yy}" y2="${yy}" stroke="${pal.grid}" stroke-width="1"/>`;
    svg += `<text x="${P.l - 6}" y="${yy + 4}" fill="${pal.ink}" font-size="10" text-anchor="end">${fmtNum(v, Math.abs(hi) < 100 ? 1 : 0)}</text>`;
  }
  series.forEach((s, si) => {
    const pts = (s.values || []).map((v, i) => (v === null || isNaN(v) ? null : `${x(i)},${y(v)}`)).filter(Boolean);
    if (pts.length) svg += `<polyline points="${pts.join(' ')}" fill="none" stroke="${colors[si % 5]}" stroke-width="2" stroke-linejoin="round"/>`;
    (s.values || []).forEach((v, i) => {
      if (v !== null && !isNaN(v)) svg += `<circle cx="${x(i)}" cy="${y(v)}" r="2.4" fill="${colors[si % 5]}"/>`;
    });
  });
  const step = Math.ceil(labels.length / 6);
  labels.forEach((l, i) => {
    if (i % step === 0 || i === labels.length - 1) {
      svg += `<text x="${x(i)}" y="${H - 8}" fill="${pal.ink}" font-size="10" text-anchor="middle">${esc(l)}</text>`;
    }
  });
  svg += '</svg>';
  const box = el('div', {}, el('h3', {}, title), el('div', { html: svg }));
  if (series.length > 1 || unit) {
    box.appendChild(el('div', { class: 'legend' }, series.map((s, i) =>
      el('span', { html: `<i style="background:${colors[i % 5]}"></i>${esc(s.name)}${unit ? ' , ' + esc(unit) : ''}` }))));
  }
  return box;
}

function barList(rows, maxLabel = 40) {
  const list = asList(rows);
  if (!list.length) return el('div', { class: 'empty tiny' }, 'нет данных');
  const max = Math.max(...list.map((r) => Math.abs(r.value) || 0), 1);
  return el('div', {}, list.map((r) => el('div', { class: 'bar-row' },
    el('div', { title: String(r.label) }, short(r.label, maxLabel) || '(пусто)'),
    el('div', { class: 'bar-track' }, el('div', {
      class: 'bar-fill' + (r.tone ? ' fill-' + r.tone : (r.value < 0 ? ' neg' : '')),
      style: `width:${Math.max(1, (Math.abs(r.value) / max) * 100)}%`,
    })),
    el('div', { class: 'bar-val' }, fmtNum(r.value, r.digits ?? 0)))));
}

function boxPlot(rows, maxLabel = 40) {
  const valid = asList(rows).filter((r) => r.min !== null && r.min !== undefined
    && r.max !== null && r.max !== undefined);
  if (!valid.length) return el('div', { class: 'empty tiny' }, 'нет числовых данных для графика');
  const lo0 = Math.min(...valid.map((r) => r.min));
  const hi0 = Math.max(...valid.map((r) => r.max));
  const span0 = hi0 - lo0 || 1;
  const lo = lo0 - span0 * 0.03, hi = hi0 + span0 * 0.03;
  const span = hi - lo;
  const pct = (v) => Math.max(0, Math.min(100, ((v - lo) / span) * 100));
  const box = el('div', { class: 'box-legend' },
    el('span', {}, el('b', {}, '│─│'), ' мин…макс'),
    el('span', {}, el('b', {}, '▮'), ' 25-й…75-й перцентиль (IQR)'),
    el('span', {}, el('b', {}, '│'), ' медиана'));
  const list = el('div', {}, asList(rows).map((r) => {
    if (r.min === null || r.min === undefined || r.max === null || r.max === undefined) {
      return el('div', { class: 'box-row' },
        el('div', { title: String(r.label) }, short(r.label, maxLabel) || '(пусто)'),
        el('div', { class: 'box-track' }), el('div', { class: 'box-val muted' }, '—'));
    }
    const wl = pct(r.min), wr = pct(r.max);
    const p25 = r.p25 ?? r.min, p75 = r.p75 ?? r.max;
    const bl = pct(p25), br = pct(p75);
    const med = pct(r.median ?? p25);
    return el('div', { class: 'box-row' },
      el('div', { title: String(r.label) }, short(r.label, maxLabel) || '(пусто)'),
      el('div', { class: 'box-track' },
        el('div', { class: 'box-whisker', style: `left:${wl}%;width:${Math.max(0, wr - wl)}%` }),
        el('div', { class: 'box-body', style: `left:${bl}%;width:${Math.max(1, br - bl)}%` }),
        el('div', { class: 'box-median', style: `left:${med}%` })),
      el('div', { class: 'box-val' }, `медиана ${fmtNum(r.median, 2)}`));
  }));
  return el('div', {}, box, list);
}

function paretoChart(title, labels, values, cumulative) {
  const pal = UI.chart();
  const W = 640, H = 260, P = { l: 54, r: 48, t: 14, b: 34 };
  if (!asList(labels).length) return el('div', { class: 'empty tiny' }, 'нет данных');
  const maxV = Math.max(...values, 1);
  const n = labels.length;
  const plotW = W - P.l - P.r;
  const x = (i) => P.l + (i + 0.5) * (plotW / n);
  const bw = Math.max(2, (plotW / n) * 0.62);
  const yV = (v) => H - P.b - (v / maxV) * (H - P.t - P.b);
  const yC = (v) => H - P.b - (v / 100) * (H - P.t - P.b);
  const bar = pal.colors[0], amber = pal.colors[2];
  let svg = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(title)}">`;
  [0, 25, 50, 75, 100].forEach((p) => {
    const yy = yC(p);
    svg += `<line x1="${P.l}" x2="${W - P.r}" y1="${yy}" y2="${yy}" stroke="${pal.grid}" stroke-width="1"/>`;
    svg += `<text x="${W - P.r + 6}" y="${yy + 4}" fill="${pal.ink}" font-size="10">${p}%</text>`;
  });
  const y80 = yC(80);
  svg += `<line x1="${P.l}" x2="${W - P.r}" y1="${y80}" y2="${y80}" stroke="${amber}" stroke-width="1" stroke-dasharray="4 3"/>`;
  values.forEach((v, i) => {
    const bx = x(i) - bw / 2, by = yV(v);
    svg += `<rect x="${bx.toFixed(1)}" y="${by.toFixed(1)}" width="${bw.toFixed(1)}" height="${(H - P.b - by).toFixed(1)}" fill="${bar}" fill-opacity="0.55" rx="2"/>`;
  });
  const pts = cumulative.map((v, i) => `${x(i).toFixed(1)},${yC(v).toFixed(1)}`).join(' ');
  svg += `<polyline points="${pts}" fill="none" stroke="${amber}" stroke-width="2"/>`;
  cumulative.forEach((v, i) => { svg += `<circle cx="${x(i).toFixed(1)}" cy="${yC(v).toFixed(1)}" r="2.6" fill="${amber}"/>`; });
  const step = Math.max(1, Math.ceil(n / 8));
  labels.forEach((l, i) => {
    if (i % step === 0 || i === n - 1) {
      svg += `<text x="${x(i).toFixed(1)}" y="${H - 10}" fill="${pal.ink}" font-size="10" text-anchor="middle">${esc(short(l, 10))}</text>`;
    }
  });
  svg += '</svg>';
  const box = el('div', {}, el('h3', {}, title), el('div', { html: svg }));
  box.appendChild(el('div', { class: 'legend' },
    el('span', { html: `<i style="background:${bar}"></i>значение по группе (левая ось)` }),
    el('span', { html: `<i style="background:${amber}"></i>накоплено, % (правая ось, пунктир — 80%)` })));
  return box;
}

function heatTable(rowField, rows, cols, matrix) {
  const base = UI.rgb(UI.chart().colors[0]);
  const vals = matrix.flat().filter((v) => v !== null && v !== undefined);
  const lo = vals.length ? Math.min(...vals) : 0;
  const hi = vals.length ? Math.max(...vals) : 1;
  const span = hi - lo || 1;
  const table = el('table', { class: 'heat' });
  table.appendChild(el('thead', {}, el('tr', {},
    el('th', {}, rowField), asList(cols).map((c) => el('th', {}, short(String(c ?? '—'), 16))))));
  const body = el('tbody');
  rows.forEach((r, i) => {
    const tr = el('tr', {}, el('td', { title: String(r) }, short(r, 30) || '(пусто)'));
    asList(cols).forEach((c, j) => {
      const v = (matrix[i] || [])[j];
      let style = '', cls = 'heat-cell';
      if (v === null || v === undefined) {
        cls += ' empty-cell';
      } else {
        const t = (v - lo) / span;
        style = `background:rgba(${base},${(0.08 + t * 0.55).toFixed(2)})`;
      }
      tr.appendChild(el('td', { class: cls, style, title: v === null || v === undefined ? '' : String(v) },
        v === null || v === undefined ? '—' : fmtNum(v, Number.isInteger(v) ? 0 : 2)));
    });
    body.appendChild(tr);
  });
  table.appendChild(body);
  return el('div', { class: 'table-wrap' }, table);
}

function zStrip(items, threshold) {
  const pal = UI.chart();
  if (!asList(items).length) return el('div', { class: 'empty tiny' }, 'нет данных');
  const W = 640, H = 100, P = { l: 24, r: 24, t: 16, b: 10 };
  const zs = items.map((it) => (it.direction === 'выше' ? it.z : -it.z));
  const maxAbs = Math.max(...zs.map(Math.abs), (threshold || 1) * 1.15);
  const x = (z) => P.l + ((z + maxAbs) / (2 * maxAbs)) * (W - P.l - P.r);
  const midY = (H - P.t + P.b) / 2 + 6;
  const hi = pal.colors[3], lo = pal.colors[0], amber = pal.colors[2];
  let svg = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="Выбросы">`;
  svg += `<line x1="${x(0).toFixed(1)}" x2="${x(0).toFixed(1)}" y1="${P.t}" y2="${H - P.b}" stroke="${pal.grid}"/>`;
  [threshold, -threshold].forEach((t) => {
    svg += `<line x1="${x(t).toFixed(1)}" x2="${x(t).toFixed(1)}" y1="${P.t}" y2="${H - P.b}" stroke="${amber}" stroke-width="1" stroke-dasharray="4 3"/>`;
  });
  items.forEach((it, i) => {
    const z = it.direction === 'выше' ? it.z : -it.z;
    const jitter = ((i % 7) - 3) * 7;
    const color = it.direction === 'выше' ? hi : lo;
    svg += `<circle cx="${x(z).toFixed(1)}" cy="${(midY + jitter).toFixed(1)}" r="3.6" fill="${color}" fill-opacity="0.78">`
      + `<title>${esc(fmtNum(it.value, 2))} (z=${it.z}${it.group ? ', ' + esc(String(it.group)) : ''})</title></circle>`;
  });
  svg += `<text x="${P.l}" y="${H - 2}" fill="${pal.ink}" font-size="10">ниже медианы</text>`;
  svg += `<text x="${W - P.r}" y="${H - 2}" fill="${pal.ink}" font-size="10" text-anchor="end">выше медианы</text>`;
  svg += '</svg>';
  return el('div', { class: 'zstrip-wrap' }, el('div', { html: svg }),
    el('div', { class: 'zstrip-legend' },
      el('span', { html: `<i style="background:${hi}"></i>выше медианы` }),
      el('span', { html: `<i style="background:${lo}"></i>ниже медианы` }),
      el('span', {}, `пунктир — порог z=${threshold}`)));
}

function scatterChart(title, points, xLabel, yLabel, line) {
  const pal = UI.chart();
  const W = 540, H = 300, P = { l: 62, r: 14, t: 12, b: 38 };
  if (!asList(points).length) return el('div', { class: 'empty tiny' }, 'нет данных');
  const xs = points.map((p) => p.x), ys = points.map((p) => p.y);
  let x0 = Math.min(...xs), x1 = Math.max(...xs);
  let y0 = Math.min(...ys), y1 = Math.max(...ys);
  if (x0 === x1) { x0 -= 1; x1 += 1; }
  if (y0 === y1) { y0 -= 1; y1 += 1; }
  const X = (v) => P.l + ((v - x0) / (x1 - x0)) * (W - P.l - P.r);
  const Y = (v) => H - P.b - ((v - y0) / (y1 - y0)) * (H - P.t - P.b);
  const dot = pal.colors[0], amber = pal.colors[2];
  let svg = `<svg class="chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(title)}">`;
  for (let i = 0; i <= 4; i++) {
    const v = y0 + ((y1 - y0) * i) / 4, yy = Y(v);
    svg += `<line x1="${P.l}" x2="${W - P.r}" y1="${yy}" y2="${yy}" stroke="${pal.grid}"/>`;
    svg += `<text x="${P.l - 6}" y="${yy + 4}" fill="${pal.ink}" font-size="10" text-anchor="end">${fmtNum(v)}</text>`;
  }
  for (let i = 0; i <= 4; i++) {
    const v = x0 + ((x1 - x0) * i) / 4;
    svg += `<text x="${X(v)}" y="${H - 20}" fill="${pal.ink}" font-size="10" text-anchor="middle">${fmtNum(v)}</text>`;
  }
  points.forEach((p) => {
    svg += `<circle cx="${X(p.x)}" cy="${Y(p.y)}" r="2.6" fill="${dot}" fill-opacity="0.45"/>`;
  });
  if (line && line.slope !== null && line.slope !== undefined) {
    const ya = line.slope * x0 + line.intercept, yb = line.slope * x1 + line.intercept;
    svg += `<line x1="${X(x0)}" y1="${Y(Math.max(y0, Math.min(y1, ya)))}" x2="${X(x1)}" y2="${Y(Math.max(y0, Math.min(y1, yb)))}" stroke="${amber}" stroke-width="2" stroke-dasharray="6 4"/>`;
  }
  svg += `<text x="${(W) / 2}" y="${H - 5}" fill="${pal.ink}" font-size="11" text-anchor="middle">${esc(xLabel)}</text>`;
  svg += `<text x="12" y="${H / 2}" fill="${pal.ink}" font-size="11" text-anchor="middle" transform="rotate(-90 12 ${H / 2})">${esc(yLabel)}</text>`;
  svg += '</svg>';
  return el('div', {}, el('h3', {}, title), el('div', { html: svg }));
}

/* ─── таблица ──────────────────────────────────────────────────────────────
   opts: {max, onClick, onSort, sort, desc, labels: {col: 'подпись'},
          classes: {col: 'имя-класса'}}
   При onSort заголовки становятся настоящими кнопками с aria-sort. */
function renderTable(columns, rows, opts = {}) {
  const cols = asList(columns);
  const table = el('table');
  const labels = opts.labels || {};
  const head = el('tr');
  cols.forEach((c) => {
    const th = el('th');
    if (opts.sort === c) th.setAttribute('aria-sort', opts.desc ? 'descending' : 'ascending');
    if (opts.onSort) {
      th.appendChild(el('button', {
        type: 'button', class: 'th-sort', title: `Сортировать по «${labels[c] || c}»`,
        onclick: () => opts.onSort(c),
      }, labels[c] || c, el('span', { class: 'sort' + (opts.sort === c ? ' on' : ' idle'),
        'aria-hidden': 'true' }, opts.sort === c ? (opts.desc ? '▼' : '▲') : '↕')));
    } else {
      th.textContent = labels[c] || c;
    }
    head.appendChild(th);
  });
  table.appendChild(el('thead', {}, head));
  const body = el('tbody');
  asList(rows).forEach((row) => {
    const tr = el('tr', { class: row._cls || '' });
    cols.forEach((c) => {
      const v = row[c];
      const isNum = typeof v === 'number';
      const cls = [isNum ? 'num' : '', (opts.classes || {})[c] || ''].filter(Boolean).join(' ');
      tr.appendChild(el('td', { class: cls, title: String(v ?? '') },
        isNum ? fmtNum(v, Number.isInteger(v) ? 0 : 2) : short(v, opts.max || 90)));
    });
    if (opts.onClick) { tr.classList.add('clickable'); tr.addEventListener('click', () => opts.onClick(row)); }
    body.appendChild(tr);
  });
  table.appendChild(body);
  if (!asList(rows).length) {
    return el('div', { class: 'table-wrap' }, table,
      el('div', { class: 'tiny muted', style: 'padding:10px 12px' }, 'Нет строк по текущему условию.'));
  }
  return el('div', { class: 'table-wrap' }, table);
}

/* Прогресс-полоса (скан сайта, загрузка CSV). */
function progressBar(id, label) {
  return el('div', { class: 'progress', id, hidden: '', role: 'status', 'aria-live': 'polite' },
    el('div', { class: 'progress-track' }, el('div', { class: 'progress-bar', id: id + 'Bar' })),
    el('div', { class: 'progress-text', id: id + 'Text' }, label || ''));
}
