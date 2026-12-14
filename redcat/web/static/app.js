/* RedCat Studio — приложение (app.js).
   Хелперы, api, диалоги, скелетоны и темы — в ui.js; графики и таблицы —
   в charts.js; мастер источника — в wizard.js. Здесь — состояние экранов,
   хеш-роутинг и работа с API.

   Про безопасность трафика: в чужие API приложение ходит только GET
   (это делает сервер, наружу PUT/POST/PATCH/DELETE блокируются guard-ом).
   Правки, запуски, сохранение источников — POST на локальный сервер
   (127.0.0.1): они пишут только в вашу копию данных на вашем диске. */

/* ─────────────────────────── роутинг по хешу ────────────────────────────── */

const VIEWS = ['overview', 'data', 'search', 'sql', 'analytics', 'quality',
  'completeness', 'checks', 'changes', 'edits', 'sources', 'wizard', 'scan',
  'sources-scan', 'collect', 'external', 'map', 'plan', 'mail', 'settings',
  'apilog', 'tools'];

const VIEW_TITLES = {
  overview: 'Обзор', data: 'Данные', search: 'Поиск', sql: 'SQL-консоль',
  analytics: 'Графики и аналитика', quality: 'Качество данных',
  completeness: 'Заполненность', checks: 'Сквозные проверки',
  changes: 'Сравнение запусков', edits: 'Мои правки',
  sources: 'Источники', wizard: 'Мастер источника', scan: 'Сканер сайтов',
  'sources-scan': 'Сканер источников',
  collect: 'Сбор', external: 'Внешние данные', map: 'Карта объектов',
  plan: 'План задач', mail: 'Почта', settings: 'Настройки',
  apilog: 'Журнал API', tools: 'Инструменты',
};

/* группа раздела — для «хлебных крошек» в шапке */
const VIEW_GROUPS = {
  overview: 'Данные', data: 'Данные', changes: 'Данные', search: 'Данные', sql: 'Данные',
  sources: 'Источники', wizard: 'Источники', scan: 'Источники', collect: 'Источники',
  'sources-scan': 'Источники',
  external: 'Источники',
  analytics: 'Анализ', map: 'Анализ',
  quality: 'Качество', completeness: 'Качество', checks: 'Качество', edits: 'Качество',
  plan: 'План и почта', mail: 'План и почта',
  settings: 'Служебное', tools: 'Служебное', apilog: 'Служебное',
};

/* старые адреса и вкладки → новые маршруты, чтобы закладки не умерли */
const VIEW_ALIASES = {
  table: 'data', runs: 'collect', api: 'apilog', charts: 'analytics',
  compare: 'changes', newsource: 'wizard', scraper: 'scan',
};

const Router = {
  applied: null,

  href(view, ...args) {
    const parts = [view].concat(args.filter((a) => a !== undefined && a !== null && a !== ''))
      .map((a) => encodeURIComponent(String(a)));
    return '#/' + parts.join('/');
  },

  parse() {
    const raw = (location.hash || '').replace(/^#\/?/, '');
    if (!raw) return { view: 'overview', parts: [] };
    const segs = raw.split('/').map((s) => {
      try { return decodeURIComponent(s); } catch (e) { return s; }
    });
    let view = segs.shift() || 'overview';
    if (VIEW_ALIASES[view]) { segs.unshift(view); view = VIEW_ALIASES[view]; }
    /* исторические адреса мастера внутри раздела источников */
    if (view === 'sources' && ['wizard', 'new'].includes(segs[0])) {
      return { view: 'wizard', parts: [] };
    }
    if (view === 'sources' && segs[0] === 'edit') {
      return { view: 'wizard', parts: ['edit', segs[1] || ''] };
    }
    if (!VIEWS.includes(view)) return { view: 'overview', parts: [] };
    return { view, parts: segs };
  },

  /* push=true — новая запись в истории (кнопка «Назад» работает);
     push=false — заменяем URL без шума в истории (выбор таблицы, вкладки). */
  set(view, ...args) {
    const push = (typeof args[args.length - 1] === 'boolean') ? args.pop() : false;
    const h = Router.href(view, ...args);
    if (location.hash === h) { Router.applied = h; return; }
    if (push) location.hash = h;
    else { history.replaceState(null, '', h); Router.applied = h; }
  },

  go(view, ...args) {
    const h = Router.href(view, ...args);
    if (location.hash === h) { Router.applied = null; Router.apply(); return; }
    location.hash = h;   // вызовет hashchange → apply()
  },

  apply() {
    const raw = location.hash || '';
    if (raw === Router.applied) return;
    Router.applied = raw;
    const { view, parts } = Router.parse();
    App.show(view, parts);
  },

  /* глобальная кнопка «Обновить»: перезагрузить текущий раздел,
     даже если URL не менялся */
  reload() {
    const { view, parts } = Router.parse();
    return App.show(view, parts);
  },
};

/* ───────────────────────────── приложение ────────────────────────────────── */

const App = {
  meta: null,
  table: null,
  columns: [],
  idField: 'id',
  nameField: 'id',
  visible: null,
  filters: [],
  sort: null,
  desc: false,
  page: 1,
  pageSize: 100,
  lastResult: null,
  anTab: 'pivot',
  anColumns: [],
  changes: null,
  runTimer: null,
  runSince: 0,
  extTable: null,
  extColumns: [],
  crossCheck: null,
  csvUpload: { file: null },
  _drawerPrev: null,
  stream: { es: null, connected: false, lastId: 0, tries: 0 },

  async init() {
    UI.applyTheme();
    UI.onTheme((resolved) => {
      App.renderThemeState();
      App.frameTheme(resolved);
    });

    document.querySelectorAll('#nav a[data-view]').forEach((a) => {
      a.addEventListener('click', () => {
        Router.applied = null;
        document.body.classList.remove('nav-open');
        $('navToggle')?.setAttribute('aria-expanded', 'false');
      });
    });
    window.addEventListener('hashchange', () => Router.apply());

    const navToggle = $('navToggle');
    if (navToggle) {
      navToggle.addEventListener('click', () => {
        const open = document.body.classList.toggle('nav-open');
        navToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
      });
    }
    const scrim = $('navScrim');
    if (scrim) scrim.addEventListener('click', () => {
      document.body.classList.remove('nav-open');
      navToggle?.setAttribute('aria-expanded', 'false');
    });

    document.querySelectorAll('#themeButtons [data-theme-pref]').forEach((b) => {
      b.addEventListener('click', () => {
        UI.setTheme(b.dataset.themePref);
        App.renderThemeState();
        toast('Тема сохранена в этом браузере');
      });
    });

    $('sqlInput').addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) App.runSql();
    });
    document.querySelectorAll('#anTabs button').forEach((b) =>
      b.addEventListener('click', () => {
        document.querySelectorAll('#anTabs button').forEach((x) => x.classList.remove('active'));
        b.classList.add('active');
        App.anTab = b.dataset.an;
        Router.set('analytics', App.anTab);
        App.renderAnPanel();
      }));

    document.querySelectorAll('#mailTabs button[data-frame]').forEach((b) =>
      b.addEventListener('click', () => App.openMail(b.dataset.frame)));

    $('drawer').addEventListener('keydown', (e) => App.trapDrawer(e));
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') App.closeDrawer(); });

    await App.loadMeta();
    App.connectStream();
    Router.applied = null;
    Router.apply();
  },

  async show(view, parts = []) {
    if (!VIEWS.includes(view)) view = 'overview';
    App.current = view;
    document.querySelectorAll('.view').forEach((v) =>
      v.classList.toggle('active', v.id === 'view-' + view));
    document.querySelectorAll('#nav a[data-view]').forEach((a) => {
      const on = a.dataset.view === view;
      a.classList.toggle('active', on);
      if (on) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current');
    });
    const title = VIEW_TITLES[view] || 'RedCat Studio';
    document.title = title + ' · RedCat Studio';
    App.renderCrumbs(view, title);
    const main = document.querySelector('main');
    if (main) main.scrollTop = 0;

    const loaders = {
      overview: () => App.loadOverview(),
      data: () => App.openData(parts[0]),
      search: () => App.openSearch(parts[0]),
      sql: () => App.initSql(),
      analytics: () => App.openAnalytics(parts[0]),
      quality: () => App.openQuality(parts[0]),
      completeness: () => App.openCompleteness(parts[0]),
      checks: () => App.loadChecks(),
      changes: () => App.loadChanges(),
      edits: () => App.loadEdits(),
      sources: () => App.openSources(parts),
      wizard: () => App.openWizard(parts),
      scan: () => Scan.route(parts),
      'sources-scan': () => SourceScan.route(parts),
      collect: () => App.openCollect(),
      external: () => App.openExternal(parts[0]),
      map: () => App.openMap(),
      plan: () => App.openPlan(),
      mail: () => App.openMail(parts[0]),
      settings: () => App.openSettings(),
      apilog: () => App.loadApiLog(),
      tools: () => App.loadTools(),
    };
    try { await (loaders[view] || (() => null))(); }
    catch (e) { toast(String((e && e.message) || e), true); }
  },

  /* «Источники · Мастер источника» в шапке: видно, где ты, одним взглядом */
  renderCrumbs(view, title) {
    const box = $('crumbs');
    if (!box) return;
    const group = VIEW_GROUPS[view] || 'RedCat Studio';
    box.replaceChildren(
      el('span', { class: 'sep' }, group),
      el('span', { class: 'sep', 'aria-hidden': 'true' }, '/'),
      el('b', {}, title));
  },

  firstTable() {
    const t = (App.meta?.tables || []).filter((x) => x.name !== 'comparison_vs_previous');
    return (t[0] || App.meta?.tables?.[0] || {}).name;
  },

  /* ── мета ─────────────────────────────────────────────────────────────── */
  async loadMeta() {
    try {
      App.meta = await api.get('meta', {}, { timeout: 60000 });
    } catch (e) {
      App.meta = null;
      throw e;
    }
    const m = App.meta;
    const total = Object.values(asObj(m.edit_counts)).reduce((a, b) => a + b, 0);
    $('badgeEdits').textContent = total || '';
    $('guardStats').textContent = m.guard
      ? `наружу разрешено: ${asList(m.guard.allowed).join(', ')} · заблокировано попыток: ${m.guard.blocked}`
      : '';

    const fill = (sel, extra, exclude = []) => {
      const node = $(sel);
      if (!node) return;
      const keep = node.value;
      node.innerHTML = '';
      if (extra) node.appendChild(el('option', { value: '' }, extra));
      (m.tables || [])
        .filter((t) => !exclude.includes(t.name))
        .forEach((t) => node.appendChild(
          el('option', { value: t.name },
            `${t.title || t.name} (${NUM.format(t.rows)})${t.external ? ' · внешний' : ''}`)));
      if (keep && !exclude.includes(keep)) node.value = keep;
    };
    fill('dataTable'); fill('anTable'); fill('qTable');
    fill('cTable', null, ['comparison_vs_previous']);

    const ss = $('searchSource');
    ss.innerHTML = '<option value="">везде</option>';
    (m.tables || []).forEach((t) =>
      ss.appendChild(el('option', { value: t.name }, (t.title || t.name) + (t.external ? ' · внешний' : ''))));

    const ro = $('runOnly');
    ro.innerHTML = '';
    (m.sources || []).forEach((s) => ro.appendChild(
      el('option', { value: s.key },
        `${s.title || s.key}${s.split ? ' · по группам' : ''}${s.browser ? ' · браузер' : ''}${s.external ? ' · внешний' : ''}`)));
    if (!(m.sources || []).length) {
      // пустой список — это либо «источников нет», либо «каталог не
      // разобран»; второе пользователь обязан видеть прямо в селекте
      ro.appendChild(el('option', { value: '', disabled: true },
        m.sources_error
          ? 'источники не загрузились: ' + String(m.sources_error).slice(0, 70)
          : 'источников пока нет'));
    }
  },

  /* ── обзор ────────────────────────────────────────────────────────────── */
  async loadOverview() {
    const box = $('view-overview');
    try { await App.loadMeta(); }
    catch (e) {
      box.querySelector('#kpis').replaceChildren(UI.errorBox(e, () => App.loadOverview()));
      return;
    }
    const m = App.meta;
    let runsBroken = m.runs_reason ? String(m.runs_reason) : '';
    $('overviewHint').textContent = m.data_ok
      ? `${(m.tables || []).length} табл. · `
        + (runsBroken
            ? `историю запусков не удалось прочитать (${runsBroken.slice(0, 60)})`
            : `${m.runs} запусков в истории`)
      : 'данные ещё не собраны';

    let runs = [];
    try {
      const rr = await api.get('runs');
      runs = asList(rr.runs);
      if (rr.reason) {
        runsBroken = String(rr.reason);
        $('overviewHint').textContent = `${(m.tables || []).length} табл. · `
          + `историю запусков не удалось прочитать (${runsBroken.slice(0, 60)})`;
      }
    } catch (e) {
      runs = [];
      $('overviewHint').textContent = `${(m.tables || []).length} табл. · `
        + 'историю запусков не удалось получить (запрос не отвечал)';
    }
    const last = runs[runs.length - 1] || {};
    const prev = runs[runs.length - 2] || {};
    const delta = (field) => {
      if (last[field] == null || prev[field] == null || !prev[field]) return null;
      return ((last[field] - prev[field]) / prev[field]) * 100;
    };
    const kpi = (label, value, field, digits = 0) => {
      const d = field ? delta(field) : null;
      return el('div', { class: 'kpi' },
        el('div', { class: 'label' }, label),
        el('div', { class: 'value' }, fmtNum(value, digits)),
        d === null ? el('div', { class: 'delta flat' }, '—')
          : el('div', { class: 'delta ' + (d > 0 ? 'up' : d < 0 ? 'down' : 'flat') },
            `${d > 0 ? '▲' : d < 0 ? '▼' : '='} ${Math.abs(d).toFixed(1)}% к прошлому`));
    };
    const rowsTotal = (m.tables || []).reduce((a, t) => a + (t.rows || 0), 0);
    $('kpis').replaceChildren(
      kpi('Всего записей', rowsTotal),
      kpi('Главный источник', last.apartments_count ?? rowsTotal, 'apartments_count'),
      kpi('Полнота сбора, %', last.coverage_pct, 'coverage_pct', 1),
      kpi('Изменений', last.changes_total, 'changes_total'),
      kpi('Моих правок', (m.studio || {}).edits || 0),
      kpi('Избранное', (m.studio || {}).starred || 0));

    App.renderAttention(runs, last);
    // Полоску здоровья не ждём: она читает четыре базы, и из-за этого
    // KPI не должны становиться в очередь.
    App.loadHealth();

    const charts = $('overviewCharts');
    charts.replaceChildren(UI.skeleton('chart', 2));
    if (runs.length > 1) {
      charts.replaceChildren();
      const labels = runs.map((r) => (r.started_at || '').slice(5, 10));
      const add = (title, fields, names, unit) => {
        const series = fields.map((f, i) => ({ name: names[i], values: runs.map((r) => r[f] ?? null) }))
          .filter((s) => s.values.some((v) => v !== null));
        if (series.length) charts.appendChild(el('div', { class: 'card' }, lineChart(title, labels, series, unit)));
      };
      add('Объём данных', ['apartments_count', 'hc_count'], ['записей', 'ЖК']);
      add('Цены', ['price_avg', 'price_median'], ['средняя', 'медиана'], '₽');
      add('Цена за м²', ['price_per_sqm_avg', 'price_per_sqm_median'], ['средняя', 'медиана'], '₽/м²');
      add('Оборот', ['changes_new', 'changes_gone', 'changes_modified'], ['новые', 'ушли', 'изменены']);
      add('Полнота сбора, %', ['coverage_pct'], ['полнота']);
      add('Длительность, сек', ['duration_sec'], ['секунд']);
    } else {
      charts.replaceChildren(el('div', { class: 'card' }, UI.empty({
        icon: '📈',
        text: 'История появится после второго запуска сбора — тогда будет с чем сравнивать.',
        actionLabel: 'Перейти к запускам',
        onAction: () => Router.go('collect'),
      })));
    }

    $('tableList').replaceChildren(...((m.tables || []).length ? m.tables.map((t) =>
      el('div', { class: 'bar-row' },
        el('div', {}, el('b', {}, t.title || t.name),
          t.external ? el('span', { class: 'pill info', style: 'margin-left:6px' }, 'внешний') : null,
          el('span', { class: 'muted tiny' }, ` · ${t.columns} колонок`)),
        el('div', { class: 'bar-track' }, el('div', {
          class: 'bar-fill',
          style: `width:${Math.max(2, (t.rows / Math.max(...m.tables.map((x) => x.rows || 0), 1)) * 100)}%`,
        })),
        el('div', { class: 'row tight' },
          el('span', { class: 'bar-val' }, NUM.format(t.rows)),
          el('button', {
            class: 'sm', type: 'button',
            onclick: () => Router.go(t.external ? 'external' : 'data', t.name),
          }, 'Открыть'))))
      : [UI.empty({
        icon: '🗂️',
        text: 'Данных пока нет. Запустите сбор или создайте демо-набор: python demo_data.py',
        actionLabel: 'К запускам', onAction: () => Router.go('collect'),
      })]));

    await UI.load($('fileList'), async () => {
      const files = (await api.get('files')).items || [];
      if (!files.length) return UI.empty({ icon: '📄', text: 'Файлов выгрузок пока нет.' });
      return files.slice(0, 14).map((f) => el('div', { class: 'row tight' },
        el('span', { class: 'mono' }, f.name),
        el('span', { class: 'muted' }, `${(f.size / 1024).toFixed(0)} КБ · ${fmtTime(f.modified)}`)));
    }, { kind: 'rows', rows: 3 });
  },

  /* ── что сейчас не читается ─────────────────────────────────────────────
     /api/health уже собирает проблемы в одном месте (журнал сбоев чтения,
     воркер ленты, файлы баз, последний запуск). Полоска показывает их на
     обзоре, потому что молчаливый зелёный индикатор хуже красного текста:
     «всё чисто» без перечня проверок отличается от «мы ничего не
     проверяли» только словами — поэтому слова выводятся всегда. */
  async loadHealth() {
    const box = $('healthStrip');
    if (!box) return;
    const pill = (kind, text) => el('span', { class: `pill ${kind}` }, text);
    const line = (text, cls) => el('div', { class: `tiny ${cls || 'muted'}` }, String(text));
    let h;
    try {
      h = await api.get('health');
    } catch (e) {
      box.replaceChildren(el('div', { class: 'card' },
        pill('crit', 'здоровье студии не проверено'),
        line('ответ /api/health не получен: '
          + String((e && e.message) || e).slice(0, 120))));
      return;
    }
    const problems = asList(h.problems);
    const notes = asList(h.notes);
    const checked = asList(h.checked);
    const kids = [];
    if (problems.length) {
      kids.push(pill('crit', `не читается или упало: ${problems.length}`));
      problems.forEach((p) => kids.push(line('• ' + p, 'health-bad')));
    } else if (checked.length) {
      kids.push(pill('ok', 'читается всё'));
      kids.push(line(`проверено (${checked.length}): ${checked.join(' · ')}`));
    } else {
      kids.push(pill('warn', 'проверок не было'));
      kids.push(line('отчёт пришёл пустым — смотреть нечего не стали'));
    }
    if (notes.length) {
      kids.push(el('div', { class: 'tiny muted', style: 'margin-top:6px' },
        'не сбои, а состояние:'));
      notes.forEach((n) => kids.push(line('— ' + n)));
    }
    const blocked = (h.guard || {}).blocked;
    if (blocked) kids.push(line(`⛔ guard заблокировал записей наружу: ${blocked}`));
    box.replaceChildren(el('div', { class: 'card' }, ...kids));
  },

  /* ссылки на то, что требует внимания */
  renderAttention(runs, last) {
    const box = $('attentionBox');
    if (!box) return;
    box.replaceChildren(UI.skeleton('rows', 2));
    (async () => {
      const items = [];
      let checks = null;
      try { checks = await api.get('crosschecks', {}, { timeout: 60000 }); } catch (e) { checks = null; }
      if (checks && checks.counts) {
        if (checks.counts.critical) items.push(['crit', `${checks.counts.critical} критичных проверок`,
          Router.href('checks'), 'Сквозные проверки']);
        else if (checks.counts.warning) items.push(['warn', `${checks.counts.warning} замечаний в проверках`,
          Router.href('checks'), 'Сквозные проверки']);
      }
      const bad = runs.filter((r) => r.exit_code).slice(-1)[0];
      if (bad) items.push(['crit', `Последний сбор завершился с кодом ${bad.exit_code} (${fmtTime(bad.started_at)})`,
        Router.href('collect'), 'Журнал запуска']);
      const cov = last.coverage_pct;
      if (cov != null && cov < 90) items.push(['warn', `Полнота последнего сбора ${fmtNum(cov, 1)}%`,
        Router.href('collect'), 'Запуски']);
      const edits = Object.values(asObj(App.meta && App.meta.edit_counts)).reduce((a, b) => a + b, 0);
      if (edits) items.push(['info', `Ваших правок поверх данных: ${NUM.format(edits)}`,
        Router.href('edits'), 'Мои правки']);
      if (!(App.meta && (App.meta.tables || []).length)) {
        items.push(['info', 'Данных ещё нет — создайте источник и запустите сбор',
          Router.href('sources'), 'Источники']);
      }
      if (!items.length) {
        box.replaceChildren(el('div', { class: 'card' },
          el('div', { class: 'row tight' }, el('span', { class: 'pill ok' }, 'всё ровно'),
            el('span', { class: 'muted tiny' }, 'Отдельного внимания сейчас не требуется.'))));
        return;
      }
      box.replaceChildren(el('div', { class: 'card' },
        el('h3', {}, 'Требует внимания'),
        ...items.map(([tone, text, href, label]) => el('div', { class: 'row tight', style: 'padding:4px 0' },
          el('span', { class: 'pill ' + tone }, tone === 'crit' ? 'важно' : tone === 'warn' ? 'внимание' : 'справочно'),
          el('span', {}, text),
          el('div', { class: 'spacer' }),
          el('a', { class: 'sm', href }, label + ' →')))));
    })().catch(() => box.replaceChildren(UI.errorBox(new Error('Не удалось посчитать внимание'),
      () => App.renderAttention(runs, last))));
  },

  /* ── данные: таблица ──────────────────────────────────────────────────── */
  async openData(arg) {
    const names = (App.meta?.tables || []).map((t) => t.name);
    const want = arg && names.includes(arg) ? arg : (App.table || App.firstTable());
    if (!want) { App.renderNoData(); return; }
    if (App.table !== want) await App.switchTable(want);
    Router.set('data', App.table);
  },

  /* «Данных ещё нет» обязан быть назван: раньше экран «Данные» на чистой
     сборке возвращался молча, и человек видел пустой лист с тулбаром —
     неотличимо от «база есть, но в ней 0 строк» и от «таблица не выбрана». */
  renderNoData() {
    const holder = $('dataTableWrap');
    if (!holder) return;
    const old = $('noDataNotice');
    if (old) old.remove();
    const box = el('div', { class: 'card', id: 'noDataNotice' },
      el('h3', {}, 'Данных ещё нет'),
      el('p', { class: 'muted' },
        'В этой папке нет собранной базы, поэтому таблицу не выбрать: выбирать '
        + 'нечего. Это не поломка — сбор ещё не запускался.'),
      el('div', { class: 'row tight' },
        el('a', { class: 'primary sm', href: Router.href('collect') },
          'Перейти к сбору'),
        el('a', { class: 'sm', href: Router.href('sources') }, 'Источники'),
        el('span', { class: 'muted tiny' },
          'или демо-набор: python -m redcat.tools.demo_data')));
    holder.replaceChildren(box);
  },

  clearNoData() {
    const notice = $('noDataNotice');
    if (notice) notice.remove();
    const table = $('dataTableEl');
    if (table) table.hidden = false;
  },

  async switchTable(name) {
    if (!name) return;
    App.clearNoData();
    App.table = name;
    $('dataTable').value = name;
    App.filters = []; App.sort = null; App.page = 1; App.visible = null;
    const info = await api.get('columns', { table: name }, { timeout: 60000 });
    App.columns = info.columns;
    App.idField = info.id_field;
    App.nameField = info.name_field;
    const ff = $('facetField');
    ff.innerHTML = '';
    App.columns.forEach((c) => ff.appendChild(el('option', { value: c.name }, c.label || c.name)));
    ff.value = App.columns.find((c) => /name|развитие|status|type|developer|назв/i.test(c.name))?.name
      || (App.columns[0] || {}).name;
    App.renderFilters();
    await App.loadViews();
    await App.reload();
    await App.loadFacets();
  },

  query() {
    return {
      filters: App.filters.filter((f) => f.field),
      match: $('filterMatch').value,
      sort: App.sort, desc: App.desc, page: App.page, page_size: App.pageSize,
      include_hidden: $('showHidden').checked,
      only: $('onlyMode').value,
    };
  },

  async reload() {
    if (!App.table) return;
    /* Контейнер — обёртка таблицы, а не её родитель «на момент вызова»:
       UI.load сначала кладёт в контейнер скелетон, то есть стирает саму
       <table id="dataTableEl">. Прежний код брал $('dataTableEl').parentNode и
       после первой же отрисовки терял таблицу: renderGrid спотыкался о null и
       экран «Данные» показывал err-box вместо сетки. Теперь сетка строится
       загрузчиком и возвращается как узел — как на всех остальных экранах. */
    const wrap = $('dataTableWrap');
    if (!wrap) return;
    await UI.load(wrap, async () => {
      const res = await api.get('query', { table: App.table, q: App.query() }, { timeout: 60000 });
      App.lastResult = res;
      $('dataCount').textContent = `${NUM.format(res.total)} строк${App.filters.length ? ' (отфильтровано)' : ''}`;
      return App.buildGrid(res);
    }, { kind: 'table', rows: 8 }).catch(() => null);
  },

  buildGrid(res) {
    const cols = App.visible || res.columns;
    const thead = el('thead');
    const tbody = el('tbody');
    const labelOf = (name) => {
      const info = (App.columns || []).find((x) => x.name === name);
      return (info && info.label) || name;
    };

    thead.replaceChildren(el('tr', {},
      el('th', { style: 'width:78px' }, '·'),
      cols.map((c) => {
        const th = el('th', { title: `Колонка ${c}` });
        if (App.sort === c) th.setAttribute('aria-sort', App.desc ? 'descending' : 'ascending');
        th.appendChild(el('button', {
          type: 'button', class: 'th-sort',
          onclick: () => { App.desc = App.sort === c ? !App.desc : false; App.sort = c; App.page = 1; App.reload(); },
        }, labelOf(c), el('span', { class: 'sort' + (App.sort === c ? ' on' : ' idle'), 'aria-hidden': 'true' },
          App.sort === c ? (App.desc ? '▼' : '▲') : '↕')));
        return th;
      })));

    tbody.replaceChildren(...(res.rows || []).map((row) => {
      const rid = row[res.id_field];
      const tr = el('tr', { class: row._hidden ? 'hidden-row' : '' });
      tr.appendChild(el('td', {}, el('div', { class: 'rowact' },
        el('button', {
          class: row._star ? 'star-on' : '', type: 'button',
          title: row._star ? 'убрать из избранного' : 'в избранное',
          'aria-label': row._star ? 'убрать из избранного' : 'в избранное',
          onclick: () => App.flag(rid, 'star', !row._star),
        }, row._star ? '★' : '☆'),
        el('button', { type: 'button', title: 'скрыть из выдачи', 'aria-label': 'скрыть запись из выдачи',
          onclick: () => App.flag(rid, 'hidden', !row._hidden) }, '🚫'),
        el('button', { type: 'button', title: 'карточка записи', 'aria-label': 'открыть карточку записи',
          onclick: () => App.openRecord(rid) }, '⋯'))));
      cols.forEach((c) => {
        const v = row[c];
        const edited = (row._edited || []).includes(c);
        const td = el('td', {
          class: [typeof v === 'number' ? 'num' : '', 'editable', edited ? 'edited' : ''].filter(Boolean).join(' '),
          title: edited ? `было: ${row._original[c]}` : String(v ?? ''),
        }, typeof v === 'number' ? fmtNum(v, Number.isInteger(v) ? 0 : 2) : short(v));
        td.addEventListener('dblclick', () => App.editCell(td, rid, c, v));
        tr.appendChild(td);
      });
      return tr;
    }));

    const pager = $('dataPager');
    pager.replaceChildren(
      el('button', { class: 'sm', type: 'button', disabled: res.page <= 1, onclick: () => { App.page = 1; App.reload(); } }, '«'),
      el('button', { class: 'sm', type: 'button', disabled: res.page <= 1, onclick: () => { App.page--; App.reload(); } }, '‹ назад'),
      el('span', {}, `стр. ${res.page} из ${res.pages}`),
      el('button', { class: 'sm', type: 'button', disabled: res.page >= res.pages, onclick: () => { App.page++; App.reload(); } }, 'вперёд ›'),
      el('button', { class: 'sm', type: 'button', disabled: res.page >= res.pages, onclick: () => { App.page = res.pages; App.reload(); } }, '»'),
      el('span', { class: 'muted' }, 'на странице:'),
      el('select', {
        'aria-label': 'строк на странице',
        onchange: (e) => { App.pageSize = +e.target.value; App.page = 1; App.reload(); },
      }, [50, 100, 250, 500].map((n) => el('option', { value: n, selected: n === App.pageSize ? '' : null }, n))));

    return el('table', { id: 'dataTableEl' }, thead, tbody);
  },

  editCell(td, rid, field, oldValue) {
    if (td.querySelector('input')) return;
    const input = el('input', { class: 'cell-input', value: oldValue ?? '', 'aria-label': `Правка поля ${field}` });
    td.replaceChildren(input);
    input.focus(); input.select();
    let done = false;
    const finish = async (save) => {
      if (done) return; done = true;
      const value = input.value;
      if (!save || String(value) === String(oldValue ?? '')) { App.reload(); return; }
      try {
        await api.post('edit', { table: App.table, id: rid, field, value, old_value: oldValue });
        toast('Правка сохранена локально');
        await App.loadMeta();
        App.reload();
      } catch (e) { toast(e.message, true); App.reload(); }
    };
    input.addEventListener('blur', () => finish(true));
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') finish(true);
      if (e.key === 'Escape') finish(false);
    });
  },

  async flag(rid, flag, on) {
    try {
      await api.post('flag', { table: App.table, id: rid, flag, on });
      App.reload();
    } catch (e) { toast(e.message, true); }
  },

  toggleFilters() {
    const p = $('filterPanel');
    const open = p.style.display === 'none' || !p.style.display;
    p.style.display = open ? 'block' : 'none';
    $('toggleFiltersBtn').setAttribute('aria-expanded', open ? 'true' : 'false');
  },

  addFilter(preset) {
    App.filters.push(preset || { field: (App.columns[0] || {}).name, op: 'contains', value: '' });
    App.renderFilters();
    $('filterPanel').style.display = 'block';
    $('toggleFiltersBtn').setAttribute('aria-expanded', 'true');
  },

  clearFilters() { App.filters = []; App.renderFilters(); App.page = 1; App.reload(); },

  renderFilters() {
    const OPS = {
      eq: 'равно', ne: 'не равно', gt: 'больше', gte: '≥', lt: 'меньше', lte: '≤',
      between: 'в диапазоне', contains: 'содержит', notcontains: 'не содержит',
      starts: 'начинается с', ends: 'заканчивается', empty: 'пусто',
      notempty: 'не пусто', in: 'один из (через ;)', regex: 'рег. выражение',
    };
    if (!App.columns.length) {
      $('filterRows').replaceChildren(el('div', { class: 'tiny muted' }, 'Колонки ещё не загружены.'));
      return;
    }
    $('filterRows').replaceChildren(...App.filters.map((f, i) => el('div', { class: 'filter-row' },
      el('select', { 'aria-label': 'поле', onchange: (e) => { f.field = e.target.value; } },
        App.columns.map((c) => el('option', { value: c.name, selected: c.name === f.field ? '' : null }, c.label || c.name))),
      el('select', { 'aria-label': 'условие', onchange: (e) => { f.op = e.target.value; App.renderFilters(); } },
        Object.entries(OPS).map(([k, v]) => el('option', { value: k, selected: k === f.op ? '' : null }, v))),
      ['empty', 'notempty'].includes(f.op) ? el('span', { class: 'muted tiny' }, '—')
        : f.op === 'between'
          ? el('div', { class: 'row tight' },
            el('input', { value: f.values?.[0] ?? '', placeholder: 'от', 'aria-label': 'от', style: 'width:48%', onchange: (e) => { f.values = [e.target.value, f.values?.[1] ?? '']; } }),
            el('input', { value: f.values?.[1] ?? '', placeholder: 'до', 'aria-label': 'до', style: 'width:48%', onchange: (e) => { f.values = [f.values?.[0] ?? '', e.target.value]; } }))
          : el('input', {
            value: f.value ?? '', placeholder: 'значение', 'aria-label': 'значение',
            onchange: (e) => {
              if (f.op === 'in') f.values = e.target.value.split(';').map((s) => s.trim()).filter(Boolean);
              else f.value = e.target.value;
            },
            onkeydown: (e) => { if (e.key === 'Enter') { e.target.blur(); App.page = 1; App.reload(); } },
          }),
      el('button', { class: 'sm ghost', type: 'button', title: 'убрать условие',
        onclick: () => { App.filters.splice(i, 1); App.renderFilters(); App.reload(); } }, '✕'))));
  },

  async loadFacets() {
    if (!App.table) return;
    const field = $('facetField').value;
    await UI.load($('facetList'), async () => {
      const res = await api.get('facets', {
        table: App.table, field, q: { filters: App.filters.filter((f) => f.field), match: $('filterMatch').value },
      }, { timeout: 60000 });
      const values = asList(res.values);
      if (!values.length) return UI.empty({ icon: '🧩', text: 'В этом поле нет значений.' });
      const max = Math.max(...values.map((v) => v.count), 1);
      return values.map((v) => el('div', {
        class: 'bar-row facet-row',
        title: `Отфильтровать по «${v.value}»`,
        onclick: () => { App.addFilter({ field, op: 'eq', value: v.value }); App.page = 1; App.reload(); },
      },
        el('div', {},
          el('div', { style: 'overflow:hidden;text-overflow:ellipsis' }, short(v.value, 26) || '(пусто)'),
          el('div', { class: 'bar-track', style: 'height:5px;margin-top:2px' },
            el('div', { class: 'bar-fill', style: `width:${(v.count / max) * 100}%` }))),
        el('span', { class: 'bar-val' }, NUM.format(v.count))));
    }, { kind: 'rows', rows: 6 }).catch(() => null);
  },

  async openColumns() {
    const cols = App.lastResult?.columns || (App.columns || []).map((c) => c.name);
    const vis = new Set(App.visible || cols);
    let computed = [];
    try { computed = (await api.get('columns', { table: App.table })).computed || []; } catch (e) { computed = []; }
    const nameInput = el('input', { placeholder: 'название колонки', style: 'width:100%' });
    const exprInput = el('input', { placeholder: 'price / total_area', style: 'width:100%' });
    const labelOf = (name) => {
      const info = (App.columns || []).find((x) => x.name === name);
      return (info && info.label) || name;
    };

    App.drawer('Колонки таблицы',
      el('div', {},
        el('div', { class: 'row tight', style: 'margin-bottom:10px' },
          el('button', { class: 'sm', type: 'button', onclick: () => { App.visible = null; App.reload(); App.openColumns(); } }, 'Показать все'),
          el('button', { class: 'sm', type: 'button', onclick: () => { App.visible = [App.idField, App.nameField]; App.reload(); App.openColumns(); } }, 'Только ключевые')),
        ...cols.map((c) => el('label', { class: 'inline check-line' },
          el('input', {
            type: 'checkbox', checked: vis.has(c) ? '' : null,
            onchange: (e) => {
              if (e.target.checked) vis.add(c); else vis.delete(c);
              App.visible = cols.filter((x) => vis.has(x));
              App.reload();
            },
          }), labelOf(c))),
        el('h3', { style: 'margin-top:18px' }, 'Своя колонка-формула'),
        el('div', { class: 'tiny muted', style: 'margin-bottom:8px' },
          'Считается на лету из других колонок. Например: price / total_area.'),
        ...computed.map((c) => el('div', { class: 'row tight', style: 'padding:3px 0' },
          el('span', { class: 'chip' }, c.name), el('span', { class: 'tiny mono muted' }, c.expr),
          el('div', { class: 'spacer' }),
          el('button', {
            class: 'sm ghost', type: 'button',
            onclick: async () => {
              await api.post('computed_delete', { table: App.table, name: c.name });
              App.reload(); App.openColumns();
            },
          }, '✕'))),
        nameInput, el('div', { style: 'height:6px' }), exprInput,
        el('button', {
          class: 'primary sm', style: 'margin-top:8px', type: 'button',
          onclick: async () => {
            try {
              await api.post('computed_save', {
                table: App.table, name: nameInput.value.trim(), expr: exprInput.value.trim(),
              });
              toast('Колонка добавлена'); App.visible = null; App.reload(); App.openColumns();
            } catch (e) { toast(e.message, true); }
          },
        }, 'Добавить колонку')));
  },

  openBulk() {
    if (!App.table) return;
    const state = { field: (App.columns[0] || {}).name, mode: 'set', value: '', find: '' };
    const modes = {
      set: 'установить значение', replace: 'заменить текст',
      regex: 'заменить по рег. выражению', trim: 'убрать лишние пробелы',
      formula: 'посчитать по формуле',
    };
    const body = el('div', {});
    const render = () => body.replaceChildren(
      el('p', { class: 'tiny muted' },
        'Правка применится ко всем строкам, подходящим под текущий фильтр '
        + `(сейчас: ${App.filters.length ? App.filters.length + ' условие(й)' : 'фильтра нет — вся таблица'}). `,
        'В чужой API правки не отправляются.'),
      el('label', { class: 'field' }, 'колонка',
        el('select', { onchange: (e) => { state.field = e.target.value; } },
          App.columns.map((c) => el('option', { value: c.name, selected: c.name === state.field ? '' : null }, c.label || c.name)))),
      el('label', { class: 'field', style: 'margin-top:9px' }, 'действие',
        el('select', { onchange: (e) => { state.mode = e.target.value; render(); } },
          Object.entries(modes).map(([k, v]) => el('option', { value: k, selected: k === state.mode ? '' : null }, v)))),
      ['replace', 'regex'].includes(state.mode)
        ? el('label', { class: 'field', style: 'margin-top:9px' }, 'что искать',
          el('input', { value: state.find, onchange: (e) => { state.find = e.target.value; } })) : null,
      state.mode !== 'trim'
        ? el('label', { class: 'field', style: 'margin-top:9px' },
          state.mode === 'formula' ? 'формула (например price / total_area)' : 'новое значение',
          el('input', { value: state.value, onchange: (e) => { state.value = e.target.value; } })) : null,
      el('div', { class: 'row', style: 'margin-top:13px' },
        el('button', {
          class: 'primary', type: 'button',
          onclick: async () => {
            try {
              const r = await api.post('edit_bulk', {
                table: App.table, field: state.field, mode: state.mode,
                value: state.value, find: state.find,
                filters: App.filters.filter((f) => f.field), match: $('filterMatch').value,
              }, { timeout: 60000 });
              toast(`Изменено строк: ${r.updated}`);
              App.closeDrawer(); await App.loadMeta(); App.reload();
            } catch (e) { toast(e.message, true); }
          },
        }, 'Применить'),
        el('button', { type: 'button', onclick: () => App.closeDrawer() }, 'Отмена')));
    render();
    App.drawer('Массовая правка', body);
  },

  async saveView() {
    const name = await UI.prompt('Название сохранённого вида', '', { title: 'Сохранить вид' });
    if (!name || !name.trim()) return;
    try {
      await api.post('view_save', {
        name: name.trim(), table: App.table,
        payload: { filters: App.filters, match: $('filterMatch').value, sort: App.sort, desc: App.desc, visible: App.visible },
      });
      toast('Вид сохранён'); App.loadViews();
    } catch (e) { toast(e.message, true); }
  },

  async loadViews() {
    const box = $('savedViews');
    if (!box) return;
    try {
      const res = await api.get('views', { source: App.table });
      box.replaceChildren(...(asList(res.items).length
        ? res.items.map((v) => el('span', { class: 'chip' },
          el('span', { style: 'cursor:pointer', onclick: () => App.applyView(v) }, v.name),
          el('button', { type: 'button', title: 'удалить вид', onclick: async () => { await api.post('view_delete', { id: v.id }); App.loadViews(); } }, '×')))
        : [el('span', { class: 'tiny muted' }, 'сохранённых видов пока нет')]));
    } catch (e) {
      // Молчание здесь враждебно: пустой блок читается как «видов нет», и
      // человек решает, что он их не сохранял, хотя список просто не
      // загрузился. Сбой обязан быть назван — с причиной.
      box.replaceChildren(el('span', { class: 'tiny warn' },
        'сохранённые виды не загрузились: ' + ((e && e.message) ? e.message : String(e))));
    }
  },

  applyView(v) {
    const p = asObj(v.payload);
    App.filters = asList(p.filters);
    App.sort = p.sort; App.desc = !!p.desc; App.visible = p.visible || null;
    $('filterMatch').value = p.match || 'AND';
    App.page = 1; App.renderFilters(); App.reload();
  },

  exportData(format) {
    window.location = api.link('export', { table: App.table, format, what: 'table', q: App.query() });
  },

  exportEdits(format) { window.location = api.link('export', { what: 'edits', format }); },

  exportCompleteness(what, format) {
    const table = $('cTable').value;
    if (!table) { toast('Не выбрана таблица', true); return; }
    const threshold = +$('cThreshold').value || 80;
    const filters = (App.table === table) ? App.filters.filter((f) => f.field) : [];
    window.location = api.link('export', {
      what: what === 'fields' ? 'completeness_fields' : 'completeness_records',
      format, table, threshold,
      q: { filters, match: $('filterMatch').value },
    });
  },

  exportExternal(format) {
    if (!App.extTable) { toast('Не выбрана таблица', true); return; }
    window.location = api.link('export', { table: App.extTable, format, what: 'table' });
  },

  exportCrossCheck(format) {
    if (!App.extTable) { toast('Не выбрана таблица', true); return; }
    window.location = api.link('export', { what: 'cross_check', source: App.extTable, format });
  },

  /* ── панель записи (drawer) с фокус-трапом ──────────────────────────── */
  drawer(title, content) {
    const d = $('drawer');
    App._drawerPrev = document.activeElement;
    const closeBtn = el('button', { class: 'ghost', type: 'button', id: 'drawerCloseBtn',
      title: 'Закрыть панель', onclick: () => App.closeDrawer() }, '✕');
    d.replaceChildren(
      el('div', { class: 'row', style: 'margin-bottom:13px' },
        el('h2', { class: 'drawer-title', id: 'drawerTitle', style: 'margin:0;font-size:16px' }, title),
        el('div', { class: 'spacer' }), closeBtn),
      content);
    d.classList.add('open');
    d.setAttribute('aria-hidden', 'false');
    closeBtn.focus();
  },

  closeDrawer() {
    const d = $('drawer');
    if (!d.classList.contains('open')) return;
    d.classList.remove('open');
    d.setAttribute('aria-hidden', 'true');
    if (App._drawerPrev && App._drawerPrev.focus) { try { App._drawerPrev.focus(); } catch (e) { /* nothing */ } }
  },

  trapDrawer(e) {
    const d = $('drawer');
    if (e.key !== 'Tab' || !d.classList.contains('open')) return;
    const f = [...d.querySelectorAll('button, input, textarea, select, a[href]')].filter((x) => !x.disabled);
    if (!f.length) return;
    const first = f[0], last = f[f.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  },

  async openRecord(rid) {
    try {
      const r = await api.get('record', { table: App.table, id: rid });
      const row = asObj(r.row);
      const labelOf = (name) => {
        const info = (App.columns || []).find((x) => x.name === name);
        return (info && info.label) || name;
      };
      const dl = el('dl', {});
      Object.entries(row).forEach(([k, v]) => {
        if (k.startsWith('_')) return;
        const edited = (row._edited || []).includes(k);
        dl.appendChild(el('dt', { title: k }, labelOf(k)));
        dl.appendChild(el('dd', { style: edited ? 'color:var(--edit)' : '' },
          String(v ?? '—'), edited ? el('span', { class: 'tiny muted' }, ` (было: ${row._original[k]})`) : null));
      });
      const noteBox = el('textarea', { rows: 2, placeholder: 'заметка к записи…', 'aria-label': 'заметка к записе' });
      noteBox.value = row._note || '';
      const tagBox = el('input', { placeholder: 'добавить тег и Enter', 'aria-label': 'новый тег' });
      tagBox.addEventListener('keydown', async (e) => {
        if (e.key !== 'Enter' || !e.target.value.trim()) return;
        await api.post('tag', { table: App.table, id: rid, tag: e.target.value.trim(), on: true });
        e.target.value = ''; App.openRecord(rid); App.reload();
      });

      const content = el('div', {},
        el('div', { class: 'row tight', style: 'margin-bottom:11px' },
          el('button', { class: 'sm', type: 'button', onclick: () => App.flag(rid, 'star', !row._star) }, row._star ? '★ в избранном' : '☆ в избранное'),
          el('button', { class: 'sm', type: 'button', onclick: () => App.flag(rid, 'hidden', !row._hidden) }, row._hidden ? 'вернуть' : 'скрыть'),
          asList(r.edits).some((e) => e.active) ? el('button', {
            class: 'sm danger', type: 'button',
            onclick: async () => { await api.post('edit_revert', { table: App.table, id: rid }); toast('Правки записи отменены'); App.openRecord(rid); App.reload(); },
          }, '↺ откатить правки') : null),
        el('div', { class: 'row tight', style: 'margin-bottom:9px' },
          asList(row._tags).map((t) => el('span', { class: 'chip' }, t,
            el('button', {
              type: 'button',
              onclick: async () => { await api.post('tag', { table: App.table, id: rid, tag: t, on: false }); App.openRecord(rid); App.reload(); },
            }, '×')))),
        tagBox,
        el('div', { style: 'margin-top:9px' }, noteBox,
          el('button', {
            class: 'sm', style: 'margin-top:5px', type: 'button',
            onclick: async () => { await api.post('note', { table: App.table, id: rid, note: noteBox.value }); toast('Заметка сохранена'); App.reload(); },
          }, 'Сохранить заметку')),
        el('h3', { style: 'margin-top:16px' }, 'Значения'), dl,
        el('div', { id: 'relatedBox' }),
        asList(r.numeric_fields).length ? el('div', {},
          el('h3', { style: 'margin-top:16px' }, 'История значения'),
          el('select', {
            'aria-label': 'поле для истории',
            onchange: (e) => App.recordSeries(rid, e.target.value),
          }, r.numeric_fields.map((f) => el('option', { value: f }, labelOf(f)))),
          el('div', { id: 'seriesBox', style: 'margin-top:9px' })) : null,
        asList(r.edits).length ? el('div', {},
          el('h3', { style: 'margin-top:16px' }, 'История правок'),
          el('div', { class: 'tiny' }, r.edits.map((e) => el('div', { style: 'padding:3px 0;border-bottom:1px solid var(--line)' },
            el('span', { class: e.active ? '' : 'muted' }, `${labelOf(e.field)}: ${e.old_value ?? '—'} → ${e.new_value}`),
            el('span', { class: 'muted' }, ` · ${fmtTime(e.ts)}${e.active ? '' : ' (отменена)'}`))))) : null);
      App.drawer(`Запись ${rid}`, content);
      if (asList(r.numeric_fields).length) App.recordSeries(rid, r.numeric_fields[0]);
      App.loadRelated(rid);
    } catch (e) { toast(e.message, true); }
  },

  async loadRelated(rid) {
    const box = $('relatedBox');
    if (!box) return;
    await UI.load(box, async () => {
      const r = await api.get('related', { table: App.table, id: rid });
      const groups = asList(r.groups);
      if (!groups.length) return null;
      const nodes = [el('h3', { style: 'margin-top:16px' }, 'Связанные записи')];
      groups.forEach((g) => {
        const preview = el('div', { class: 'tiny muted' });
        asList(g.rows).slice(0, 3).forEach((row) => {
          const vals = Object.values(asObj(row))
            .filter((v) => v !== null && typeof v !== 'object')
            .slice(0, 4)
            .join(' · ');
          preview.appendChild(el('div',
            { style: 'padding:2px 0;overflow:hidden;text-overflow:ellipsis' }, short(vals, 70)));
        });
        const goto = el('button', {
          class: 'sm', type: 'button',
          onclick: async () => {
            App.closeDrawer();
            await App.switchTable(g.table);
            App.filters = [{
              field: g.direction === 'child' ? g.filter_field : g.id_field,
              op: 'eq', value: g.link_value,
            }];
            App.renderFilters();
            $('filterPanel').style.display = 'block';
            App.page = 1;
            App.reload();
            Router.set('data', g.table);
          },
        }, 'Показать все →');
        nodes.push(el('div', { style: 'margin-bottom:11px' },
          el('div', { class: 'row tight' },
            el('b', {}, g.table),
            el('span', { class: 'pill info' }, NUM.format(g.count || 0)),
            el('div', { class: 'spacer' }), goto),
          preview));
      });
      return nodes;
    }, { kind: 'rows', rows: 2 }).catch(() => null);
  },

  async recordSeries(rid, field) {
    const box = $('seriesBox');
    if (!box) return;
    await UI.load(box, async () => {
      const r = await api.get('record_series', { source: App.table, id: rid, field });
      if (r.reason) {
        // пустой ряд из-за сбоя чтения — это НЕ «истории ещё нет»
        return el('div', { class: 'tiny warn' },
          'Историю по этой записи не удалось прочитать: ' + r.reason);
      }
      if (!asList(r.series).length) {
        return el('div', { class: 'tiny muted' },
          'История по этой записи ещё не накоплена — она появляется после нескольких запусков сбора.');
      }
      return lineChart(field, r.series.map((s) => (s.ts || '').slice(5, 10)),
        [{ name: field, values: r.series.map((s) => s.value) }]);
    }, { kind: 'chart', rows: 1 }).catch(() => null);
  },

  /* ── поиск ────────────────────────────────────────────────────────────── */
  async openSearch(arg) {
    App.initSearch();
    if (arg) {
      $('searchInput').value = arg;
      await App.runSearch();
    }
  },

  initSearch() {
    const m = asObj(App.meta && App.meta.search);
    $('searchMeta').textContent = m.built_at
      ? `индекс: ${NUM.format(m.docs)} записей, собран ${fmtTime(m.built_at)}`
      : 'индекс ещё не построен';
  },

  async rebuildIndex() {
    toast('Строю индекс, это может занять минуту…');
    try {
      const r = await api.post('search_rebuild', {}, { timeout: 180000 });
      toast(`Индекс готов: ${NUM.format(r.documents)} записей`);
      await App.loadMeta(); App.initSearch();
    } catch (e) { toast(e.message, true); }
  },

  async runSearch() {
    const q = $('searchInput').value.trim();
    if (!q) return;
    Router.set('search', q);
    const box = $('searchResults');
    await UI.load(box, async () => {
      const r = await api.get('search', { q, source: $('searchSource').value, limit: 120 }, { timeout: 60000 });
      const items = asList(r.results);
      if (!items.length) {
        return el('div', { class: 'card' }, UI.empty({
          icon: '🔍',
          text: asObj(r.meta).built_at ? 'Ничего не найдено.' : 'Индекс не построен — нажмите «Перестроить индекс».',
          actionLabel: asObj(r.meta).built_at ? '' : 'Перестроить индекс',
          onAction: () => App.rebuildIndex(),
        }));
      }
      if (items[0].error) return el('div', { class: 'card' }, UI.errorBox(new Error(items[0].error)));
      return el('div', { class: 'card' },
        el('h3', {}, `Найдено: ${items.length}`),
        ...items.map((x) => el('div', {
          class: 'search-hit',
          onclick: () => { Router.go('data', x.source); App.switchTable(x.source).then(() => App.openRecord(x.record_id)); },
        },
          el('div', {}, el('span', { class: 'pill info' }, x.source), ' ',
            el('b', {}, x.title || x.record_id),
            el('span', { class: 'muted tiny' }, ` · id ${x.record_id}`)),
          el('div', { class: 'tiny muted', html: esc(x.snippet).replace(/«/g, '<b style="color:var(--accent)">').replace(/»/g, '</b>') }))));
    }, { kind: 'rows', rows: 6 }).catch(() => null);
  },

  /* ── аналитика ────────────────────────────────────────────────────────── */
  async openAnalytics(arg) {
    if (arg && ['pivot', 'summary', 'cross', 'trend', 'corr', 'pareto', 'hist', 'top', 'outliers', 'dupes'].includes(arg)) {
      App.anTab = arg;
      document.querySelectorAll('#anTabs button').forEach((x) =>
        x.classList.toggle('active', x.dataset.an === arg));
    }
    if (!$('anTable').value) $('anTable').value = App.table || App.firstTable();
    await App.analyticsTableChanged();
  },

  async analyticsTableChanged() {
    const table = $('anTable').value;
    if (!table) return;
    await UI.load($('anPanel'), async () => {
      const info = await api.get('columns', { table }, { timeout: 60000 });
      App.anColumns = info.columns;
      App.renderAnPanel();
      return null;
    }, { kind: 'rows', rows: 2 }).catch(() => null);
  },

  anFilters() {
    return $('anUseFilters').checked && $('anTable').value === App.table
      ? { filters: App.filters.filter((f) => f.field), match: $('filterMatch').value } : {};
  },

  renderAnPanel() {
    const cols = App.anColumns || [];
    const names = cols.map((c) => c.name);
    const labels = Object.fromEntries(cols.map((c) => [c.name, c.label || c.name]));
    const numeric = cols.filter((c) => /INT|REAL|NUM|FLOA/.test(c.type)).map((c) => c.name);
    const sel = (id, list, extra) => el('select', { id, 'aria-label': id },
      (extra ? [el('option', { value: '' }, extra)] : [])
        .concat(list.map((n) => el('option', { value: n }, labels[n] || n))));
    const panel = $('anPanel');
    $('anResult').replaceChildren();

    if (!names.length) {
      panel.replaceChildren(el('div', { class: 'card' },
        UI.empty({ icon: '📊', text: 'В таблице нет колонок — выберите другую таблицу.' })));
      return;
    }

    if (App.anTab === 'pivot') {
      panel.replaceChildren(el('div', { class: 'card' },
        el('div', { class: 'row' },
          el('label', { class: 'field' }, 'разрез (группировка)', sel('anDim', names)),
          el('label', { class: 'field' }, 'агрегация', el('select', { id: 'anAgg', 'aria-label': 'агрегация' },
            Object.entries({
              count: 'количество', count_distinct: 'уникальных', sum: 'сумма', avg: 'среднее',
              median: 'медиана', min: 'минимум', max: 'максимум', p25: '25-й перцентиль', p75: '75-й перцентиль',
            }).map(([k, v]) => el('option', { value: k }, v)))),
          el('label', { class: 'field' }, 'поле значения', sel('anMetric', numeric.length ? numeric : names, '— не нужно —')),
          el('button', { class: 'primary', type: 'button', onclick: () => App.runPivot() }, 'Построить'))));
    } else if (App.anTab === 'cross') {
      panel.replaceChildren(el('div', { class: 'card' }, el('div', { class: 'row' },
        el('label', { class: 'field' }, 'строки', sel('anRow', names)),
        el('label', { class: 'field' }, 'колонки', sel('anCol', names)),
        el('label', { class: 'field' }, 'агрегация', el('select', { id: 'anAgg2', 'aria-label': 'агрегация' },
          Object.entries({ count: 'количество', avg: 'среднее', median: 'медиана', sum: 'сумма' })
            .map(([k, v]) => el('option', { value: k }, v)))),
        el('label', { class: 'field' }, 'поле значения', sel('anMetric2', numeric.length ? numeric : names, '— не нужно —')),
        el('button', { class: 'primary', type: 'button', onclick: () => App.runCross() }, 'Построить'))));
    } else if (App.anTab === 'summary') {
      panel.replaceChildren(el('div', { class: 'card' },
        el('div', { class: 'row' },
          el('label', { class: 'field' }, 'разрез', sel('anDim', names)),
          el('label', { class: 'field' }, 'числовое поле', sel('anMetric', numeric.length ? numeric : names)),
          el('button', { class: 'primary', type: 'button', onclick: () => App.runSummary() }, 'Построить'))));
    } else if (App.anTab === 'trend') {
      const dateLike = names.filter((n) => /date|дата|created|updated|deadline|_at|from|to/i.test(n));
      panel.replaceChildren(el('div', { class: 'card' },
        el('div', { class: 'row' },
          el('label', { class: 'field' }, 'колонка с датой', sel('anDate', dateLike.length ? dateLike : names)),
          el('label', { class: 'field' }, 'детализация', el('select', { id: 'anGran', 'aria-label': 'детализация' },
            Object.entries({ day: 'по дням', week: 'по неделям', month: 'по месяцам', year: 'по годам' })
              .map(([k, v]) => el('option', { value: k, selected: k === 'month' ? '' : null }, v)))),
          el('label', { class: 'field' }, 'агрегация', el('select', { id: 'anAgg3', 'aria-label': 'агрегация' },
            Object.entries({ count: 'количество', avg: 'среднее', median: 'медиана', sum: 'сумма', max: 'максимум' })
              .map(([k, v]) => el('option', { value: k }, v)))),
          el('label', { class: 'field' }, 'поле значения', sel('anMetric3', numeric.length ? numeric : names, '— не нужно —')),
          el('button', { class: 'primary', type: 'button', onclick: () => App.runTrend() }, 'Построить'))));
    } else if (App.anTab === 'corr') {
      panel.replaceChildren(el('div', { class: 'card' },
        el('div', { class: 'row' },
          el('label', { class: 'field' }, 'поле X', sel('anX', numeric.length ? numeric : names)),
          el('label', { class: 'field' }, 'поле Y', sel('anY', numeric.length ? numeric : names)),
          el('button', { class: 'primary', type: 'button', onclick: () => App.runCorr() }, 'Посчитать'))));
    } else if (App.anTab === 'pareto') {
      panel.replaceChildren(el('div', { class: 'card' },
        el('div', { class: 'row' },
          el('label', { class: 'field' }, 'разрез', sel('anDim', names)),
          el('label', { class: 'field' }, 'агрегация', el('select', { id: 'anAgg4', 'aria-label': 'агрегация' },
            Object.entries({ count: 'количество', sum: 'сумма' }).map(([k, v]) => el('option', { value: k }, v)))),
          el('label', { class: 'field' }, 'поле значения', sel('anMetric4', numeric.length ? numeric : names, '— не нужно —')),
          el('button', { class: 'primary', type: 'button', onclick: () => App.runPareto() }, 'Построить'))));
    } else if (App.anTab === 'hist') {
      panel.replaceChildren(el('div', { class: 'card' }, el('div', { class: 'row' },
        el('label', { class: 'field' }, 'числовое поле', sel('anField', numeric.length ? numeric : names)),
        el('label', { class: 'field' }, 'интервалов', el('input', { id: 'anBins', type: 'number', value: 20, min: 4, max: 60, style: 'width:90px' })),
        el('button', { class: 'primary', type: 'button', onclick: () => App.runHist() }, 'Построить'))));
    } else if (App.anTab === 'top') {
      panel.replaceChildren(el('div', { class: 'card' }, el('div', { class: 'row' },
        el('label', { class: 'field' }, 'поле', sel('anField', numeric.length ? numeric : names)),
        el('label', { class: 'field' }, 'подпись', sel('anLabel', names, '— id —')),
        el('label', { class: 'field' }, 'сколько', el('input', { id: 'anN', type: 'number', value: 10, min: 3, max: 50, style: 'width:80px' })),
        el('button', { class: 'primary', type: 'button', onclick: () => App.runTop() }, 'Показать'))));
    } else if (App.anTab === 'outliers') {
      panel.replaceChildren(el('div', { class: 'card' },
        el('div', { class: 'row' },
          el('label', { class: 'field' }, 'числовое поле', sel('anField', numeric.length ? numeric : names)),
          el('label', { class: 'field' }, 'искать внутри групп', sel('anGroup', names, '— по всей таблице —')),
          el('label', { class: 'field' }, 'порог', el('input', { id: 'anZ', type: 'number', value: 3.5, step: 0.5, min: 1.5, style: 'width:90px' })),
          el('button', { class: 'primary', type: 'button', onclick: () => App.runOutliers() }, 'Найти'))));
    } else {
      panel.replaceChildren(el('div', { class: 'card' },
        el('div', { class: 'row' },
          el('label', { class: 'field' }, 'ключ дубликата', sel('anField', names)),
          el('label', { class: 'field' }, 'и (необязательно)', sel('anField2', names, '— только первое —')),
          el('button', { class: 'primary', type: 'button', onclick: () => App.runDupes() }, 'Найти'))));
    }
  },

  /* каждая аналитическая сборка — один и тот же паттерн: скелетон → результат/ошибка */
  async runPivot() {
    await UI.load($('anResult'), async () => {
      const r = await api.get('pivot', {
        table: $('anTable').value, dimensions: $('anDim').value,
        metric: $('anMetric').value, agg: $('anAgg').value, q: App.anFilters(), limit: 60,
      }, { timeout: 90000 });
      const dim = asList(r.dimensions)[0] || ($('anDim') ? $('anDim').value : '') || 'значение';
      return el('div', { class: 'card' },
        el('h3', {}, `${r.agg_label}${r.metric ? ' · ' + r.metric : ''} по «${dim}»`),
        barList(asList(r.data).map((d) => ({ label: d[dim], value: d.value, digits: 2 }))),
        renderTable([dim, 'value', 'rows_count'], asList(r.data).map((d) => ({
          [dim]: d[dim], value: d.value, rows_count: d.rows_count,
        }))));
    }, { kind: 'chart', rows: 6 }).catch(() => null);
  },

  async runCross() {
    await UI.load($('anResult'), async () => {
      const r = await api.get('crosstab', {
        table: $('anTable').value, row_field: $('anRow').value, col_field: $('anCol').value,
        metric: $('anMetric2').value, agg: $('anAgg2').value, q: App.anFilters(),
      }, { timeout: 90000 });
      if (!asList(r.rows).length) {
        return el('div', { class: 'card' }, UI.empty({ icon: '🧮', text: 'Нет данных для этой пары полей.' }));
      }
      return el('div', { class: 'card' },
        el('h3', {}, `${r.agg_label}: ${r.row_field} × ${r.col_field}`),
        heatTable(r.row_field, r.rows, r.cols, r.matrix));
    }, { kind: 'table', rows: 6 }).catch(() => null);
  },

  async runSummary() {
    await UI.load($('anResult'), async () => {
      const r = await api.get('group_summary', {
        table: $('anTable').value, dimension: $('anDim').value,
        metric: $('anMetric').value, q: App.anFilters(),
      }, { timeout: 90000 });
      if (!asList(r.groups).length) {
        return el('div', { class: 'card' }, UI.empty({ icon: '📊', text: 'Нет данных для сводки.' }));
      }
      const rows = r.groups.map((g) => ({
        [r.dimension]: g.group ?? '(пусто)', строк: g.rows_count,
        среднее: g.avg, медиана: g.median, 'разброс (IQR)': g.iqr,
        минимум: g.min, максимум: g.max, сумма: g.sum,
      }));
      return [
        el('div', { class: 'card' },
          el('h3', {}, `«${r.metric}» по «${r.dimension}» · ${r.groups.length} групп`),
          boxPlot(r.groups.map((g) => ({
            label: g.group ?? '(пусто)', min: g.min, p25: g.p25, median: g.median,
            p75: g.p75, max: g.max,
          })))),
        el('div', { class: 'card' }, el('h3', {}, 'Полная таблица'), renderTable(Object.keys(rows[0] || {}), rows)),
      ];
    }, { kind: 'chart', rows: 6 }).catch(() => null);
  },

  async runTrend() {
    await UI.load($('anResult'), async () => {
      const r = await api.get('timeseries', {
        table: $('anTable').value, date_field: $('anDate').value,
        granularity: $('anGran').value, agg: $('anAgg3').value,
        metric: $('anMetric3').value, q: App.anFilters(),
      }, { timeout: 90000 });
      if (!asList(r.data).length) {
        return el('div', { class: 'card' }, UI.empty({ icon: '📉',
          text: `В колонке «${r.date_field}» не нашлось разбираемых дат.` }));
      }
      const seriesData = asList(r.data);
      return [
        el('div', { class: 'card' },
          lineChart(`${r.agg_label}${r.metric ? ' · ' + r.metric : ''} ${r.granularity_label}`,
            seriesData.map((d) => d.period),
            [{ name: r.metric || 'записей', values: seriesData.map((d) => d.value) }])),
        el('div', { class: 'card' },
          el('h3', {}, 'Значения по периодам'),
          renderTable(['период', 'значение', 'строк'],
            seriesData.map((d) => ({ период: d.period, значение: d.value, строк: d.rows_count })))),
      ];
    }, { kind: 'chart', rows: 6 }).catch(() => null);
  },

  async runCorr() {
    await UI.load($('anResult'), async () => {
      const r = await api.get('correlation', {
        table: $('anTable').value, x: $('anX').value, y: $('anY').value, q: App.anFilters(),
      }, { timeout: 90000 });
      if (r.message) return el('div', { class: 'card' }, UI.empty({ icon: '🔗', text: r.message }));
      const strong = Math.abs(r.r) >= 0.6;
      return el('div', { class: 'card' },
        el('div', { class: 'row tight', style: 'margin-bottom:11px' },
          el('span', { class: 'pill ' + (strong ? 'ok' : 'info') }, `r = ${r.r}`),
          el('span', { class: 'pill info' }, r.strength),
          el('span', { class: 'muted tiny' }, `по ${NUM.format(r.n)} строкам, где заполнены оба поля`)),
        scatterChart(`${r.y_field} в зависимости от ${r.x_field}`, r.points, r.x_field, r.y_field, r));
    }, { kind: 'chart', rows: 6 }).catch(() => null);
  },

  async runPareto() {
    await UI.load($('anResult'), async () => {
      const r = await api.get('pareto', {
        table: $('anTable').value, dimension: $('anDim').value,
        agg: $('anAgg4').value, metric: $('anMetric4').value, q: App.anFilters(),
      }, { timeout: 90000 });
      if (r.message) return el('div', { class: 'card' }, UI.empty({ icon: '📊', text: r.message }));
      const labels = r.data.map((d) => short(d[r.dimension], 14));
      return [
        el('div', { class: 'card' },
          el('div', { class: 'row tight', style: 'margin-bottom:11px' },
            el('span', { class: 'pill ok' }, `A: ${r.a_count}`),
            el('span', { class: 'pill warn' }, `B: ${r.b_count}`),
            el('span', { class: 'pill info' }, `C: ${r.c_count}`),
            el('span', { class: 'muted tiny' }, r.summary)),
          paretoChart(`${r.agg_label}${r.metric ? ' · ' + r.metric : ''} по «${r.dimension}»`,
            labels, r.data.map((d) => d.value), r.data.map((d) => d.cumulative))),
        el('div', { class: 'card' },
          el('h3', {}, 'Вклад групп'),
          renderTable([r.dimension, 'значение', 'доля, %', 'накоплено, %', 'группа'],
            asList(r.data).map((d) => ({
              [r.dimension]: d[r.dimension] ?? '(пусто)', значение: d.value,
              'доля, %': d.share, 'накоплено, %': d.cumulative, группа: d.abc,
            })))),
      ];
    }, { kind: 'chart', rows: 6 }).catch(() => null);
  },

  async runHist() {
    await UI.load($('anResult'), async () => {
      const r = await api.get('histogram', {
        table: $('anTable').value, field: $('anField').value, bins: $('anBins').value, q: App.anFilters(),
      }, { timeout: 90000 });
      if (r.message) return el('div', { class: 'card' }, UI.empty({ icon: '📊', text: r.message }));
      return el('div', { class: 'card' },
        el('h3', {}, `Распределение «${r.field}» · ${NUM.format(r.total)} значений`),
        barList(asList(r.bins).map((b) => ({ label: `${fmtNum(b.from)} … ${fmtNum(b.to)}`, value: b.count }))));
    }, { kind: 'chart', rows: 6 }).catch(() => null);
  },

  async runTop() {
    await UI.load($('anResult'), async () => {
      const r = await api.get('topbottom', {
        table: $('anTable').value, field: $('anField').value, n: $('anN').value,
        label_field: $('anLabel').value, q: App.anFilters(),
      }, { timeout: 90000 });
      const labelField = $('anLabel').value;
      const labelOf = (row) => (labelField && row[labelField] != null) ? row[labelField]
        : (row[App.idField] ?? '');
      const cols = Object.keys((asList(r.top)[0]) || { [r.field]: null }).filter((c) => c !== '_v');
      const toBars = (list) => asList(list).map((row) => ({ label: labelOf(row), value: row[r.field] }));
      return [
        el('div', { class: 'card' }, el('h3', {}, `Максимальные значения «${r.field}»`),
          asList(r.top).length ? barList(toBars(r.top)) : UI.empty({ icon: '📈', text: 'Нет данных.' }),
          asList(r.top).length ? renderTable(cols, r.top) : null),
        el('div', { class: 'card' }, el('h3', {}, `Минимальные значения «${r.field}»`),
          asList(r.bottom).length ? barList(toBars(r.bottom)) : UI.empty({ icon: '📉', text: 'Нет данных.' }),
          asList(r.bottom).length ? renderTable(cols, r.bottom) : null),
      ];
    }, { kind: 'chart', rows: 6 }).catch(() => null);
  },

  async runOutliers() {
    await UI.load($('anResult'), async () => {
      const r = await api.get('outliers', {
        table: $('anTable').value, field: $('anField').value,
        group_by: $('anGroup').value, threshold: $('anZ').value, q: App.anFilters(),
      }, { timeout: 90000 });
      return el('div', { class: 'card' },
        el('h3', {}, `Выбросы «${r.field}»: ${r.found} из ${NUM.format(r.checked)} проверенных`),
        asList(r.items).length ? zStrip(r.items, r.threshold)
          : UI.empty({ icon: '✅', text: 'Выбросов не найдено — значения распределены ровно.' }),
        asList(r.items).length ? renderTable(['value', 'median', 'z', 'direction', 'group'],
          r.items.map((i) => ({ value: i.value, median: i.median, z: i.z, direction: i.direction, group: i.group ?? '—' })))
          : null);
    }, { kind: 'chart', rows: 6 }).catch(() => null);
  },

  async runDupes() {
    await UI.load($('anResult'), async () => {
      const fields = [$('anField').value, $('anField2').value].filter(Boolean).join(',');
      const r = await api.get('duplicates', { table: $('anTable').value, fields, q: App.anFilters() },
        { timeout: 90000 });
      return el('div', { class: 'card' },
        el('h3', {}, `Групп с дублями: ${NUM.format(r.group_count)} · лишних строк: ${NUM.format(r.extra_rows)}`),
        asList(r.groups).length ? renderTable([...r.fields, 'n'], r.groups)
          : UI.empty({ icon: '✅', text: 'Дубликатов нет.' }));
    }, { kind: 'table', rows: 6 }).catch(() => null);
  },

  /* ── качество ─────────────────────────────────────────────────────────── */
  async openQuality(arg) {
    const names = (App.meta?.tables || []).map((t) => t.name);
    if (arg && names.includes(arg)) $('qTable').value = arg;
    if (!$('qTable').value) $('qTable').value = App.table || App.firstTable();
    await Promise.all([App.loadQuality(), App.loadAnomalies()]);
    Router.set('quality', $('qTable').value);
  },

  async loadQuality() {
    const table = $('qTable').value;
    if (!table) return;
    await UI.load($('qualityTable'), async () => {
      const r = await api.get('profile', { table }, { timeout: 90000 });
      const rows = asList(r.columns).map((c) => ({
        колонка: c.label || c.field, 'заполнено, %': c.fill_rate, пусто: c.empty,
        уникальных: c.unique, минимум: c.min, медиана: c.median, максимум: c.max,
      }));
      if (!rows.length) return UI.empty({ icon: '🧪', text: 'В таблице нет колонок.' });
      return renderTable(Object.keys(rows[0]), rows);
    }, { kind: 'table', rows: 8 }).catch(() => null);
  },

  async loadAnomalies() {
    await UI.load($('anomalyList'), async () => {
      const r = await api.get('anomalies', { severity: $('anomSeverity').value }, { timeout: 60000 });
      const items = asList(r.items);
      if (r.reason) {
        // галочка «всё чисто» при сломанной базе — самая вредная из лживых пустот
        return UI.empty({ icon: '⚠️',
          text: 'Список аномалий не удалось прочитать: ' + r.reason });
      }
      if (!items.length) {
        return UI.empty({ icon: '✅',
          text: 'Аномалий не записано. Они появляются после запусков сбора.' });
      }
      return items.slice(0, 200).map((a) => el('div', {
        style: 'padding:7px 0;border-bottom:1px solid var(--line)',
      },
        el('div', { class: 'row tight' },
          el('span', { class: 'pill ' + (a.severity === 'critical' ? 'crit' : a.severity === 'warning' ? 'warn' : 'info') },
            a.severity === 'critical' ? 'критично' : a.severity === 'warning' ? 'внимание' : 'инфо'),
          el('span', { class: 'muted tiny' }, `${a.source || '—'} · ${a.kind} · запуск #${a.run_id}`)),
        el('div', {}, a.message)));
    }, { kind: 'rows', rows: 5 }).catch(() => null);
  },

  /* ── полнота ──────────────────────────────────────────────────────────── */
  async openCompleteness(arg) {
    const names = (App.meta?.tables || []).map((t) => t.name);
    if (arg && names.includes(arg)) $('cTable').value = arg;
    if (!$('cTable').value) $('cTable').value = App.table || App.firstTable();
    await App.loadCompleteness();
    Router.set('completeness', $('cTable').value);
  },

  async loadCompleteness() {
    const table = $('cTable').value;
    if (!table) return;
    const threshold = +$('cThreshold').value || 80;
    const q = (App.table === table)
      ? { filters: App.filters.filter((f) => f.field), match: $('filterMatch').value } : {};
    $('cKpis').replaceChildren(UI.skeleton('kpi', 3));
    $('cFields').replaceChildren(UI.skeleton('rows', 8));
    $('cRecords').replaceChildren(UI.skeleton('table', 6));
    $('cGroups').replaceChildren(UI.skeleton('rows', 4));
    // Динамику грузим отдельно и не ждём: она не влияет на основной срез,
    // а вешать её на общий await — значит замедлить весь экран.
    App.loadCompletenessHistory(table);
    try {
      const [f, rec] = await Promise.all([
        api.get('completeness_fields', { table, q }, { timeout: 120000 }),
        api.get('completeness_records', { table, threshold, q }, { timeout: 120000 }),
      ]);

      const pct = f.overall ? f.overall.pct : null;
      $('cKpis').replaceChildren(
        el('div', { class: 'kpi' },
          el('div', { class: 'label' }, 'Взвешенная заполненность'),
          el('div', { class: 'value' }, pct === null ? '—' : fmtNum(pct, 1) + '%'),
          el('div', { class: 'delta ' + (pct >= 90 ? 'up' : pct >= 70 ? 'flat' : 'down') },
            pct >= 90 ? 'хорошо' : pct >= 70 ? 'приемлемо' : 'низко')),
        el('div', { class: 'kpi' },
          el('div', { class: 'label' }, 'Записей в таблице'),
          el('div', { class: 'value' }, NUM.format(rec.total))),
        el('div', { class: 'kpi' },
          el('div', { class: 'label' }, `Проблемных (< ${threshold}%)`),
          el('div', { class: 'value' }, NUM.format(rec.below)),
          el('div', { class: 'delta ' + (rec.below ? 'down' : 'up') },
            rec.total ? (100 * rec.below / rec.total).toFixed(1) + '% от всех записей' : '')));

      $('badgeComp').textContent = rec.below || '';

      const worst = [...asList(f.fields)].sort((a, b) => a.fill_rate - b.fill_rate);
      $('cFields').replaceChildren(barList(worst.map((c) => ({
        label: (c.label || c.field) + (c.kind === 'required' ? ' *' : ''),
        value: c.fill_rate, digits: 1,
        tone: c.fill_rate < 50 ? 'crit' : c.fill_rate < 90 ? 'warn' : 'ok',
      }))));

      if (asList(rec.records).length) {
        const pctClass = (p) =>
          p < 50 ? 'num pct-bad' : p < threshold ? 'num pct-warn' : 'num pct-soft';
        const rows = rec.records.map((r) => ({
          _cls: 'row-click', _id: r.id,
          запись: short(r.name ?? r.id, 34), id: r.id, pct: r.pct,
          missing: (asList(r.missing_labels).length ? r.missing_labels : asList(r.missing)),
        }));
        const yellowCount = (rec.incomplete ?? rec.records.length) - rec.below;
        $('cRecords').replaceChildren(
          el('div', { class: 'tiny muted', style: 'margin-bottom:8px' },
            `Показаны ${NUM.format(rec.records.length)} из ${NUM.format(rec.incomplete ?? rec.records.length)} записей с пропусками ` +
            `— включая ${NUM.format(rec.below)} ниже ${threshold}% и ${NUM.format(yellowCount)} «жёлтых» (${threshold}–99%). ` +
            'Самые пустые первыми. Клик — карточка записи.'),
          el('div', { class: 'table-wrap', style: 'max-height:430px' }, (() => {
            const t = el('table');
            t.appendChild(el('thead', {}, el('tr', {},
              ['запись', '%', 'не хватает полей'].map((h) => el('th', {}, h)))));
            t.appendChild(el('tbody', {}, rows.map((r) => el('tr', {
              class: 'row-click', tabindex: '0', title: 'открыть карточку записи',
              onclick: () => { App.switchTable(table).then(() => App.openRecord(r._id)); },
              onkeydown: (e) => { if (e.key === 'Enter') App.switchTable(table).then(() => App.openRecord(r._id)); },
            },
              el('td', {}, el('b', {}, r.запись), el('span', { class: 'muted tiny' }, ` · id ${r.id}`)),
              el('td', { class: pctClass(r.pct) }, fmtNum(r.pct, 1)),
              el('td', { class: 'wrap-cell' },
                r.missing.map((m) => el('span', { class: 'chip miss' }, m)))))));
            return t;
          })()));
      } else {
        $('cRecords').replaceChildren(UI.empty({ icon: '✅',
          text: `Все записи заполнены не хуже ${threshold}% — отлично.` }));
      }

      const gf = $('cGroupField');
      gf.innerHTML = '';
      const cols = (await api.get('columns', { table })).columns;
      cols.forEach((c) => gf.appendChild(el('option', { value: c.name }, c.label || c.name)));
      const defGroup = cols.find((c) => /housing_complex|developer|group|district/i.test(c.name))?.name
        || cols[1]?.name || (cols[0] || {}).name;
      gf.value = defGroup;
      await App.loadCompletenessGroups();
    } catch (e) {
      $('cFields').replaceChildren(UI.errorBox(e, () => App.loadCompleteness()));
      toast(e.message, true);
    }
  },

  async loadCompletenessGroups() {
    const table = $('cTable').value;
    const groupField = $('cGroupField').value;
    if (!table || !groupField) return;
    await UI.load($('cGroups'), async () => {
      const q = (App.table === table)
        ? { filters: App.filters.filter((f) => f.field), match: $('filterMatch').value } : {};
      const r = await api.get('completeness_groups', { table, group_field: groupField, q },
        { timeout: 120000 });
      if (!asList(r.groups).length) {
        return UI.empty({ icon: '🧩', text: 'Групп меньше трёх записей — сравнивать нечего.' });
      }
      const rows = r.groups.map((g) => ({
        группа: g.group ?? '(пусто)', записей: g.records,
        'средняя заполненность, %': g.avg_pct, 'хуже 80%': g.below_80,
        'чаще всего пустые поля': asList(g.worst_fields)
          .map((f) => {
            const info = (App.columns || []).find((x) => x.name === f);
            return (info && info.label) || f;
          }).join(', '),
      }));
      return [
        barList(r.groups.slice(0, 25).map((g) => ({
          label: g.group ?? '(пусто)', value: g.avg_pct, digits: 1,
          tone: g.avg_pct < 50 ? 'crit' : g.avg_pct < 90 ? 'warn' : 'ok',
        }))),
        el('div', { style: 'height:12px' }),
        renderTable(Object.keys(rows[0]), rows),
      ];
    }, { kind: 'chart', rows: 5 }).catch(() => null);
  },

  async loadCompletenessHistory(table) {
    const box = $('cHistory');
    if (!box || !table) return;
    await UI.load(box, async () => {
      const r = await api.get('completeness_history', { table, limit: 30, runs: 10 });
      const points = asList(r.points);
      const trend = asObj(r.trend).trend;
      const out = [];
      if (r.reason) {
        // Сбой чтения и честная пустота («запусков не было», «источник не
        // найден») — разные беды: первую нельзя прятать под «всё пусто», а
        // вторую нельзя выкрикивать как «не удалось прочитать».
        if (r.reason_kind === 'empty') {
          out.push(el('div', { class: 'tiny muted' }, r.reason));
        } else {
          out.push(el('div', { class: 'tiny warn' },
            'Историю заполненности не удалось прочитать: ' + r.reason));
        }
      }
      if (points.length >= 2) {
        out.push(lineChart('заполненность, %',
          points.map((p) => `#${p.run_id} ${short(p.ts || '', 16)}`),
          [{ name: 'заполненность, %', values: points.map((p) => p.overall_pct) }]));
        const last = points[points.length - 1], prev = points[points.length - 2];
        if (last.overall_pct !== null && last.overall_pct !== undefined &&
            prev.overall_pct !== null && prev.overall_pct !== undefined) {
          const d = last.overall_pct - prev.overall_pct;
          out.push(el('div', { class: 'tiny ' + (d < -1 ? 'warn' : d > 1 ? 'ok' : 'muted') },
            `С прошлого запуска: ${d >= 0 ? '+' : ''}${fmtNum(d, 1)} п.п. ` +
            `(прошлый профиль — #${prev.run_id}, текущий — #${last.run_id})`));
        }
      } else if (points.length === 1) {
        out.push(el('div', { class: 'tiny muted' },
          `Точка одна (#${points[0].run_id}, ${fmtNum(points[0].overall_pct, 1)}%). ` +
          'Для тренда нужен хотя бы второй сбор.'));
      } else if (!r.reason) {
        out.push(el('div', { class: 'tiny muted' },
          'Запусков с историей ещё не было — ряд начнёт наполняться со следующего сбора.'));
      }
      if (asList(trend).length) {
        out.push(el('div', { class: 'tiny muted', style: 'margin-top:10px' },
          `Просевшие поля за #${r.trend.from_run} → #${r.trend.to_run}:`));
        out.push(barList(asList(trend).map((t) => ({
          label: `${t.field} (${fmtNum(t.from, 0)}→${fmtNum(t.to, 0)}%)`,
          value: t.to, digits: 1, tone: t.to < 50 ? 'crit' : 'warn',
        }))));
      }
      return out;
    }, { kind: 'chart', rows: 4 }).catch(() => null);
  },

  /* ── сквозные проверки ────────────────────────────────────────────────── */
  async loadChecks() {
    await UI.load($('checksVerdict'), async () => {
      const r = await api.get('crosschecks', {}, { timeout: 120000 });
      const [state, text] = asList(r.verdict);
      const pill = { critical: 'crit', warning: 'warn', ok: 'ok' }[state] || 'info';
      const counts = asObj(r.counts);
      $('badgeChecks').textContent = counts.critical || '';
      return el('div', { class: 'card' },
        el('div', { class: 'row tight' },
          el('span', { class: 'pill ' + pill },
            state === 'ok' ? 'всё сходится' : state === 'warning' ? 'есть замечания' : 'есть поломки'),
          el('span', {}, text)),
        el('div', { class: 'row tight', style: 'margin-top:10px' },
          el('span', { class: 'pill crit' }, `критично: ${counts.critical}`),
          el('span', { class: 'pill warn' }, `предупреждений: ${counts.warning}`),
          el('span', { class: 'pill info' }, `справочно: ${counts.info}`)));
    }, { kind: 'rows', rows: 2 }).catch(() => null);

    await UI.load($('checksList'), async () => {
      const r = await api.get('crosschecks', {}, { timeout: 120000 });
      const bySeverity = { critical: 'crit', warning: 'warn', info: 'info' };
      const issues = asList(r.issues);
      const nodes = issues.map((i) => el('div', {
        style: 'padding:10px 0;border-bottom:1px solid var(--line)',
      },
        el('div', { class: 'row tight' },
          el('span', { class: 'pill ' + (bySeverity[i.level] || 'info') },
            i.level === 'critical' ? 'критично' : i.level === 'warning' ? 'внимание' : 'инфо'),
          i.area ? el('span', { class: 'pill info' }, i.area) : null,
          el('b', {}, i.title || '')),
        i.detail ? el('div', { class: 'tiny muted', style: 'margin-top:4px' }, i.detail) : null,
        i.advice ? el('div', { class: 'tiny advice', style: 'margin-top:6px' }, '→ ' + i.advice) : null));
      if (!nodes.length) nodes.push(UI.empty({ icon: '✅', text: 'Замечаний нет.' }));
      return el('div', { class: 'card' }, el('h3', {}, 'Результаты'), ...nodes);
    }, { kind: 'rows', rows: 4 }).catch(() => null);

    await UI.load($('checksRelations'), async () => {
      const r = await api.get('crosschecks', {}, { timeout: 120000 });
      if (!asList(r.relations).length) {
        return el('div', { class: 'tiny muted' }, 'Связей между таблицами не найдено.');
      }
      return r.relations.map((rel) => el('div', { class: 'row tight', style: 'padding:4px 0' },
        el('span', { class: 'mono' }, `${rel.child}.${rel.child_field}`),
        el('span', { class: 'muted' }, '→'),
        el('span', { class: 'mono' }, `${rel.parent}.${rel.parent_field}`),
        el('span', { class: 'pill info' }, rel.source)));
    }, { kind: 'rows', rows: 2 }).catch(() => null);
  },

  /* ── изменения ────────────────────────────────────────────────────────── */
  async loadChanges() {
    await UI.load($('changesBox'), async () => {
      try {
        const res = await api.get('query', { table: 'comparison_vs_previous', q: { page_size: 500 } },
          { timeout: 90000 });
        App.changes = res.rows;
        App.renderChanges();
        return null;
      } catch (e) {
        return el('div', { class: 'card' }, UI.empty({ icon: '🔄',
          text: 'Таблица сравнения появится после второго запуска сбора.' }));
      }
    }, { kind: 'table', rows: 6 }).catch(() => null);
  },

  renderChanges() {
    if (!App.changes) return;
    const q = $('changeSearch').value.toLowerCase();
    const kind = $('changeKind').value;
    const rows = App.changes.filter((r) => {
      const cat = String(r['Категория'] ?? '');
      if (kind && !cat.includes(kind)) return false;
      if (!q) return true;
      return Object.values(r).some((v) => String(v ?? '').toLowerCase().includes(q));
    });
    const cols = Object.keys(App.changes[0] || {}).filter((c) => !c.startsWith('_'));
    $('changesBox').replaceChildren(el('div', { class: 'card' },
      el('h3', {}, `Показано ${rows.length} из ${App.changes.length}`),
      rows.length ? renderTable(cols, rows)
        : UI.empty({ icon: '🔍', text: 'Ничего не подходит под фильтр.' })));
  },

  /* ── мои правки ───────────────────────────────────────────────────────── */
  async loadEdits() {
    await UI.load($('editsBox'), async () => {
      const r = await api.get('edits', {}, { timeout: 60000 });
      if (!asList(r.items).length) {
        return el('div', { class: 'card' }, UI.empty({ icon: '✏️',
          text: 'Правок пока нет. Откройте «Данные» и измените ячейку двойным кликом.',
          actionLabel: 'К таблице', onAction: () => Router.go('data') }));
      }
      const table = el('table');
      table.appendChild(el('thead', {}, el('tr', {},
        ['таблица', 'запись', 'поле', 'было', 'стало', 'когда', ''].map((h) => el('th', {}, h)))));
      table.appendChild(el('tbody', {}, r.items.map((e) => el('tr', {},
        el('td', {}, e.source),
        el('td', {}, el('a', { href: Router.href('data', e.source), class: 'link',
          onclick: (ev) => { ev.preventDefault(); Router.go('data', e.source); App.switchTable(e.source).then(() => App.openRecord(e.record_id)); } }, e.record_id)),
        el('td', {}, e.field),
        el('td', { class: 'muted' }, short(e.old_value, 30)),
        el('td', {}, short(e.new_value, 30)),
        el('td', { class: 'muted tiny' }, fmtTime(e.ts)),
        el('td', {}, el('button', {
          class: 'sm ghost', type: 'button', title: 'отменить правку',
          onclick: async () => { await api.post('edit_revert', { edit_id: e.id }); toast('Правка отменена'); App.loadEdits(); App.loadMeta(); },
        }, '↺'))))));
      return el('div', { class: 'card' },
        el('h3', {}, `Активных правок: ${r.items.length}`), el('div', { class: 'table-wrap' }, table));
    }, { kind: 'table', rows: 6 }).catch(() => null);
  },

  /* ── запуски (Сбор) ───────────────────────────────────────────────────── */
  async openCollect() {
    App.initCollect();
    await App.loadRunsHistory();
  },

  initCollect() {
    const t = asObj(App.meta && App.meta.token);
    const cls = { ok: 'ok', soon: 'warn', expired: 'crit', missing: 'crit' }[t.state] || 'info';
    $('tokenPill').replaceChildren(el('span', { class: 'pill ' + cls }, t.text || '—'));
    App.renderStreamState();
    App.pollRun();
  },

  async saveToken() {
    const token = $('tokenInput').value.trim();
    if (!token) { toast('Вставьте токен', true); return; }
    try {
      await api.post('token', { token });
      $('tokenInput').value = '';
      toast('Токен сохранён в .env');
      await App.loadMeta(); App.initCollect();
    } catch (e) { toast(e.message, true); }
  },

  async startRun(body = {}) {
    const only = asList(body.only).length ? body.only
      : [...$('runOnly').selectedOptions].map((o) => o.value);
    try {
      const r = await api.softPost('run_start', {
        only,
        excel: body.only ? false : $('runExcel').checked,
        no_anomalies: body.only ? false : $('runNoAnom').checked,
        concurrency: body.only ? null : ($('runConc').value || null),
      }, { timeout: 60000 });
      if (!r.ok) { toast(r.error || 'Не удалось запустить сбор', true); return; }
      App.runSince = 0;
      $('runLog').textContent = '';
      toast('Сбор запущен');
      Router.go('collect');
      App.pollRun();
    } catch (e) { toast(e.message, true); }
  },

  async stopRun() {
    try { await api.post('run_stop'); toast('Остановка запрошена'); }
    catch (e) { toast(e.message, true); }
  },

  async pollRun() {
    clearTimeout(App.runTimer);
    /* при живом SSE-канале крутим реже: лента событий и так подсвечивается */
    const period = App.stream.connected ? 2500 : 900;
    try {
      const s = await api.get('run', { since: App.runSince }, { timeout: 30000 });
      App.appendRunLog(asList(s.lines));
      if (asList(s.lines).length) App.runSince = s.next;
      $('btnRun').disabled = !!s.running;
      $('btnStop').disabled = !s.running;
      $('runState').textContent = s.running
        ? `идёт с ${fmtTime(s.started_at)}`
        : (s.finished_at ? `завершено в ${fmtTime(s.finished_at)} (код ${s.exit_code})` : '');
      if (s.running) App.runTimer = setTimeout(() => App.pollRun(), period);
      else if (s.finished_at) { await App.loadMeta(); App.loadRunsHistory(); }
    } catch (e) {
      $('runState').textContent = 'нет связи с сервером — повторяю';
      App.runTimer = setTimeout(() => App.pollRun(), 4000);
    }
  },

  appendRunLog(lines) {
    if (!lines.length) return;
    const log = $('runLog');
    if (!log) return;
    const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
    if (log.textContent === 'Сбор ещё не запускался.') log.textContent = '';
    log.textContent += (log.textContent ? '\n' : '') + lines.map((l) => l.text).join('\n');
    if (atBottom) log.scrollTop = log.scrollHeight;
  },

  async loadRunsHistory() {
    await UI.load($('runsBox'), async () => {
      const r = await api.get('runs', {}, { timeout: 60000 });
      const runs = asList(r.runs);
      if (r.reason) {
        return UI.empty({ icon: '⚠️',
          text: 'Историю запусков не удалось прочитать: ' + r.reason });
      }
      if (!runs.length) {
        return UI.empty({ icon: '📡', text: 'Запусков ещё не было.' });
      }
      return renderTable(['№', 'начат', 'записей', 'ЖК', 'полнота, %', 'изменений', 'сек', 'код'],
        runs.slice(-30).reverse().map((r) => ({
          '№': r.run_id, 'начат': fmtTime(r.started_at).slice(5, 16), 'записей': r.apartments_count,
          'ЖК': r.hc_count, 'полнота, %': r.coverage_pct, 'изменений': r.changes_total,
          'сек': r.duration_sec, 'код': r.exit_code ?? 0,
        })), { classes: {} });
    }, { kind: 'table', rows: 5 }).catch(() => null);
  },

  /* ── SSE: живой канал (/api/stream). Сервер шлёт feed:update, mail:new,
        task:status_changed; события сбора (run:line/run:state) появятся,
        когда бэкенд начнёт их публиковать — слушатели уже готовы. ────────── */
  connectStream() {
    if (!('EventSource' in window) || App.stream.es) return;
    let es;
    try { es = new EventSource('/api/stream'); }
    catch (e) { App.renderStreamState('off'); return; }
    App.stream.es = es;
    es.onopen = () => { App.stream.connected = true; App.stream.tries = 0; App.renderStreamState(); };
    es.onerror = () => {
      App.stream.connected = false;
      App.stream.tries += 1;
      App.renderStreamState('err');
      if (App.stream.tries > 6 && es) { es.close(); App.stream.es = null; App.renderStreamState('off'); }
    };
    ['feed:update', 'mail:new', 'mail:connected', 'task:status_changed',
      'run:line', 'run:state',
      'scan:start', 'scan:source', 'scan:done', 'scan:stopped',
      'scan:error'].forEach((type) =>
      es.addEventListener(type, (ev) => App.onStreamEvent(type, ev)));
    es.onmessage = (ev) => App.onStreamEvent('message', ev);
  },

  onStreamEvent(type, ev) {
    let payload = {};
    try { payload = JSON.parse(ev.data || '{}'); } catch (e) { return; }
    const data = asObj(payload.data);
    if (ev.lastEventId) App.stream.lastId = ev.lastEventId;
    if (type === 'feed:update') {
      const changes = asList(data.changes);
      const removed = asList(data.removed);
      const unreadable = asList(data.unreadable);
      changes.forEach((c) => App.appendRunLog([{
        text: `📡 лента: ${c.source} — ${c.before} → ${c.after} (Δ ${c.delta > 0 ? '+' : ''}${c.delta})`,
      }]));
      // «изменений нет» и «мы ничего не проверили» — разные вещи: молча
      // проглотить пропажу или сбой чтения нельзя.
      removed.forEach((s) => App.appendRunLog([{
        text: `⚠️ лента: источник «${s}» больше не отслеживается — его убрали из списка.`,
      }]));
      unreadable.forEach((s) => App.appendRunLog([{
        text: `⚠️ лента: ${s} — число записей не проверено, изменение могло пройти незамеченным.`,
      }]));
      if (changes.length) {
        $('feedPill')?.replaceChildren(el('span', { class: 'pill ok' },
          `лента: ${changes.map((c) => c.source).join(', ').slice(0, 60)}`));
      } else if (removed.length || unreadable.length) {
        const what = removed.length ? 'источник пропал' : 'не удалось прочитать';
        $('feedPill')?.replaceChildren(el('span', { class: 'pill warn' },
          `лента: ${what} (${(removed[0] || unreadable[0] || '').slice(0, 40)})`));
      }
    } else if (type === 'run:line') {
      App.appendRunLog([{ text: String(data.text ?? '') }]);
    } else if (type.startsWith('scan:')) {
      /* Потоковый сканер источников: события приходят сюда, а раздел
         «Сканер источников» рисует по ним карточки. Если раздел не открыт,
         события всё равно не теряются — он подхватит их опросом. */
      if (window.SourceScan) SourceScan.onStream(type, data);
    } else if (type === 'run:state') {
      $('runState').textContent = data.running ? `идёт (SSE)` : (data.finished_at ? `завершено (SSE)` : '');
      if (!data.running) { App.loadMeta(); }
    }
  },

  renderStreamState(force) {
    const pill = $('livePill');
    if (!pill) return;
    const state = force || (App.stream.connected ? 'on' : 'off');
    const map = {
      on: ['ok', 'живой канал (SSE)'],
      off: ['info', 'опрос каждые 0,9 с'],
      err: ['warn', 'SSE переподключается'],
    };
    const [cls, text] = map[state] || map.off;
    pill.replaceChildren(el('span', { class: 'pill ' + cls }, text));
    pill.title = state === 'on'
      ? 'Соединение с /api/stream открыто: лента изменений источников приходит сама.'
      : 'Живого канала нет — журнал сбора опрашивается по таймеру.';
  },

  /* ── источники ────────────────────────────────────────────────────────── */
  async openWizard(parts) {
    if (parts[0] === 'edit') {
      await Wizard.editFile(decodeURIComponent(parts[1] || ''));
      return;
    }
    Wizard.boot(parts[0]);
  },

  async openSources() {
    Wizard.stopPolling();
    Wizard.setListVisible(true);
    await App.loadSources();
  },

  async loadSources() {
    await UI.load($('sourceList'), async () => {
      const r = await api.get('sources', {}, { timeout: 60000 });
      const items = asList(r.items);
      if (!items.length) {
        return UI.empty({
          icon: '🔌',
          title: 'Источников нет',
          text: r.hint || 'Ни одного *.json в папках источников.',
          actionLabel: 'Открыть мастер источника',
          onAction: () => Wizard.openNew(),
          hint: `Redcat: ${r.dir || '—'} · внешние: ${r.dir_ext || '—'}`,
        });
      }
      return items.map((s) => el('div', {
        style: 'padding:9px 0;border-bottom:1px solid var(--line)',
      },
        el('div', { class: 'row tight' },
          el('b', {}, s.title || s.key),
          el('span', { class: 'pill info' }, s.key),
          s.external ? el('span', { class: 'pill warn' }, 'внешний') : null,
          s.has_cross_check ? el('span', { class: 'pill ok' }, 'сверка настроена') : null,
          el('div', { class: 'spacer' }),
          el('a', { class: 'sm', href: Router.href('wizard', 'edit', s.file) }, 'Править'),
          el('button', { class: 'sm', type: 'button', onclick: () => App.runOne(s.key) }, '▶ Собрать только его'),
          el('button', {
            class: 'sm danger', type: 'button',
            onclick: () => App.deleteSource(s.file),
          }, 'Удалить')),
        el('div', { class: 'tiny muted mono' }, short(s.url, 130))));
    }, { kind: 'table', rows: 5 }).catch(() => null);
  },

  async deleteSource(file) {
    const ok = await UI.confirm(
      `Удалить файл источника ${file}? Данные, собранные по нему, останутся в базе.`,
      { title: 'Удаление источника', confirmLabel: 'Удалить', danger: true });
    if (!ok) return;
    try {
      await api.post('source_delete', { file });
      toast('Удалено');
      App.loadSources(); App.loadMeta();
    } catch (e) { toast(e.message, true); }
  },

  async runOne(key) {
    Router.go('collect');
    await App.startRun({ only: [key] });
  },

  onCsvFilePicked(file) {
    App.csvUpload.file = file || null;
    if (file && !$('csvTableName').value) {
      const guess = file.name.replace(/\.csv$/i, '')
        .replace(/[^0-9A-Za-zА-Яа-яЁё_]+/g, '_').replace(/^_+|_+$/g, '');
      $('csvTableName').value = guess || 'csv_table';
    }
    $('csvUploadBtn').disabled = !file;
  },

  /* Простой, но не наивный разбор CSV: понимает кавычки, экранированные
     "" внутри поля и запятую/точку-с-запятой внутри кавычек — иначе
     адрес или описание с запятой внутри поломали бы все колонки после
     себя. Разделитель (, или ;) определяется автоматически по заголовку —
     Excel в русской локали часто экспортирует через ;. */
  parseCsv(text) {
    if (text.charCodeAt(0) === 0xFEFF) text = text.slice(1); // BOM из Excel
    const headEnd = text.indexOf('\n');
    const head = text.slice(0, headEnd > -1 ? headEnd : 200);
    const commas = (head.match(/,/g) || []).length;
    const semis = (head.match(/;/g) || []).length;
    const delim = semis > commas ? ';' : ',';

    const rows = [];
    let row = [], field = '', inQuotes = false;
    const pushField = () => { row.push(field); field = ''; };
    const pushRow = () => { pushField(); rows.push(row); row = []; };
    for (let i = 0; i < text.length; i++) {
      const c = text[i];
      if (inQuotes) {
        if (c === '"') {
          if (text[i + 1] === '"') { field += '"'; i++; } else { inQuotes = false; }
        } else field += c;
        continue;
      }
      if (c === '"') { inQuotes = true; continue; }
      if (c === delim) { pushField(); continue; }
      if (c === '\r') continue;
      if (c === '\n') { pushRow(); continue; }
      field += c;
    }
    if (field !== '' || row.length) pushRow();
    while (rows.length && rows[rows.length - 1].every((v) => v === '')) rows.pop();
    return rows;
  },

  async uploadCsv() {
    const file = App.csvUpload.file;
    const table = ($('csvTableName').value || '').trim();
    if (!file) { toast('Выберите файл', true); return; }
    if (!table) { toast('Укажите имя таблицы', true); return; }
    const mode = $('csvMode').value;
    const btn = $('csvUploadBtn');
    const progress = $('csvUploadProgress');
    const fill = $('csvUploadProgressBar');
    const text2 = $('csvUploadProgressText');
    btn.disabled = true;
    progress.hidden = false;
    fill.style.width = '0%';
    text2.textContent = 'читаю файл…';
    try {
      const text = await file.text();
      const rows = App.parseCsv(text);
      if (rows.length < 2) throw new Error('В файле нет данных (нужен заголовок и хотя бы одна строка)');
      const header = rows[0].map((h) => h.trim());
      const dataRows = rows.slice(1);
      const BATCH = 1000;
      const total = Math.max(1, Math.ceil(dataRows.length / BATCH));
      let insertedSoFar = 0;
      let last = null;
      for (let seq = 0; seq < total; seq++) {
        const chunk = dataRows.slice(seq * BATCH, (seq + 1) * BATCH);
        const body = { table, mode, seq, total, rows: chunk };
        if (seq === 0) body.columns = header;
        const r = await api.post('upload_csv', body, { timeout: 120000 });
        insertedSoFar = r.inserted_so_far;
        last = r;
        fill.style.width = Math.round(((seq + 1) / total) * 100) + '%';
        text2.textContent = `пачка ${seq + 1} из ${total} — загружено строк: ${insertedSoFar}`;
      }
      // «Готово» без оговорки возможен только когда загружено что-то и ни
      // одно значение не потерялось при приведении типов.
      const lost = last && Number(last.null_cells) > 0 ? last.null_cells : 0;
      const lostCols = last && last.null_columns
        ? Object.keys(last.null_columns).slice(0, 3).join(', ') : '';
      if (last && last.empty) {
        toast(`Внимание: таблица «${table}» создана ПУСТОЙ — строк данных в файле не было`, true);
        text2.textContent = 'Таблица создана пустой: строк данных не было.';
      } else if (lost) {
        toast(`Загружено ${insertedSoFar} строк, но ${lost} значений стали пустыми`
          + (lostCols ? ` (колонки: ${lostCols})` : ''), true);
        text2.textContent = `Готово с потерями: пустых значений после приведения типов — ${lost}.`;
      } else {
        toast(`Готово: «${table}», строк ${insertedSoFar}`);
      }
      $('csvFile').value = '';
      App.csvUpload.file = null;
      await App.loadMeta();
      App.loadSources();
    } catch (e) {
      toast('Ошибка загрузки CSV: ' + e.message, true);
      text2.textContent = 'Ошибка: ' + e.message;
    } finally {
      btn.disabled = !App.csvUpload.file;
    }
  },

  /* ── внешние данные ───────────────────────────────────────────────────── */
  async openExternal(arg) {
    await App.initExternal(arg);
  },

  initExternal(prefer) {
    const list = asList(App.meta && App.meta.external_tables)
      .filter((t) => t.name !== 'comparison_vs_previous');
    const sel = $('extTable');
    sel.innerHTML = '';
    if (!list.length) {
      $('extEmpty').hidden = false;
      $('extContent').hidden = true;
      $('extEmpty').replaceChildren(el('div', { class: 'card' }, UI.empty({
        icon: '📦',
        title: 'Внешних источников пока нет',
        text: 'Создайте источник мастером (шаг «Спека» → включить «внешний») или загрузите CSV на вкладке «Источники». Потом запустите сбор.',
        actionLabel: 'Открыть мастер источника',
        onAction: () => { Wizard.openNew(); Router.go('wizard'); },
      })));
      return;
    }
    $('extEmpty').hidden = true;
    $('extContent').hidden = false;
    list.forEach((t) => sel.appendChild(
      el('option', { value: t.name }, `${t.title || t.name} (${NUM.format(t.rows)})`)));
    const keep = (prefer && list.some((t) => t.name === prefer)) ? prefer
      : (App.extTable && list.some((t) => t.name === App.extTable) ? App.extTable : list[0].name);
    sel.value = keep;
    App.switchExternal(keep);
    Router.set('external', keep);
  },

  async switchExternal(table) {
    if (!table) return;
    App.extTable = table;
    App.crossCheck = null;
    $('extTable').value = table;
    $('extCrossCheck').replaceChildren(el('div', { class: 'tiny muted' },
      'Нажмите «Сверить с Redcat», чтобы построить отчёт.'));
    try {
      const info = await api.get('columns', { table }, { timeout: 60000 });
      App.extColumns = info.columns;
      const cols = info.columns.map((c) => c.name);
      const labelOf = (name) => {
        const info2 = (App.extColumns || []).find((x) => x.name === name);
        return (info2 && info2.label) || name;
      };

      const res = await api.get('query', { table, q: { page: 1, page_size: 100 } }, { timeout: 90000 });
      const thead = $('extTableEl').querySelector('thead');
      const tbody = $('extTableEl').querySelector('tbody');
      thead.replaceChildren(el('tr', {}, cols.map((c) => el('th', {}, labelOf(c)))));
      tbody.replaceChildren(...asList(res.rows).map((row) => el('tr', {},
        cols.map((c) => {
          const v = row[c];
          return el('td', {
            class: typeof v === 'number' ? 'num' : '',
            title: String(v ?? ''),
          }, typeof v === 'number' ? fmtNum(v, Number.isInteger(v) ? 0 : 2) : short(v));
        }))));
      $('extCount').textContent = `${NUM.format(res.total)} строк`;
      $('extPager').replaceChildren(
        el('span', {}, `стр. ${res.page} из ${res.pages}`),
        el('span', { class: 'muted' }, `показано ${asList(res.rows).length} из ${NUM.format(res.total)}`));

      await UI.load($('extProfile'), async () => {
        const prof = await api.get('profile', { table }, { timeout: 90000 });
        return renderTable(['колонка', 'заполнено, %', 'уникальных'],
          asList(prof.columns).map((c) => ({
            колонка: c.label || c.field, 'заполнено, %': c.fill_rate, уникальных: c.unique,
          })));
      }, { kind: 'table', rows: 4 }).catch(() => null);
    } catch (e) {
      $('extCount').textContent = '';
      $('extTableEl').querySelector('tbody').replaceChildren(
        el('tr', {}, el('td', { colspan: '1' }, UI.errorBox(e, () => App.switchExternal(table)))));
      toast(e.message, true);
    }
  },

  /* ── сверка с Redcat ──────────────────────────────────────────────────── */
  async runCrossCheck() {
    const table = App.extTable;
    if (!table) { toast('Не выбрана внешняя таблица', true); return; }
    await UI.load($('extCrossCheck'), async () => {
      const r = await api.get('cross_check', { source: table }, { timeout: 180000 });
      App.crossCheck = r;
      return App._renderCrossCheck(r);
    }, { kind: 'table', rows: 5 }).catch(() => null);
  },

  _renderCrossCheck(r) {
    const s = asObj(r.summary);
    const head = el('div', { class: 'row tight', style: 'margin-bottom:11px;flex-wrap:wrap' },
      el('span', { class: 'pill crit' }, `смотреть руками: ${s.critical}`),
      el('span', { class: 'pill warn' }, `внимание: ${s.warn}`),
      el('span', { class: 'pill ok' }, `сходится: ${s.ok}`),
      s.insufficient ? el('span', { class: 'pill info' }, `мало данных: ${s.insufficient}`) : null,
      s.left_only ? el('span', { class: 'pill info' }, `только слева: ${s.left_only}`) : null,
      s.right_only ? el('span', { class: 'pill info' }, `только справа: ${s.right_only}`) : null,
      el('div', { class: 'spacer' }),
      el('button', { class: 'sm', type: 'button', onclick: () => App.exportCrossCheck('csv') }, '⬇ CSV'),
      el('button', { class: 'sm', type: 'button', onclick: () => App.exportCrossCheck('json') }, '⬇ JSON'));

    const lLabel = r.left_label || r.source || 'внешний';
    const rLabel = r.right_label || r.with_table || 'внутренний';
    const lTag = r.left_external ? 'внешний' : 'внутренний';
    const rTag = r.right_external ? 'внешний' : 'внутренний';
    const thresholds = asObj(r.thresholds);
    const meta = el('div', { class: 'tiny muted', style: 'margin-bottom:11px' },
      `Сопоставление: «${r.on_left}» (${lLabel}, ${lTag}) ↔ «${r.on_right}» (${rLabel}, ${rTag}), ` +
      `агрегация: ${r.agg}, ` +
      `порог: до ${thresholds.ok}% — сходится, до ${thresholds.warn}% — внимание, ` +
      'выше — смотреть руками. ' +
      (r.normalize_key ? 'Ключи нормализуются.' : 'Ключи сравниваются как есть.') +
      (r.filter_right ? ` Фильтр справа: ${r.filter_right.field} ${r.filter_right.op} ${r.filter_right.value}.` : ''));

    const blocks = [head, meta];
    const metrics = asObj(r.metrics);
    const itemsByClass = asObj(r.items_by_class);

    const renderItems = (cls, items, clsLabel) => {
      if (!items.length) return null;
      const metricKeys = Object.keys(metrics);
      const cols = ['название', 'строк слева', 'строк справа'];
      for (const m of metricKeys) {
        cols.push(`левая: ${m}`);
        cols.push(`правая: ${metrics[m]}`);
        cols.push('Δ%');
      }
      const rows = items.map((it) => {
        const row = {
          'название': it.display,
          'строк слева': it.left_rows,
          'строк справа': it.right_rows,
        };
        for (const m of metricKeys) {
          const mm = asObj(it.metrics);
          const cell = asObj(mm[m]);
          row[`левая: ${m}`] = cell.left;
          row[`правая: ${metrics[m]}`] = cell.right;
          row['Δ%'] = cell.diff_pct;
        }
        return row;
      });
      return el('div', { style: 'margin-bottom:14px' },
        el('div', { class: 'row tight', style: 'margin-bottom:6px' },
          el('span', { class: 'pill ' + cls }, clsLabel),
          el('span', { class: 'muted tiny' }, `${items.length} шт.`)),
        el('div', { class: 'table-wrap', style: 'max-height:380px' },
          renderTable(cols, rows, { max: 60 })));
    };

    const blocksAdd = [
      renderItems('crit', asList(itemsByClass.critical), 'Δ ≥ ' + thresholds.warn + '%'),
      renderItems('warn', asList(itemsByClass.warn), 'Δ ' + thresholds.ok + '–' + thresholds.warn + '%'),
      renderItems('info', asList(itemsByClass.insufficient), 'меньше ' + r.min_group_size + ' строк'),
      renderItems('info', asList(itemsByClass.left_only), 'есть у источника, нет у соседа'),
      renderItems('info', asList(itemsByClass.right_only), 'есть у соседа, нет у источника'),
    ].filter(Boolean);

    if (!blocksAdd.length) {
      blocks.push(el('div', { class: 'card' }, UI.empty({ icon: '⇄',
        text: 'Нечего сравнивать: сопоставленных групп нет. Проверьте ключи on_left/on_right и фильтр filter_right.' })));
    } else {
      blocks.push(...blocksAdd);
    }

    if (asList(itemsByClass.ok).length) {
      const details = el('details', { class: 'rc-details' },
        el('summary', {}, `Сходится (${itemsByClass.ok.length}) — развернуть`));
      details.appendChild(App._renderCrossCheckOkBlock(r));
      blocks.push(details);
    }
    return el('div', {}, ...blocks);
  },

  _renderCrossCheckOkBlock(r) {
    const metrics = asObj(r.metrics);
    const metricKeys = Object.keys(metrics);
    const cols = ['название', 'строк слева', 'строк справа'];
    for (const m of metricKeys) {
      cols.push(`левая: ${m}`);
      cols.push(`правая: ${metrics[m]}`);
      cols.push('Δ%');
    }
    const rows = asList(asObj(r.items_by_class).ok).map((it) => {
      const row = {
        'название': it.display,
        'строк слева': it.left_rows,
        'строк справа': it.right_rows,
      };
      for (const m of metricKeys) {
        const cell = asObj(asObj(it.metrics)[m]);
        row[`левая: ${m}`] = cell.left;
        row[`правая: ${metrics[m]}`] = cell.right;
        row['Δ%'] = cell.diff_pct;
      }
      return row;
    });
    return el('div', { class: 'table-wrap', style: 'max-height:380px;margin-top:6px' },
      renderTable(cols, rows, { max: 60 }));
  },

  /* ── SQL ──────────────────────────────────────────────────────────────── */
  async initSql() {
    await App.loadSqlDatabases();
    App.loadSqlSchema();
  },

  async loadSqlDatabases() {
    try {
      const r = await api.get('sql_databases', {}, { timeout: 60000 });
      const sel = $('sqlDb');
      const keep = sel.value;
      sel.innerHTML = '';
      asList(r.items).forEach((db) => {
        const mb = (db.size / 1024 / 1024).toFixed(1);
        sel.appendChild(el('option', { value: db.id }, `${db.title} · ${mb} МБ`));
      });
      if (keep && [...sel.options].some((o) => o.value === keep)) sel.value = keep;
    } catch (e) {
      toast('Не удалось получить список баз: ' + e.message, true);
    }
  },

  async loadSqlSchema() {
    const dbId = $('sqlDb').value || 'redcat';
    await UI.load($('sqlSchema'), async () => {
      const r = await api.get('sql_schema', { db: dbId }, { timeout: 60000 });
      const items = asList(r.items);
      if (!items.length) return el('div', { class: 'muted tiny' }, 'в базе нет таблиц');
      const nodes = [];
      for (const t of items) {
        const details = el('details', { class: 'rc-details' },
          el('summary', {}, `${t.name} (${NUM.format(t.rows)})`));
        asList(t.schema).forEach((c) => details.appendChild(el('div', {
          class: 'muted mono schema-col', tabindex: '0',
          title: (c.type || '') + ' — вставить в запрос',
          onclick: () => { $('sqlInput').value += c.name; $('sqlInput').focus(); },
          onkeydown: (e) => { if (e.key === 'Enter') { $('sqlInput').value += c.name; } },
        }, `${c.name} ${c.type || ''}`)));
        nodes.push(details);
      }
      const samples = App.sqlSamplesFor(dbId, items);
      $('sqlSamples').replaceChildren(...samples.map(([label, sql]) =>
        el('button', {
          class: 'sample-link', type: 'button',
          onclick: () => { $('sqlInput').value = sql; $('sqlInput').focus(); },
        }, label)));
      return nodes;
    }, { kind: 'rows', rows: 6 }).catch(() => null);
  },

  sqlSamplesFor(dbId, items) {
    const names = asList(items).map((t) => t.name);
    const byDb = {
      redcat: () => {
        const main = names.includes('apartments') ? 'apartments' : (names[0] || 'apartments');
        return [
          ['Сколько записей по каждой таблице',
           names.slice(0, 8).map((n) =>
             `SELECT '${n}' AS t, COUNT(*) AS n FROM "${n}"`).join('\nUNION ALL\n')],
          ['Топ значений колонки',
           `SELECT *, COUNT(*) AS n FROM "${main}" GROUP BY 1 ORDER BY n DESC LIMIT 20`],
          ['Срез 10 000 или полный сбор?',
           `SELECT run_id, started_at, apartments_count,\n                 CASE WHEN apartments_count >= 40000 THEN 'полный'\n                      WHEN apartments_count < 10500 THEN 'срез 10к'\n                      ELSE 'частичный' END AS verdict\n          FROM runs ORDER BY run_id DESC LIMIT 20`],
        ];
      },
      external: () => [
        ['Все таблицы и размер',
         names.map((n) =>
           `SELECT '${n}' AS t, COUNT(*) AS n FROM "${n}"`).join('\nUNION ALL\n')],
      ],
      studio: () => [
        ['Активные правки по таблицам',
         'SELECT source, COUNT(*) AS n FROM edits WHERE active=1 GROUP BY source ORDER BY n DESC'],
        ['Все правки за последние 50',
         `SELECT id, source, record_id, field, old_value, new_value, ts
          FROM edits WHERE active=1 ORDER BY id DESC LIMIT 50`],
        ['Заметки',
         'SELECT source, record_id, substr(note, 1, 80) AS note, ts FROM notes ORDER BY ts DESC LIMIT 50'],
        ['Теги',
         'SELECT tag, COUNT(*) AS n FROM tags GROUP BY tag ORDER BY n DESC'],
        ['Обращения к API за последние 100',
         `SELECT ts, method, status, ms, substr(url, 1, 80) AS url
          FROM api_audit ORDER BY id DESC LIMIT 100`],
      ],
      stats: () => [
        ['Все запуски: объём и полнота',
         `SELECT run_id, started_at, apartments_count, hc_count,
                 region_total_reported, round(coverage_pct, 1) AS cov,
                 CASE
                   WHEN apartments_count >= 40000 THEN 'полный'
                   WHEN apartments_count < 10500 THEN 'срез 10к'
                   ELSE 'частичный'
                 END AS verdict
          FROM runs ORDER BY run_id`],
        ['Сводка по запускам',
         `SELECT COUNT(*) AS всего,
                 SUM(CASE WHEN apartments_count >= 40000 THEN 1 ELSE 0 END) AS полных,
                 SUM(CASE WHEN apartments_count <  10500 THEN 1 ELSE 0 END) AS срезов_10к,
                 MIN(started_at) AS первый,
                 MAX(started_at) AS последний
          FROM runs`],
        ['Аномалии по важности',
         'SELECT severity, COUNT(*) AS n FROM anomalies GROUP BY severity ORDER BY n DESC'],
        ['Последние 50 аномалий',
         'SELECT run_id, source, severity, kind, substr(message, 1, 100) AS msg FROM anomalies ORDER BY id DESC LIMIT 50'],
        ['История одной записи (пример)',
         `SELECT run_id, ts, field, value FROM record_history
          WHERE source='apartments'
          ORDER BY run_id DESC LIMIT 100`],
      ],
    };
    return (byDb[dbId] || (() => []))();
  },

  async runSql() {
    await UI.load($('sqlResult'), async () => {
      const r = await api.get('sql', {
        sql: $('sqlInput').value,
        db: $('sqlDb').value || 'redcat',
      }, { timeout: 120000 });
      const rows = asList(r.rows);
      return el('div', { class: 'card' },
        el('h3', {}, `${NUM.format(rows.length)} строк`
          + (r.truncated ? ` (показаны первые ${r.limit})` : '')),
        rows.length ? renderTable(asList(r.columns), rows, { max: 70 })
          : UI.empty({ icon: '∅', text: 'Запрос не вернул строк.' }));
    }, { kind: 'table', rows: 5 }).catch(() => null);
  },

  exportSql() {
    window.location = api.link('export', {
      what: 'sql', format: 'csv',
      sql: $('sqlInput').value,
      db: $('sqlDb').value || 'redcat',
    });
  },

  /* ── журнал API ───────────────────────────────────────────────────────── */
  async loadApiLog() {
    await UI.load($('apiLogBox'), async () => {
      const r = await api.get('apilog', { blocked: $('apiLogBlocked').checked ? 1 : 0 },
        { timeout: 90000 });
      const summary = asObj(r.summary);
      const byMethod = asObj(summary.by_method);
      const guard = $('guardCard');
      if (guard) {
        guard.replaceChildren(
          el('h3', {}, 'Состояние защиты исходящего трафика'),
          el('div', { class: 'row tight' },
            el('span', { class: 'pill ok' }, String(r.guard || '—')),
            el('span', { class: 'pill info' }, 'наружу разрешено: ' + asList(r.allowed).join(', ')),
            el('span', { class: 'pill ' + (summary.blocked ? 'crit' : 'ok') },
              `заблокировано попыток записи: ${NUM.format(summary.blocked || 0)}`)),
          el('div', { class: 'tiny muted', style: 'margin-top:9px' },
            `Всего обращений в журнале: ${NUM.format(summary.total || 0)}. По методам: `
            + Object.entries(byMethod).map(([m, n]) => `${m} — ${NUM.format(n)}`).join(', ')
            + '. Для источников в режиме браузера то же правило действует внутри Playwright. '
            + 'Локальные POST (правки, запуски, сохранение источников) сюда не попадают: '
            + 'это ваш собственный сервер, он пишет только в вашу копию данных.'));
      }
      const rows = asList(r.items).map((i) => ({
        время: fmtTime(i.ts), метод: i.method, код: i.status ?? '—', мс: i.ms,
        адрес: i.url, примечание: i.note || '',
      }));
      if (!rows.length) {
        return UI.empty({ icon: '📜',
          text: $('apiLogBlocked').checked
            ? 'Заблокированных обращений нет — хорошо.'
            : 'Обращений к внешним API ещё не было.' });
      }
      return el('div', { class: 'card' },
        el('h3', {}, `Записей в журнале: ${NUM.format(rows.length)}`),
        renderTable(Object.keys(rows[0]), rows, { max: 120 }));
    }, { kind: 'table', rows: 6 }).catch(() => null);
  },

  /* ── инструменты и настройки ──────────────────────────────────────────── */
  toolsCache: [],
  toolsTimer: null,
  toolsSince: 0,

  async loadTools() {
    const r = await api.get('tools', {}, { timeout: 60000 });
    App.toolsCache = asList(r.items);
    App.renderTools();
    await App.loadTelegramStatus();
    App.pollTools();
  },

  renderTools() {
    const box = $('toolsList');
    if (!box) return;
    const byGroup = {};
    App.toolsCache.forEach((t) => { (byGroup[t.group] = byGroup[t.group] || []).push(t); });
    const entries = Object.entries(byGroup);
    if (!entries.length) {
      box.replaceChildren(UI.empty({ icon: '🧰',
        text: 'Список инструментов пуст — проверьте, что сервер запущен из папки проекта.' }));
      return;
    }
    box.replaceChildren(...entries.map(([group, items]) => el('div', { class: 'tool-group' },
      el('h3', {}, group),
      el('div', { class: 'tool-grid' }, items.map((t) => el('div', {
        class: 'tool-card' + (t.available === false ? ' tool-unavailable' : ''),
        'data-tool': t.key,
      },
        el('div', { class: 'tc-head' },
          el('span', { class: 'tc-icon', 'aria-hidden': 'true' }, t.icon || '🔧'),
          el('span', { class: 'tc-title' }, t.title || t.key)),
        el('div', { class: 'tc-desc' }, t.desc || ''),
        // кнопка без файла скрипта не притворяется рабочей: причина видна
        // до нажатия, а не после неудачного запуска
        t.available === false
          ? el('div', { class: 'tc-foot' },
            el('span', { class: 'pill warn' }, 'нет в поставке'),
            el('span', { class: 'tiny muted' }, String(t.reason || 'скрипт не найден')))
          : el('div', { class: 'tc-foot' },
            el('span', { class: 'tc-key mono tiny muted' }, t.key),
            el('button', {
              class: 'primary sm', type: 'button',
              onclick: (e) => App.runTool(t.key, e.currentTarget, t),
            }, '▶ Запустить'))))))));
  },

  async runTool(key, btn, tool) {
    if (tool && tool.confirm) {
      const ok = await UI.confirm(String(tool.confirm), {
        title: tool.title || 'Инструмент', confirmLabel: 'Запустить', danger: true,
      });
      if (!ok) return;
    }
    try {
      const r = await api.softPost('tool_start', { key }, { timeout: 60000 });
      if (!r.ok) { toast(r.error || 'Не удалось запустить', true); return; }
      App.toolsSince = 0;
      const log = $('toolsLog');
      if (log) log.textContent = '';
      App.markRunningTool(key, true);
      App.pollTools();
    } catch (e) { toast(e.message, true); }
    if (btn) btn.disabled = false;
  },

  async stopTool() {
    try {
      await api.post('tool_stop', {}, { timeout: 30000 });
      App.pollTools();
    } catch (e) { toast(e.message, true); }
  },

  clearToolLog() {
    const log = $('toolsLog');
    if (log) log.textContent = '';
  },

  markRunningTool(key, running) {
    document.querySelectorAll('.tool-card').forEach((c) => {
      c.classList.toggle('running', !!running && c.dataset.tool === key);
    });
  },

  async pollTools() {
    clearTimeout(App.toolsTimer);
    if (document.hidden || !App.viewIs('tools')) return;
    try {
      const s = await api.get('tool_state', { since: App.toolsSince }, { timeout: 30000 });
      const log = $('toolsLog');
      const lines = asList(s.lines);
      if (log && lines.length) {
        const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
        if (log.textContent === 'Инструмент ещё не запускался.') log.textContent = '';
        log.textContent += (log.textContent ? '\n' : '') + lines.map((l) => l.text).join('\n');
        App.toolsSince = s.next;
        if (atBottom) log.scrollTop = log.scrollHeight;
      }
      const stopBtn = $('toolsStopBtn');
      if (stopBtn) stopBtn.disabled = !s.running;
      const st = $('toolsState');
      if (s.running) {
        App.markRunningTool(s.key, true);
        if (st) st.textContent = `⏳ ${s.key || ''} с ${fmtTime(s.started_at)}`;
        App.toolsTimer = setTimeout(() => App.pollTools(), 2000);
      } else {
        App.markRunningTool(null, false);
        if (st) st.textContent = s.finished_at
          ? `готово в ${fmtTime(s.finished_at)} (код ${s.exit_code})` : '';
      }
    } catch (e) {
      const st = $('toolsState');
      if (st) st.textContent = 'нет связи с сервером — повторяю';
      App.toolsTimer = setTimeout(() => App.pollTools(), 4000);
    }
  },

  async loadTelegramStatus() {
    const line = $('tgStatusLine');
    await UI.load(line, async () => {
      const s = await api.get('telegram_status', {}, { timeout: 60000 });
      const chat = $('tgChat');
      if (chat && !chat.value) chat.value = s.chat_id || '';
      if (!s.env_exists) return el('span', { class: 'pill crit' }, '.env не найден');
      if (!s.token_set) return el('span', { class: 'pill warn' }, 'токен не задан');
      return el('span', { class: 'row tight' },
        el('span', { class: 'pill ok' }, 'токен сохранён'),
        el('span', { class: 'mono tiny muted' }, String(s.token_preview || '')),
        s.chat_id ? el('span', { class: 'pill info' }, `chat ${s.chat_id}`)
          : el('span', { class: 'pill warn' }, 'chat не задан'));
    }, { kind: 'rows', rows: 1 }).catch(() => null);
  },

  toggleTgToken() { App.toggleSecret('tgToken', 'tgEyeBtn'); },

  tgResult() { return $('tgResult'); },

  tgFail(msg) {
    const box = App.tgResult();
    if (box) box.replaceChildren(el('span', { class: 'pill crit' }, '✕ ' + String(msg)));
  },

  async saveTelegram() {
    const token = ($('tgToken') ? $('tgToken').value : '').trim();
    const chat_id = ($('tgChat') ? $('tgChat').value : '').trim();
    if (!token) { App.tgFail('Введите токен'); return; }
    try {
      const r = await api.softPost('telegram_save', { token, chat_id }, { timeout: 60000 });
      const box = App.tgResult();
      if (!r.ok) { App.tgFail(r.error || 'Не сохранено'); return; }
      toast('Токен сохранён в .env');
      if (box) box.replaceChildren(el('span', { class: 'pill ok' }, '✓ сохранено'));
      $('tgToken').value = '';
      App.loadTelegramStatus();
    } catch (e) { App.tgFail(e.message); }
  },

  async testTelegram() {
    const token = ($('tgToken') ? $('tgToken').value : '').trim();
    const chat_id = ($('tgChat') ? $('tgChat').value : '').trim();
    const box = App.tgResult();
    if (box) box.replaceChildren(el('span', { class: 'pill info' }, 'Проверяю…'));
    try {
      const r = await api.softPost('telegram_test', { token, chat_id }, { timeout: 120000 });
      App.renderTelegramResult(r);
    } catch (e) { App.tgFail(e.message); }
  },

  renderTelegramResult(r) {
    const box = App.tgResult();
    if (!box) return;
    const parts = [];
    if (r.ok === false && r.error) {
      parts.push(el('div', {}, el('span', { class: 'pill crit' }, '✕ ' + String(r.error))));
    }
    if (r.token_ok) {
      parts.push(el('div', { class: 'row tight' }, el('span', { class: 'pill ok' }, '✓ токен валиден'),
        el('span', { class: 'mono tiny' }, '@' + String(r.bot_username || '—'))));
    } else {
      parts.push(el('div', {}, el('span', { class: 'pill crit' }, '✕ '
        + String(r.token_error || 'токен не проверен'))));
    }
    if (r.chat_ok) {
      parts.push(el('div', { class: 'row tight' }, el('span', { class: 'pill ok' }, '✓ chat id'),
        el('span', { class: 'tiny' }, String(r.chat_title || ''))));
    } else if (r.chat_error) {
      parts.push(el('div', {}, el('span', { class: 'pill warn' }, '⚠ ' + String(r.chat_error))));
    }
    const updates = asList(r.updates);
    if (updates.length) {
      parts.push(el('div', { style: 'margin-top:9px' },
        el('div', { class: 'tiny muted' }, 'Чаты, которые видел бот (нажмите, чтобы подставить id):'),
        ...updates.map((u) => el('button', {
          class: 'tg-chat-row', type: 'button',
          onclick: () => { App.pickTgChat(u.chat_id); },
        }, el('code', {}, String(u.chat_id)), el('span', { class: 'muted tiny' }, String(u.title || ''))))));
    }
    box.replaceChildren(...parts);
  },

  pickTgChat(id) {
    const f = $('tgChat');
    if (f) f.value = String(id ?? '');
  },

  /* ── встроенные страницы: карта, план, почта ──────────────────────────── */
  /* У этих экранов своя разметка (её правит другой участок работы). Здесь они
     становятся разделами приложения — та же навигация, тот же адрес, та же
     тема — вместо «сироты» по прямой ссылке. */
  mountFrame(boxId, src, hideSel) {
    const box = $(boxId);
    if (!box) return null;
    const old = box.querySelector('.frame-wrap');
    if (old && old.dataset.src === src) return old.querySelector('iframe');
    box.replaceChildren();
    const frame = el('iframe', {
      src, title: 'Раздел приложения: ' + src, loading: 'lazy',
      referrerpolicy: 'same-origin',
    });
    const wrap = el('div', { class: 'frame-wrap' }, frame,
      el('div', { class: 'frame-note' },
        el('span', { class: 'muted' }, 'Экран встроен в приложение, данные те же. '),
        el('a', { class: 'link', href: src, target: '_blank', rel: 'noopener' },
          'открыть в новой вкладке')));
    wrap.dataset.src = src;
    wrap.dataset.hide = hideSel || '';
    frame.addEventListener('load', () => App.styleFrame(frame));
    box.appendChild(wrap);
    return frame;
  },

  /* Тема и «обрезка» лишнего внутри фрейма: он того же происхождения,
     поэтому правила пишем отсюда и не правим чужую разметку. */
  styleFrame(frame) {
    let doc;
    try { doc = frame.contentDocument; } catch (e) { return; }
    if (!doc || !doc.documentElement) return;
    const light = UI.themeResolved() === 'light';
    doc.documentElement.setAttribute('data-theme', light ? 'light' : 'dark');
    let st = doc.getElementById('rc-frame-style');
    if (!st) {
      st = doc.createElement('style');
      st.id = 'rc-frame-style';
      (doc.head || doc.documentElement).appendChild(st);
    }
    const vars = light
      ? ':root{color-scheme:light;--bg:#f6f7f9;--panel:#ffffff;--panel-2:#eef1f5;--panel2:#eef1f5;'
        + '--text:#171b21;--fg:#171b21;--muted:#5b6472;--dim:#5b6472;--line:#dce1e8;--line-soft:#e6eaf0;'
        + '--accent:#d2551c;--ok:#14854a;--warn:#a06d07;--err:#c02b3a;--error:#c02b3a}'
      : ':root{color-scheme:dark}';
    const hide = (frame.closest('.frame-wrap') || {}).dataset || {};
    st.textContent = vars
      + (hide.hide ? '\n' + hide.hide + '{display:none !important}' : '')
      + '\nbody{margin:0}'
      + '\nhtml{background:var(--bg)}';
  },

  /* смена темы в приложении должна дойти до встроенных страниц */
  frameTheme() {
    document.querySelectorAll('.frame-wrap iframe').forEach((f) => App.styleFrame(f));
  },

  openMap() {
    App.mountFrame('mapFrame', '/map.html', '#rc-nav, .page-head');
  },

  openPlan() {
    App.mountFrame('planFrame', '/hub.html', '#rc-nav');
  },

  /* ключ вкладки из адреса: /mail_chat.html → mail_chat, /hub.html → hub */
  frameKey(src) {
    return String(src || '').replace(/^\/+/, '').replace(/\.html$/, '');
  },

  openMail(key) {
    const btns = [...document.querySelectorAll('#mailTabs button[data-frame]')];
    if (!btns.length) return;
    const wanted = key && App.frameKey(key);
    const active = btns.find((b) => App.frameKey(b.dataset.frame) === wanted)
      || btns.find((b) => b.classList.contains('on')) || btns[0];
    btns.forEach((b) => b.classList.toggle('on', b === active));
    App.mountFrame('mailFrame', active.dataset.frame, '#rc-nav');
    Router.set('mail', App.frameKey(active.dataset.frame));
  },

  /* ── настройки ────────────────────────────────────────────────────────── */
  async openSettings() {
    App.renderThemeState();
    const sel = $('setPageSize');
    if (sel) sel.value = String(App.pageSize);
    await App.loadPaths();
  },

  renderThemeState() {
    const pref = UI.themePref();
    document.querySelectorAll('#themeButtons [data-theme-pref]').forEach((b) => {
      const on = b.dataset.themePref === pref;
      b.classList.toggle('primary', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    const box = $('themeState');
    if (box) {
      const names = { auto: 'как в системе', dark: 'тёмная', light: 'светлая' };
      box.textContent = `выбрано: ${names[pref] || pref}, на экране — ${UI.themeResolved()}`;
    }
  },

  setPageSize(value) {
    const n = +value;
    if (!n) return;
    App.pageSize = n;
    App.page = 1;
    if (App.table) App.reload();
    toast(`Показывать по ${n} строк`);
  },

  /* показ секретов: только меняем type у поля, значение никуда не уходит */
  toggleSecret(inputId, btnId) {
    const input = $(inputId);
    const btn = $(btnId);
    if (!input) return;
    const show = input.type !== 'text';
    input.type = show ? 'text' : 'password';
    if (btn) {
      btn.textContent = show ? '🙈 Скрыть' : '👁 Показать';
      btn.setAttribute('aria-pressed', show ? 'true' : 'false');
    }
    input.focus();
  },

  async loadPaths() {
    const box = $('settingsPaths');
    if (!box) return;
    await UI.load(box, async () => {
      const m = asObj(App.meta);
      const r = await api.softGet('sources', {}, { timeout: 60000 });
      const rows = [
        ['Данные Redcat', m.data_db || '—', m.data_ok ? 'база есть' : 'базы ещё нет — запустите сбор'],
        ['Внешние данные', m.external_db || '—', m.external_ok ? 'база есть' : 'базы ещё нет'],
        ['Описания источников', r.dir || 'sources/', `${asList(r.items).filter((x) => !x.external).length} файл(ов)`],
        ['Внешние описания', r.dir_ext || 'sources_external/', `${asList(r.items).filter((x) => x.external).length} файл(ов)`],
      ];
      if (r.error) return UI.errorBox(new Error(r.error), () => App.loadPaths());
      return renderTable(['что', 'где лежит', 'состояние'], rows.map(([a, b, c]) => ({
        что: a, 'где лежит': b, состояние: c,
      })));
    }, { kind: 'rows', rows: 4 }).catch(() => null);
  },

  /* ── вспомогательное: какой экран сейчас активен ─────────────────────── */
  viewIs(view) {
    const box = $('view-' + view);
    return !!box && box.classList.contains('active');
  },

  /* ── единая кнопка «Обновить»: карта целей для ui.js ─────────────────── */
  refreshTargets: {
    active: () => Router.reload(),
    wizard: () => Wizard.boot(),
    scan: () => Scan.route(),
    'sources-scan': () => SourceScan.route(),
    overview: () => App.loadOverview(),
    data: () => App.reload(),
    facets: () => App.loadFacets(),
    views: () => App.loadViews(),
    search: () => App.runSearch(),
    analytics: () => App.analyticsTableChanged(),
    quality: () => App.loadQuality(),
    anomalies: () => App.loadAnomalies(),
    completeness: () => App.loadCompleteness(),
    checks: () => App.loadChecks(),
    changes: () => App.loadChanges(),
    edits: () => App.loadEdits(),
    sources: () => App.loadSources(),
    runs: () => App.loadRunsHistory(),
    external: () => App.switchExternal(App.extTable),
    crosscheck: () => App.runCrossCheck(),
    sql: () => App.runSql(),
    apilog: () => App.loadApiLog(),
    tools: () => App.loadTools(),
    telegram: () => App.loadTelegramStatus(),
  },
};

window.App = App;
document.addEventListener('DOMContentLoaded', () => { App.init(); });
