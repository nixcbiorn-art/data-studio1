/* RedCat Studio — UI-ядро (ui.js).
   Хелперы, честная api-обёртка (статус HTTP, таймаут через AbortController,
   внятная ошибка, повтор), тосты, диалоги вместо prompt()/confirm(),
   скелетоны, пустые состояния, inline-ошибки экранов, темы (тёмная/светлая),
   палитра графиков из CSS-переменных, единая кнопка «Обновить».

   Загружается ПЕРВЫМ: app.js и wizard.js пользуются этими глобальными
   именами ($, el, esc, fmtNum, short, api, UI). Классические <script>
   делят одну глобальную lexical-область, поэтому объявления здесь видны
   в следующих файлах и не должны быть там повторены. */

const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') node.className = v;
    else if (k === 'html') node.innerHTML = v;
    else if (k.startsWith('on') && typeof v === 'function') node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.appendChild(typeof c === 'object' ? c : document.createTextNode(String(c)));
  }
  return node;
}

const NUM = new Intl.NumberFormat('ru-RU');
const fmtNum = (v, digits = 0) => (v === null || v === undefined || v === '' || isNaN(v))
  ? '—' : new Intl.NumberFormat('ru-RU', { maximumFractionDigits: digits }).format(v);
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const short = (v, n = 90) => {
  const s = v === null || v === undefined ? '' : String(v);
  return s.length > n ? s.slice(0, n) + '…' : s;
};
const fmtTime = (s) => String(s || '').replace('T', ' ');
/* undefined-safe: бэкенд может не отдать поле — не роняем экран */
const asList = (v) => (Array.isArray(v) ? v : (v === null || v === undefined ? [] : [v]));
const asObj = (v) => (v && typeof v === 'object' && !Array.isArray(v) ? v : {});

/* ─────────────────────────────── api ─────────────────────────────────────── */

class ApiError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.payload = payload;
  }
}

function serverErrorText(status, payload, rawText) {
  const p = payload || {};
  const fromObj = p.error || p.message
    || (Array.isArray(p.errors) ? p.errors.filter(Boolean).join('; ') : '');
  if (fromObj) return `${fromObj}${status ? ` (HTTP ${status})` : ''}`;
  const text = String(rawText || '').replace(/\s+/g, ' ').trim();
  if (text) return `HTTP ${status}${text ? ': ' + short(text, 180) : ''}`;
  return `HTTP ${status}`;
}

async function request(route, opts = {}) {
  const method = (opts.method || 'GET').toUpperCase();
  let url = '/api/' + route;
  if (method === 'GET' && opts.params) {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(opts.params)) {
      if (v === undefined || v === null || v === '') continue;
      qs.append(k, typeof v === 'object' ? JSON.stringify(v) : String(v));
    }
    const s = qs.toString();
    if (s) url += '?' + s;
  }
  const timeout = opts.timeout === 0 ? 0 : (opts.timeout || 25000);
  const ctrl = new AbortController();
  let timedOut = false;
  const timer = timeout
    ? setTimeout(() => { timedOut = true; ctrl.abort(); }, timeout) : null;
  if (opts.signal) {
    if (opts.signal.aborted) ctrl.abort();
    else opts.signal.addEventListener('abort', () => ctrl.abort());
  }
  let resp;
  try {
    resp = await fetch(url, {
      method,
      headers: method === 'POST' ? { 'Content-Type': 'application/json' } : undefined,
      body: method === 'POST' ? JSON.stringify(opts.body ?? {}) : undefined,
      signal: ctrl.signal,
      credentials: 'same-origin',
    });
  } catch (e) {
    if (timedOut) {
      throw new ApiError(`Не дождались ответа за ${Math.round(timeout / 1000)} с — `
        + 'запрос можно повторить', 0);
    }
    if (opts.signal && opts.signal.aborted) throw new ApiError('Запрос отменён', 0);
    throw new ApiError('Сервер не отвечает. Приложение запущено? Повторите попытку.', 0);
  } finally {
    if (timer) clearTimeout(timer);
  }
  const raw = await resp.text();
  let payload = null;
  if (raw) { try { payload = JSON.parse(raw); } catch (e) { payload = null; } }
  if (!resp.ok) throw new ApiError(serverErrorText(resp.status, payload, raw), resp.status, payload);
  if (payload === null) {
    if (raw) throw new ApiError(`Сервер вернул не JSON (HTTP ${resp.status}): `
      + short(String(raw).replace(/\s+/g, ' ').trim(), 180), resp.status);
    payload = {};
  }
  /* soft: маршрут осознанно отвечает {ok:false, error:...} — решение о показе
     принимает вызывающий код (probe, scan_site, run_start, source_save). */
  if (!opts.soft && payload.error) {
    throw new ApiError(String(payload.error), resp.status, payload);
  }
  return payload;
}

const api = {
  get: (route, params = {}, opts = {}) => request(route, { ...opts, method: 'GET', params }),
  post: (route, body = {}, opts = {}) => request(route, { ...opts, method: 'POST', body }),
  softGet: (route, params = {}, opts = {}) => request(route, { ...opts, method: 'GET', params, soft: true }),
  softPost: (route, body = {}, opts = {}) => request(route, { ...opts, method: 'POST', body, soft: true }),
  /* ссылка для window.location (выгрузки) */
  link: (route, params = {}) => {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v === undefined || v === null || v === '') continue;
      qs.append(k, typeof v === 'object' ? JSON.stringify(v) : String(v));
    }
    return `/api/${route}?${qs}`;
  },
};

/* ─────────────────────────────── тост ────────────────────────────────────── */

function toast(msg, isError = false, ms = 0) {
  const t = $('toast');
  if (!t) return;
  t.textContent = msg;
  t.className = 'show' + (isError ? ' err' : '');
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => { t.className = ''; }, ms || (isError ? 6000 : 2600));
}

/* ──────────────────────── темы (тёмная / светлая) ───────────────────────── */

const THEME_KEY = '***';

const UI = {
  _themeSubs: [],
  _palette: null,

  themePref() {
    try { return localStorage.getItem(THEME_KEY) || 'auto'; } catch (e) { return 'auto'; }
  },
  themeResolved(pref) {
    const p = pref || UI.themePref();
    if (p === 'light' || p === 'dark') return p;
    return (window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches)
      ? 'light' : 'dark';
  },
  applyTheme() {
    const pref = UI.themePref();
    const resolved = UI.themeResolved(pref);
    document.documentElement.setAttribute('data-theme', resolved);
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', resolved === 'light' ? '#f6f7f9' : '#0a0d13');
    UI._palette = null;
    document.querySelectorAll('[data-theme-toggle]').forEach((b) => {
      b.setAttribute('aria-pressed', resolved === 'light' ? 'true' : 'false');
      b.textContent = resolved === 'light' ? '☀️ Светлая тема' : '🌙 Тёмная тема';
      b.title = 'Тема: авто по системе, если не выбрано явно';
    });
    UI._themeSubs.forEach((f) => { try { f(resolved, pref); } catch (e) { /* не роняем */ } });
  },
  setTheme(pref) {
    try { localStorage.setItem(THEME_KEY, pref); } catch (e) { /* private mode */ }
    UI.applyTheme();
  },
  /* auto → тёмная → светлая → auto */
  cycleTheme() {
    const order = ['auto', 'dark', 'light'];
    const next = order[(order.indexOf(UI.themePref()) + 1) % order.length];
    UI.setTheme(next);
    toast(next === 'auto' ? 'Тема: как в системе'
      : (next === 'light' ? 'Тема: светлая' : 'Тема: тёмная'));
  },
  onTheme(fn) { UI._themeSubs.push(fn); },

  /* ── палитра графиков: единственные цвета, читаются из :root ───────────── */
  chart() {
    if (!UI._palette) {
      const cs = getComputedStyle(document.documentElement);
      const gv = (name, fb) => (cs.getPropertyValue(name) || '').trim() || fb;
      UI._palette = {
        colors: [
          gv('--chart-1', '#5b9dff'), gv('--chart-2', '#3ecf8e'),
          gv('--chart-3', '#f0b429'), gv('--chart-4', '#ff5f6d'),
          gv('--chart-5', '#b98cff'),
        ],
        grid: gv('--chart-grid', '#2c384e'),
        ink: gv('--chart-ink', '#8fa0ba'),
        accent: gv('--accent', '#ff7a45'),
      };
    }
    return UI._palette;
  },
  color(i) { return UI.chart().colors[(i % UI.chart().colors.length + 5) % 5]; },
  /* hex → "r,g,b" для rgba() */
  rgb(hex) {
    const h = String(hex || '').replace('#', '');
    const full = h.length === 3 ? h.split('').map((c) => c + c).join('') : h;
    const n = parseInt(full.slice(0, 6), 16);
    if (isNaN(n)) return '120,140,170';
    return `${(n >> 16) & 255},${(n >> 8) & 255},${n & 255}`;
  },

  /* ── скелетоны вместо «считаю…» ─────────────────────────────────────── */
  skeleton(kind = 'rows', n = 4) {
    const box = el('div', { class: 'skeleton-box', 'aria-busy': 'true', role: 'status' });
    box.appendChild(el('span', { class: 'sr-only' }, 'Загружаю…'));
    if (kind === 'kpi') {
      for (let i = 0; i < n; i++) box.appendChild(el('div', { class: 'skeleton sk-kpi' }));
    } else if (kind === 'table') {
      box.appendChild(el('div', { class: 'skeleton sk-head' }));
      for (let i = 0; i < n; i++) box.appendChild(el('div', { class: 'skeleton sk-row' }));
    } else if (kind === 'chart') {
      box.appendChild(el('div', { class: 'skeleton sk-chart' }));
    } else {
      for (let i = 0; i < n; i++) box.appendChild(el('div', { class: 'skeleton sk-line' }));
    }
    return box;
  },

  /* ── единое пустое состояние ────────────────────────────────────────── */
  empty({ icon = '🗂️', title = '', text = '', actionLabel = '', onAction = null, hint = '' } = {}) {
    const box = el('div', { class: 'empty' });
    box.appendChild(el('span', { class: 'big', 'aria-hidden': 'true' }, icon));
    if (title) box.appendChild(el('div', { class: 'empty-title' }, title));
    if (text) box.appendChild(el('div', { class: 'empty-text' }, text));
    if (hint) box.appendChild(el('div', { class: 'tiny muted', style: 'margin-top:6px' }, hint));
    if (actionLabel && onAction) {
      box.appendChild(el('button', {
        class: 'sm', type: 'button', style: 'margin-top:12px',
        onclick: () => onAction(),
      }, actionLabel));
    }
    return box;
  },

  /* ── единый inline-блок ошибки + повтор ─────────────────────────────── */
  errorBox(err, retry, title = 'Не получилось загрузить') {
    const box = el('div', { class: 'err-box', role: 'alert' });
    box.appendChild(el('div', { class: 'err-title' }, '⚠ ' + title));
    box.appendChild(el('div', { class: 'err-text' }, String((err && err.message) || err || 'неизвестная ошибка')));
    if (err && err.status) box.appendChild(el('div', { class: 'tiny muted' }, `Код ответа: ${err.status}`));
    if (retry) {
      box.appendChild(el('div', { class: 'row tight', style: 'margin-top:10px' },
        el('button', { class: 'sm', type: 'button', onclick: () => retry() },
          el('span', { class: 'rf-ic', 'aria-hidden': 'true' }, '↻'), ' Повторить')));
    }
    return box;
  },

  /* ── погрузчик экрана: скелетон → результат или inline-ошибка ──────────
     loader возвращает Node | Node[] | null. null = ничего не менять. */
  async load(container, loader, opts = {}) {
    if (!container) return null;
    container.replaceChildren(UI.skeleton(opts.kind || 'rows', opts.rows || 4));
    try {
      const res = await loader();
      if (res === null || res === undefined) return null;
      if (Array.isArray(res)) container.replaceChildren(...res.filter(Boolean));
      else container.replaceChildren(res);
      return res;
    } catch (e) {
      container.replaceChildren(UI.errorBox(e, opts.retry === false ? null
        : () => UI.load(container, loader, opts)));
      return null;
    }
  },

  /* ── кнопка в состоянии «занято» ──────────────────────────────────────── */
  async busy(btn, fn) {
    if (!btn) return fn && fn();
    const prev = btn.getAttribute('aria-disabled');
    btn.classList.add('is-busy');
    btn.setAttribute('aria-busy', 'true');
    btn.disabled = true;
    try {
      return await fn();
    } catch (e) {
      toast(String((e && e.message) || e), true);
      return null;
    } finally {
      btn.classList.remove('is-busy');
      btn.removeAttribute('aria-busy');
      btn.disabled = false;
      if (prev) btn.setAttribute('aria-disabled', prev);
    }
  },

  /* ── диалог: модальное окно с aria-modal, фокус-трапом и Esc ─────────── */
  dialog({ title = '', body = null, fields = null, confirmLabel = 'ОК',
            cancelLabel = 'Отмена', danger = false, wide = false } = {}) {
    return new Promise((resolve) => {
      const prevFocus = document.activeElement;
      const backdrop = el('div', { class: 'modal-backdrop' });
      const tid = 'mdTitle' + Math.random().toString(36).slice(2, 7);
      const form = el('form', { class: 'modal' + (wide ? ' wide' : '') + (danger ? ' danger' : ''),
        role: 'dialog', 'aria-modal': 'true', 'aria-labelledby': tid });
      const inputs = [];
      form.appendChild(el('h2', { class: 'modal-title', id: tid }, title));

      const bodyNode = el('div', { class: 'modal-body' });
      if (body instanceof Node) bodyNode.appendChild(body);
      else if (body) bodyNode.appendChild(el('div', {}, String(body)));
      if (fields && fields.length) {
        fields.forEach((f, i) => {
          const inp = el('input', {
            type: f.type === 'password' ? 'password' : 'text',
            value: f.value ?? '', placeholder: f.placeholder || '',
            autocomplete: 'off', spellcheck: 'false',
          });
          inputs.push({ node: inp, key: f.key || ('f' + i) });
          bodyNode.appendChild(el('label', { class: 'field', style: 'margin-top:8px' },
            f.label || '', inp));
        });
      }
      form.appendChild(bodyNode);
      form.appendChild(el('div', { class: 'modal-foot' },
        el('button', { class: 'sm', type: 'button', 'data-md-cancel': '1' }, cancelLabel),
        el('button', { class: 'primary sm', type: 'submit' }, confirmLabel)));

      const close = (value) => {
        document.removeEventListener('keydown', onKey, true);
        backdrop.remove();
        if (prevFocus && prevFocus.focus) { try { prevFocus.focus(); } catch (e) { /* nothing */ } }
        resolve(value);
      };
      const onKey = (e) => {
        if (e.key === 'Escape') { e.preventDefault(); close(null); return; }
        if (e.key !== 'Tab') return;
        const f = [...form.querySelectorAll(
          'button, input, textarea, select, a[href]')].filter((x) => !x.disabled);
        if (!f.length) return;
        const first = f[0], last = f[f.length - 1];
        if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
      };

      form.addEventListener('submit', (e) => {
        e.preventDefault();
        if (!inputs.length) { close(true); return; }
        const out = {};
        inputs.forEach((x) => { out[x.key] = x.node.value; });
        close(out);
      });
      form.addEventListener('click', (e) => {
        if (e.target.closest('[data-md-cancel]')) close(null);
      });
      backdrop.addEventListener('mousedown', (e) => { if (e.target === backdrop) close(null); });

      backdrop.appendChild(form);
      document.body.appendChild(backdrop);
      document.addEventListener('keydown', onKey, true);
      const target = inputs.length ? inputs[0].node
        : form.querySelector('[data-md-cancel]') || form.querySelector('button');
      if (target) target.focus();
    });
  },

  confirm(text, { title = 'Подтвердите действие', confirmLabel = 'Да',
                    cancelLabel = 'Отмена', danger = false } = {}) {
    return UI.dialog({ title, body: text, confirmLabel, cancelLabel, danger })
      .then((r) => r === true);
  },

  prompt(label, value = '', { title = '', confirmLabel = 'Сохранить' } = {}) {
    return UI.dialog({
      title: title || label, confirmLabel,
      fields: [{ key: 'v', label, value }],
    }).then((r) => (r ? r.v : null));
  },
};

/* Единая кнопка «Обновить» — обработчик один, цели берутся из карты App.refreshTargets. */
document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-refresh]');
  if (!btn) return;
  const targets = (window.App && App.refreshTargets) || {};
  const fn = targets[btn.dataset.refresh];
  if (!fn) { toast('Для этого экрана обновление пока не настроено', true); return; }
  UI.busy(btn, async () => { await fn(); });
});

/* Theme switch (кнопки с data-theme-toggle в шапке и в подвале навигации). */
document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-theme-toggle]');
  if (btn) UI.cycleTheme();
});

window.UI = UI;
window.ApiError = ApiError;
window.api = api;
window.toast = toast;
