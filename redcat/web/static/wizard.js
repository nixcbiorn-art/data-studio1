/* RedCat Studio — мастер источника (wizard.js).
   Один путь к новому источнику вместо двух конкурирующих: адрес → спека
   (spec_autogen) или разведка сайта (scan_site) → форма полей спеки вместо
   сырого JSON → пример записей → сохранение и сбор.

   Прогресс шага переживает перезагрузку: состояние в localStorage, шаг —
   ещё и в адресе (#sources/wizard/3), чтобы ссылку можно было copy-paste.

   Загружается после ui.js и charts.js. Глобальные имена $, el, esc, api,
   UI, renderTable оттуда — здесь их не объявляем. */

const WIZ_KEY = '***';

const WIZ_STEPS = [
  { n: 1, title: 'Откуда берём' },
  { n: 2, title: 'Что нашлось' },
  { n: 3, title: 'Спека' },
  { n: 4, title: 'Пример и сохранение' },
];

/* Поля спеки: type=number/path/list/json/bool/select. path и list —
   массивы строк (вводят через запятую), json — объект (вводят как JSON). */
const WIZ_FIELDS = [
  { key: 'key', label: 'Техническое имя (key)', req: true,
    hint: 'Имя таблицы в базе: латиница, цифра, подчёркивание, без пробелов.' },
  { key: 'title', label: 'Название источника', hint: 'Как показывать в списках.' },
  { key: 'url', label: 'URL', req: true,
    hint: 'Плейсхолдеры вида {region_id} сервер подставит из .env.' },
  { key: 'format', label: 'Формат ответа', type: 'select',
    options: ['json', 'xml', 'html'] },
  { key: 'parse_strategy', label: 'Стратегия парсинга (parse_strategy)',
    hint: 'Пусто — авто: json_path для JSON, xml_tag для XML.' },
  { key: 'parse_hint', label: 'Подсказка парсера (parse_hint)',
    hint: 'Для HTML: id или class <script>-тега с данными (например __NEXT_DATA__).' },
  { key: 'xml_record_tag', label: 'xml_record_tag', show: 'xml',
    hint: 'Имя тега одной записи в XML-фиде.' },
  { key: 'data_path', label: 'data_path — где список записей', type: 'path',
    hint: 'Путь через точки или запятые, например: data, items.' },
  { key: 'total_path', label: 'total_path — где общее число', type: 'path' },
  { key: 'next_link_path', label: 'next_link_path — где ссылка на след. страницу', type: 'path' },
  { key: 'pagination_strategy', label: 'Стратегия пагинации', type: 'select',
    options: ['', 'auto', 'next_link', 'page_number', 'offset', 'cursor', 'plain'] },
  { key: 'page_number_param', label: 'page_number_param — имя параметра страницы' },
  { key: 'page_size_param', label: 'page_size_param — имя параметра размера' },
  { key: 'page_size', label: 'page_size — записей на страницу', type: 'number' },
  { key: 'cursor_path', label: 'cursor_path (для стратегии cursor)', type: 'path' },
  { key: 'max_records', label: 'max_records — потолок записей (пусто = без потолка)', type: 'number' },
  { key: 'id_field', label: 'id_field — ключ записи', hint: 'По которому запись опознаётся между запусками.' },
  { key: 'name_field', label: 'name_field — поле названия' },
  { key: 'numeric_fields', label: 'numeric_fields — числовые поля', type: 'list' },
  { key: 'group_fields', label: 'group_fields — поля для группировок', type: 'list' },
  { key: 'track_fields', label: 'track_fields — поля для истории значений', type: 'list' },
  { key: 'required_fields', label: 'required_fields — обязательные поля', type: 'list' },
  { key: 'positive_fields', label: 'positive_fields — должны быть больше нуля', type: 'list' },
  { key: 'derived', label: 'derived — свои колонки-формулы', type: 'json',
    hint: 'Например: {"price_per_sqm": "price / total_area"}' },
  { key: 'mapping', label: 'mapping — переименование полей', type: 'json',
    hint: 'Например: {"flat_id": "id"} — поле flat_id станет id.' },
  { key: 'flatten_depth', label: 'flatten_depth — глубина расплющивания', type: 'number' },
  { key: 'split_param', label: 'split_param — обход лимита окна пагинации',
    hint: 'Имя параметра, по которому перебирают значения (например region_id).' },
  { key: 'split_values_field', label: 'split_values_field — откуда брать значения' },
  { key: 'split_values_name_field', label: 'split_values_name_field — поле названия значения' },
  { key: 'concurrency', label: 'concurrency — сколько запросов одновременно', type: 'number' },
  { key: 'fetch_mode', label: 'Режим получения', type: 'select', options: ['http', 'browser'] },
  { key: 'browser_wait_for', label: 'browser_wait_for — CSS-селектор ожидания', show: 'browser' },
  { key: 'browser_wait_ms', label: 'browser_wait_ms — сколько ждать', type: 'number', show: 'browser' },
  { key: 'browser_xhr_pattern', label: 'browser_xhr_pattern — подстрока URL для XHR-снимка', show: 'browser' },
  { key: 'headers', label: 'headers — заголовки запроса', type: 'json',
    hint: 'Часто нужен User-Agent: часть API режут запросы «по умолчанию».' },
  { key: 'rate_limit_rps', label: 'rate_limit_rps — запросов в секунду (0 = без ограничения)', type: 'number' },
  { key: 'circuit_breaker_failures', label: 'circuit_breaker_failures — ошибок до отключения', type: 'number' },
  { key: 'circuit_breaker_cooldown_sec', label: 'circuit_breaker_cooldown_sec — пауза после отключения', type: 'number' },
  { key: 'incremental_param', label: 'incremental_param — параметр инкрементального сбора' },
  { key: 'enabled', label: 'enabled — источник участвует в сборе', type: 'bool' },
];

const WIZ = {
  step: 1,
  url: '',
  key: '',
  title: '',
  mode: 'http',
  maxProbes: 25,
  allowedHosts: '',
  spec: null,
  report: null,
  validation: null,
  candidates: [],
  rejected: [],
  criteria: null,
  fromScan: false,
  stoppedReason: '',
  robots: null,
  errors: [],
  jobId: null,
  scanState: '',
  progress: null,
  sourceFile: '',
  external: false,
  showJson: false,
  jsonText: '',
  jsonError: '',
  saveErrors: [],
  saveWarnings: [],
  saved: null,
};

const Wizard = {
  root: null,
  timer: null,
  st: Object.assign({}, WIZ),

  /* ── входные точки (использует app.js) ─────────────────────────────────── */
  /* Мастер открывают из навигации: если черновик уже есть в localStorage,
     продолжаем с него (шаг + спека переживают перезагрузку страницы),
     иначе — чистый шаг 1. */
  boot(stepArg) {
    const had = Wizard.restore();
    if (!had) Wizard.st = Object.assign({}, WIZ, { spec: null, candidates: [], rejected: [] });
    const step = Math.min(4, Math.max(1, +stepArg || Wizard.st.step || 1));
    if (step === 2 && !asList(Wizard.st.candidates).length) Wizard.st.step = 1;
    else if (step >= 3 && !Wizard.st.spec) Wizard.st.spec = Wizard.blankSpec();
    else Wizard.st.step = step;
    Wizard.syncSpecToForm();
    Wizard.mount();
    if (Wizard.st.jobId && Wizard.st.step === 1) Wizard.pollScan();
  },

  openNew(spec, origin) {
    Wizard.hardReset();
    if (spec) {
      Wizard.st.spec = spec;
      Wizard.st.url = (spec && spec.url) || '';
      Wizard.st.key = (spec && spec.key) || '';
      Wizard.st.title = (spec && spec.title) || '';
      Wizard.st.fromScan = origin === 'scan';
      Wizard.st.step = 3;
    }
    Wizard.mount();
  },

  async editFile(file) {
    if (!file) { Wizard.openNew(); return; }
    Wizard.hardReset();
    try {
      const r = await api.get('source', { file }, { timeout: 60000 });
      const spec = JSON.parse(r.content || '{}');
      Object.assign(Wizard.st, {
        spec, url: spec.url || '', key: spec.key || '', title: spec.title || '',
        mode: spec.fetch_mode === 'browser' ? 'browser' : 'http',
        external: !!r.external || !!spec.external,
        sourceFile: r.file || file, step: 3,
      });
      Wizard.syncSpecToForm();
      Wizard.mount();
    } catch (e) {
      toast('Не удалось прочитать источник: ' + e.message, true);
      Wizard.mount();
    }
  },

  setStep(n) {
    const step = Math.min(4, Math.max(1, +n || 1));
    if (step === 2 && !asList(Wizard.st.candidates).length) {
      Wizard.st.step = 1;
      Wizard.mount();
      toast('Сначала запустите разведку сайта — на шаге «Что нашлось» пусто.', true);
      return;
    }
    if (step >= 3 && !Wizard.st.spec) { Wizard.st.spec = Wizard.blankSpec(); }
    Wizard.st.step = step;
    Wizard.save();
    Wizard.mount();
  },

  /* ── состояние ──────────────────────────────────────────────────────────── */
  hardReset() {
    try { localStorage.removeItem(WIZ_KEY); } catch (e) { /* приватный режим */ }
    Wizard.st = Object.assign({}, WIZ, { spec: null, candidates: [], rejected: [] });
    Wizard.stopPolling();
  },

  save() {
    try {
      const slim = {
        step: Wizard.st.step, url: Wizard.st.url, key: Wizard.st.key,
        title: Wizard.st.title, mode: Wizard.st.mode, maxProbes: Wizard.st.maxProbes,
        allowedHosts: Wizard.st.allowedHosts, spec: Wizard.st.spec,
        report: Wizard.st.report, validation: Wizard.st.validation,
        candidates: asList(Wizard.st.candidates).slice(0, 40),
        rejected: asList(Wizard.st.rejected).slice(0, 80),
        external: Wizard.st.external, sourceFile: Wizard.st.sourceFile,
        jobId: Wizard.st.jobId,
      };
      localStorage.setItem(WIZ_KEY, JSON.stringify(slim));
    } catch (e) { /* localStorage может быть переполнен — не роняем мастер */ }
  },

  restore() {
    try {
      const raw = localStorage.getItem(WIZ_KEY);
      if (!raw) return false;
      const s = JSON.parse(raw);
      if (!s || typeof s !== 'object') return false;
      Object.assign(Wizard.st, s);
      Wizard.st.candidates = asList(Wizard.st.candidates);
      Wizard.st.rejected = asList(Wizard.st.rejected);
      return true;
    } catch (e) { return false; }
  },

  blankSpec() {
    return {
      key: '', title: '', url: '', format: 'json', parse_strategy: '',
      data_path: ['data'], total_path: ['meta', 'total'],
      next_link_path: ['links', 'next'], page_size: 100,
      page_size_param: 'page[size]', page_number_param: 'page[number]',
      pagination_strategy: '', id_field: 'id', name_field: 'name',
      numeric_fields: [], group_fields: [], track_fields: [],
      required_fields: [], positive_fields: [], derived: {}, mapping: {},
      enabled: true, fetch_mode: 'http', headers: {}, external: false,
    };
  },

  /* Мастер свёрнут: список источников снова виден. */
  setListVisible(on) {
    const box = $('sourceList');
    const card = box && box.closest('.card');
    if (!card) return;
    if (on) card.removeAttribute('hidden');
    else card.setAttribute('hidden', '');
  },

  close() {
    Wizard.stopPolling();
    const root = $('wizardRoot');
    if (root) { root.hidden = true; root.replaceChildren(); }
    Wizard.setListVisible(true);
  },

  /* ── сборка экрана ──────────────────────────────────────────────────────── */
  mount() {
    const root = $('wizardRoot');
    if (!root) return;
    Wizard.root = root;
    Wizard.save();
    const step = Wizard.st.step || 1;
    if (window.Router) Router.set('wizard', step);
    const head = el('div', { class: 'wiz-head' },
      el('h2', {}, 'Мастер источника'),
      el('div', { class: 'spacer' }),
      el('button', {
        class: 'sm ghost', type: 'button',
        onclick: () => { Wizard.stopPolling(); Wizard.hardReset(); Router.go('sources'); },
      }, 'К списку источников'));
    root.replaceChildren(el('div', { class: 'card wiz' }, head,
      Wizard.stepBar(step),
      el('div', { class: 'wiz-body' },
        step === 1 ? Wizard.stepSource()
          : step === 2 ? Wizard.stepCandidates()
            : step === 3 ? Wizard.stepSpec()
              : Wizard.stepSample())));
    root.hidden = false;
    Wizard.setListVisible(false);
    Wizard.applyVisibility();
    root.scrollIntoView({ block: 'start', behavior: 'smooth' });
  },

  stepBar(step) {
    return el('ol', { class: 'wiz-steps', 'aria-label': 'Шаги мастера источника' },
      WIZ_STEPS.map((s) => {
        const cls = ['wiz-step'];
        if (s.n === step) cls.push('is-active');
        if (s.n < step) cls.push('is-done');
        const can = s.n !== 2 || asList(Wizard.st.candidates).length;
        return el('li', { class: cls.join(' ') },
          can ? el('button', {
            type: 'button', class: 'wiz-step-btn',
            'aria-current': s.n === step ? 'step' : null,
            onclick: () => Wizard.setStep(s.n),
          }, el('span', { class: 'wiz-num', 'aria-hidden': 'true' }, String(s.n)),
            el('span', { class: 'wiz-cap' }, s.title))
            : el('span', { class: 'wiz-step-off' },
              el('span', { class: 'wiz-num', 'aria-hidden': 'true' }, String(s.n)),
              el('span', { class: 'wiz-cap' }, s.title),
              el('span', { class: 'sr-only' }, Wizard.st.fromScan
                ? '(спека пришла из сканера сайтов — разведку не повторяли)'
                : '(пропустимо: разведка не запускалась)')));
      }));
  },

  /* ── ШАГ 1: откуда берём ────────────────────────────────────────────────── */
  stepSource() {
    const st = Wizard.st;
    const urlIn = el('input', {
      id: 'wizUrl', type: 'url', is: '', value: st.url || '',
      placeholder: 'https://example.ru/api/realty/objects?category=flats',
      'aria-label': 'Адрес источника или сайта',
      oninput: (e) => { st.url = e.target.value.trim(); },
      onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); Wizard.autogen(); } },
    });
    const node = el('div', {},
      el('p', { class: 'tiny muted' },
        'Два способа получить спеку: точечно — по адресу конкретного эндпоинта, '
        + 'или разведкой — робот обошёл сайт и сам нашёл подходящие ручки. '
        + 'Наружу уходят только GET-запросы.'),
      el('div', { class: 'field' }, 'Адрес', urlIn),
      el('div', { class: 'grid2', style: 'margin-top:10px' },
        el('div', { class: 'field' }, 'Техническое имя (необязательно)',
          el('input', {
            id: 'wizKey', value: st.key || '', placeholder: 'apartments_ext',
            'aria-label': 'Техническое имя источника',
            oninput: (e) => { st.key = e.target.value.trim(); },
          })),
        el('div', { class: 'field' }, 'Название (необязательно)',
          el('input', {
            id: 'wizTitle', value: st.title || '', placeholder: 'Квартиры, внешний прайс',
            'aria-label': 'Название источника',
            oninput: (e) => { st.title = e.target.value.trim(); },
          }))),
      el('div', { class: 'row tight', style: 'margin-top:12px;flex-wrap:wrap' },
        el('label', { class: 'inline' }, 'Забирать',
          el('select', {
            id: 'wizMode', 'aria-label': 'Режим получения',
            onchange: (e) => { st.mode = e.target.value; },
          }, [el('option', { value: 'http', selected: st.mode !== 'browser' ? '' : null }, 'по HTTP (быстро)'),
            el('option', { value: 'browser', selected: st.mode === 'browser' ? '' : null }, 'через браузер (JS-страницы)')])),
        el('label', { class: 'inline' }, 'макс. пробников',
          el('input', {
            id: 'wizProbes', type: 'number', min: '1', max: '50', step: '1',
            value: String(st.maxProbes || 25), style: 'width:84px',
            'aria-label': 'Максимум проверочных запросов',
            oninput: (e) => { st.maxProbes = e.target.value; },
          })),
        el('label', { class: 'inline' }, 'разрешённые хосты (через ;)',
          el('input', {
            id: 'wizHosts', value: st.allowedHosts || '', placeholder: 'api.example.ru',
            style: 'min-width:220px', 'aria-label': 'Список разрешённых хостов',
            oninput: (e) => { st.allowedHosts = e.target.value; },
          }))),
      el('div', { class: 'row', style: 'margin-top:14px;flex-wrap:wrap' },
        el('button', {
          class: 'primary', type: 'button', id: 'wizAutogenBtn',
          onclick: (e) => Wizard.autogen(e.currentTarget),
        }, 'Собрать спеку по этой ссылке'),
        el('button', {
          type: 'button', id: 'wizScanBtn',
          onclick: (e) => Wizard.scan(e.currentTarget),
        }, 'Натравить сканер на сайт')),
      progressBar('wizScanProgress', 'ожидание…'),
      el('div', { id: 'wizScanState', class: 'tiny muted', style: 'margin-top:8px' },
        st.jobId ? 'Есть незавершённая разведка: ' + st.jobId : ''),
      st.errors.length ? el('div', { class: 'err-box', role: 'alert' },
        ...st.errors.map((x) => el('div', { class: 'err-text' }, String(x)))) : null);
    return node;
  },

  requireUrl() {
    const url = String(Wizard.st.url || '').trim();
    if (!/^https?:\/\//i.test(url)) {
      toast('Нужен полный адрес, начиная с https://', true);
      return '';
    }
    return url;
  },

  hostList() {
    return String(Wizard.st.allowedHosts || '').split(';')
      .map((s) => s.trim()).filter(Boolean);
  },

  async autogen(btn) {
    const url = Wizard.requireUrl();
    if (!url) return;
    Wizard.setBusy(btn, true, 'Собираю спеку…');
    try {
      const r = await api.softPost('spec_autogen', {
        url, key: Wizard.st.key || undefined, title: Wizard.st.title || undefined,
        pagination_style: 'auto', fetch_mode: Wizard.st.mode || 'http',
        browser_wait_for: Wizard.st.browserWaitFor || '',
        browser_wait_ms: Wizard.st.browserWaitMs || 0,
      }, { timeout: 180000 });
      if (!r || r.ok === false) {
        Wizard.st.errors = [String((r && r.error) || 'Сервер не вернул спек')];
        Wizard.st.step = 1;
        Wizard.mount();
        return;
      }
      Object.assign(Wizard.st, {
        spec: asObj(r.spec), report: asObj(r.report), validation: asObj(r.validation),
        errors: [], step: 3,
      });
      Wizard.st.url = (r.spec && r.spec.url) || url;
      Wizard.syncSpecToForm();
      Wizard.goStep(3);
      toast('Спека собрана — проверьте поля на шаге 3');
    } catch (e) {
      Wizard.st.errors = [e.message];
      Wizard.st.step = 1;
      Wizard.mount();
    } finally {
      Wizard.setBusy(btn, false);
    }
  },

  async scan(btn) {
    const url = Wizard.requireUrl();
    if (!url) return;
    Wizard.setBusy(btn, true, 'Запускаю разведку…');
    const bar = $('wizScanProgress');
    try {
      const r = await api.softPost('scan_site', {
        url, mode: Wizard.st.mode || 'http',
        max_probes: Math.min(50, Math.max(1, +Wizard.st.maxProbes || 25)),
        allowed_hosts: Wizard.hostList(), async: true,
      }, { timeout: 60000 });
      if (!r || !r.ok) {
        Wizard.st.errors = [String((r && r.error) || (r && r.busy
          ? 'Разведка уже идёт — подождите её окончания' : 'Не удалось запустить разведку'))];
        Wizard.st.step = 1;
        Wizard.mount();
        return;
      }
      Wizard.st.jobId = r.job_id;
      if (bar) bar.hidden = false;
      Wizard.pollScan();
    } catch (e) {
      Wizard.st.errors = [e.message];
      Wizard.mount();
    } finally {
      Wizard.setBusy(btn, false);
    }
  },

  pollScan() {
    Wizard.stopPolling();
    Wizard.renderScanState('Запускаю разведку…');
    const tick = async () => {
      if (!Wizard.st.jobId) return;
      try {
        const r = await api.softGet('scan_result', { job: Wizard.st.jobId }, { timeout: 30000 });
        const state = String(r.state || 'running');
        const pr = asObj(r.progress);
        Wizard.renderScanState(state, pr);
        if (state === 'running') {
          Wizard.timer = setTimeout(tick, 1500);
          return;
        }
        Wizard.timer = null;
        if (state === 'error') {
          Wizard.st.errors = [String(r.error || 'Разведка завершилась ошибкой')];
          Wizard.st.step = 1;
          Wizard.mount();
          return;
        }
        Wizard.acceptScanResult(asObj(r.result));
      } catch (e) {
        Wizard.timer = setTimeout(tick, 4000);
        Wizard.renderScanState('Нет связи с сервером — пробую снова');
      }
    };
    Wizard.timer = setTimeout(tick, 700);
  },

  stopPolling() {
    if (Wizard.timer) { clearTimeout(Wizard.timer); Wizard.timer = null; }
  },

  cancelWait() {
    Wizard.stopPolling();
    const bar = $('wizScanProgress');
    if (bar) bar.hidden = true;
    Wizard.renderScanState('Ожидание снято: разведка на сервере может ещё идти — '
      + 'её результат можно забрать позже, повторив шаб «Натравить сканер».');
  },

  renderScanState(state, pr) {
    const box = $('wizScanState');
    if (!box) return;
    const p = asObj(pr);
    const parts = [];
    if (p.probed != null) parts.push('проверено ручек: ' + p.probed);
    if (p.collected != null) parts.push('собрано кандидатов: ' + p.collected);
    if (p.accepted != null) parts.push('принято: ' + p.accepted);
    if (p.stage) parts.push(String(p.stage));
    if (p.current) parts.push(String(p.current));
    box.replaceChildren(
      el('span', { class: 'pill ' + (state === 'done' ? 'ok' : state === 'error' ? 'crit' : 'info') },
        state === 'running' ? 'идёт' : state === 'done' ? 'готово'
          : state === 'error' ? 'ошибка' : String(state)),
      el('span', { class: 'muted' }, parts.join(' · ')),
      state === 'running' ? el('button', {
        class: 'sm ghost', type: 'button', style: 'margin-left:8px',
        onclick: () => Wizard.cancelWait(),
      }, 'Остановить ожидание') : null);
    const bar = $('wizScanProgress');
    if (bar) {
      bar.hidden = state !== 'running';
      const fill = $(bar.id + 'Bar');
      const txt = $(bar.id + 'Text');
      const known = (p.probed || 0) + (p.collected || 0);
      if (fill) fill.style.width = state === 'done' ? '100%'
        : Math.min(96, 12 + known * 3) + '%';
      if (txt) txt.textContent = state === 'done' ? 'разведка завершена'
        : parts.join(' · ') || 'сканирую сайт…';
    }
  },

  acceptScanResult(res) {
    Object.assign(Wizard.st, {
      candidates: asList(res.accepted), rejected: asList(res.rejected),
      stoppedReason: res.stopped_reason || '', robots: asObj(res.robots),
      errors: asList(res.errors), step: 2, criteria: asObj(res.criteria),
      probed: res.probed, collected: res.collected, site: res.site,
    });
    if (!Wizard.st.candidates.length) {
      Wizard.st.step = 2;
      toast('Принятых кандидатов нет — посмотрите список отклонённых', true);
    }
    Wizard.goStep(2);
  },

  /* ── ШАГ 2: что нашлось ─────────────────────────────────────────────────── */
  stepCandidates() {
    const st = Wizard.st;
    const cands = asList(st.candidates);
    const nodes = [
      el('div', { class: 'row tight', style: 'flex-wrap:wrap' },
        el('span', { class: 'pill ok' }, `принято: ${cands.length}`),
        el('span', { class: 'pill crit' }, `отклонено: ${asList(st.rejected).length}`),
        st.probed != null ? el('span', { class: 'pill info' }, `проверено ручек: ${st.probed}`) : null,
        st.collected != null ? el('span', { class: 'pill info' }, `собрано кандидатов: ${st.collected}`) : null,
        el('div', { class: 'spacer' }),
        el('button', {
          class: 'sm', type: 'button', onclick: () => Wizard.goStep(1),
        }, '↻ Новая разведка')),
      el('p', { class: 'tiny muted', style: 'margin-top:8px' },
        'Кликните карточку — её спек подставится на шаг «Спека». Отклонённые '
        + 'тоже показаны с причинами: это часть результата, а не мусор.'),
    ];

    if (!cands.length) {
      nodes.push(UI.empty({
        icon: '🔎', title: 'Принятых кандидатов нет',
        text: 'Сканер не нашёл ручку, похожую на выдачу записей с ключевыми полями '
          + '(цена, площадь, ЖК, сроки). Откройте список отклонённых ниже — там причины.',
        actionLabel: 'Настроить параметры разведки', onAction: () => Wizard.goStep(1),
      }));
    } else {
      nodes.push(...cands.map((c, i) => Wizard.candCard(c, i, false)));
    }

    const rejected = asList(st.rejected);
    const det = el('details', { class: 'rc-details cand-rejected' },
      el('summary', {}, `Отклонено кандидатов: ${rejected.length} — почему`));
    if (!rejected.length) {
      det.appendChild(el('div', { class: 'tiny muted', style: 'padding:8px 0' },
        'Ни одна ручка не отброшена.'));
    } else {
      rejected.slice(0, 200).forEach((c) => det.appendChild(Wizard.candCard(c, -1, true)));
      if (rejected.length > 200) {
        det.appendChild(el('div', { class: 'tiny muted' },
          `…и ещё ${rejected.length - 200}`));
      }
    }
    nodes.push(det);

    if (st.stoppedReason) {
      nodes.push(el('div', { class: 'tiny muted', style: 'margin-top:10px' },
        'Разведка остановлена: ' + String(st.stoppedReason)));
    }
    const robots = asObj(st.robots);
    if (Object.keys(robots).length) {
      const blocked = asList(robots.blocked);
      nodes.push(el('div', { class: 'tiny muted' },
        `robots.txt: ${robots.allowed ? 'разрешает обход' : 'запрещает часть путей'}`
        + (blocked.length ? ` · заблокировано путей: ${blocked.length}` : '')));
    }
    asList(st.errors).forEach((e) => nodes.push(
      el('div', { class: 'tiny', style: 'color:var(--danger)' }, 'Ошибка: ' + String(e))));
    return el('div', {}, ...nodes);
  },

  candCard(c, index, isRejected) {
    const reasons = asList(c.reasons);
    const cats = asList(c.categories);
    const score = c.score;
    const cr = asObj(Wizard.st.criteria);
    const th = NUM.format(cr.accept_threshold ?? 250);
    const homoMin = Number(cr.min_homogeneity ?? 60);
    const accepted = String(c.verdict) === 'accept';
    const onPick = isRejected ? null : () => Wizard.pickCandidate(index);
    const card = el('div', {
      class: 'cand' + (isRejected ? ' rejected' : ' accepted'),
      role: isRejected ? undefined : 'button',
      tabindex: isRejected ? '-1' : '0',
      'aria-label': isRejected ? undefined : ('Выбрать кандидата ' + String(c.url || '')),
      onclick: onPick || undefined,
      onkeydown: onPick ? (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onPick(); } } : undefined,
    },
      el('div', { class: 'row tight' },
        el('span', { class: 'mono cand-url' }, short(c.url, 150)),
        el('div', { class: 'spacer' }),
        score != null ? el('span', {
          class: 'score-badge' + (accepted ? ' hi' : ' mid'),
          title: `Оценка пригодности против порога ${th}`,
        }, 'оценка ' + NUM.format(score, 0) + ' / ' + th) : null),
      el('div', { class: 'row tight', style: 'margin-top:5px;flex-wrap:wrap' },
        c.source ? el('span', { class: 'chip', title: 'Где найден этот адрес' },
          'откуда: ' + short(c.source, 60)) : null,
        c.records_count != null || c.records != null
          ? el('span', { class: 'pill info' }, `записей: ${NUM.format(c.records_count ?? c.records)}`) : null,
        c.homogeneity != null && Number(c.records) > 0 ? el('span', {
          class: 'pill ' + (Number(c.homogeneity) >= homoMin ? 'ok' : 'crit'),
          title: 'Доля записей с общим набором полей: у выдачи API она почти 100 %',
        }, `похожих: ${NUM.format(c.homogeneity, 0)} %`) : null,
        c.status ? el('span', { class: 'pill ' + (Number(c.status) < 400 ? 'ok' : 'crit') },
          'HTTP ' + c.status) : null,
        c.content_type ? el('span', { class: 'tiny muted mono' }, String(c.content_type)) : null,
        c.verdict ? el('span', {
          class: 'pill ' + (c.verdict === 'accept' ? 'ok' : 'crit'),
        }, c.verdict === 'accept' ? 'принят' : 'отклонён') : null),
      cats.length ? el('div', { class: 'row tight', style: 'margin-top:6px;flex-wrap:wrap' },
        cats.map((x) => el('span', { class: 'chip cat-chip' }, String(x)))) : null,
      reasons.length ? el('ul', { class: 'cand-reasons' },
        reasons.map((r) => el('li', { class: 'note ' + (isRejected ? 'warn' : 'info') }, String(r)))) : null);
    return card;
  },

  pickCandidate(index) {
    const c = asList(Wizard.st.candidates)[index];
    if (!c) { toast('Кандидат не найден', true); return; }
    const spec = asObj(c.spec);
    if (!Object.keys(spec).length) { toast('У кандидата нет готовой спеки', true); return; }
    Object.assign(Wizard.st, {
      spec, report: asObj(c.report), validation: asObj(c.validation),
      url: spec.url || c.url || '', key: spec.key || c.key || '',
      title: spec.title || c.title || '', external: !!spec.external,
    });
    Wizard.syncSpecToForm();
    Wizard.goStep(3);
    toast('Спек кандидата подставлен — проверьте поля');
  },

  /* ── ШАГ 3: спека ───────────────────────────────────────────────────────── */
  stepSpec() {
    Wizard.syncSpecToForm();
    const st = Wizard.st;
    const nodes = [
      el('div', { class: 'row tight', style: 'flex-wrap:wrap' },
        el('span', { class: 'pill info' }, `полей: ${Object.keys(asObj(st.spec)).length}`),
        el('div', { class: 'spacer' }),
        el('button', {
          class: 'sm', type: 'button', id: 'wizJsonToggle', 'aria-expanded': st.showJson ? 'true' : 'false',
          onclick: () => { Wizard.toggleJson(); },
        }, st.showJson ? 'Скрыть JSON' : 'Показать/править JSON'),
        el('button', {
          class: 'sm', type: 'button', onclick: () => Wizard.revalidate(),
        }, '↻ Перепроверить на живом ответе')),
      el('p', { class: 'tiny muted', style: 'margin-top:8px' },
        'Форма — это и есть спека: то, что вы здесь правите, уедет в файл источника. '
        + 'Технические имена полей оставлены как в спеке (data_path и т.п.), '
        + 'чтобы совпадали с документацией и с JSON.'),
      el('div', { class: 'field-row wiz-external' },
        el('label', { class: 'inline check-line' },
          el('input', {
            type: 'checkbox', id: 'wizExternal', checked: st.external ? '' : null,
            onchange: (e) => {
              st.external = e.target.checked;
              if (st.spec) st.spec.external = st.external;
              Wizard.save();
            },
          }),
          'Внешний источник (не смешивать с Redcat; хранится в config/sources_external)'),
        el('span', { class: 'tiny muted' },
          'Единственный переключатель «внешний»: он же решает, в какую папку ляжет файл.')),
    ];

    if (st.showJson) nodes.push(Wizard.jsonBlock());
    nodes.push(el('div', { class: 'wiz-form', id: 'wizForm' }, WIZ_FIELDS.map((f) => Wizard.fieldRow(f))));

    const why = Wizard.reportBlock();
    if (why) nodes.push(why);
    const val = Wizard.validationBlock();
    if (val) nodes.push(val);

    nodes.push(el('div', { class: 'row', style: 'margin-top:14px;flex-wrap:wrap' },
      el('button', { class: 'sm', type: 'button', onclick: () => Wizard.goStep(2) }, '← Назад'),
      el('button', {
        class: 'primary', type: 'button', onclick: () => Wizard.toSample(),
      }, 'Дальше: пример записей →')));
    return el('div', {}, ...nodes);
  },

  fieldRow(f) {
    const spec = asObj(Wizard.st.spec);
    const v = spec[f.key];
    const id = 'wf_' + f.key;
    let input;
    if (f.type === 'select') {
      input = el('select', {
        id, 'aria-label': f.label,
        onchange: (e) => Wizard.setField(f, e.target.value),
      }, f.options.map((o) => el('option', {
        value: o, selected: String(v ?? o === '' ? '' : v) === String(o) ? '' : null,
      }, o === '' ? '— авто —' : o)));
      /* выбранное значение может отсутствовать в списке (например next_link) */
      if (v != null && !f.options.map(String).includes(String(v))) {
        input.appendChild(el('option', { value: String(v), selected: '' }, String(v) + ' (из спеки)'));
        input.value = String(v);
      }
    } else if (f.type === 'bool') {
      input = el('input', {
        id, type: 'checkbox', checked: v ? '' : null,
        onchange: (e) => Wizard.setField(f, e.target.checked),
      });
    } else if (f.type === 'json') {
      input = el('textarea', {
        id, rows: '3', spellcheck: 'false', class: 'mono',
        'aria-label': f.label, value: '',
        onblur: (e) => Wizard.setField(f, e.target.value),
      });
      input.value = (v && typeof v === 'object' && Object.keys(v).length)
        ? JSON.stringify(v, null, 2) : '';
    } else if (f.type === 'path' || f.type === 'list') {
      input = el('input', {
        id, type: 'text', spellcheck: 'false', class: 'mono',
        'aria-label': f.label, value: asList(v).join(', '),
        placeholder: f.type === 'path' ? 'data' : 'field_a, field_b',
        onblur: (e) => Wizard.setField(f, e.target.value),
      });
    } else if (f.type === 'number') {
      input = el('input', {
        id, type: 'number', step: 'any', 'aria-label': f.label,
        value: v === null || v === undefined ? '' : String(v),
        onblur: (e) => Wizard.setField(f, e.target.value),
      });
    } else {
      input = el('input', {
        id, type: 'text', spellcheck: 'false', 'aria-label': f.label,
        value: v === null || v === undefined ? '' : String(v),
        onblur: (e) => Wizard.setField(f, e.target.value),
      });
    }
    const wrap = el('div', { class: 'field-row' },
      el('label', { class: 'field', for: id }, f.label + (f.req ? ' *' : ''), input),
      f.hint ? el('div', { class: 'tiny muted' }, f.hint) : null);
    if (f.show) wrap.dataset.showIf = f.show;
    return wrap;
  },

  setField(f, raw) {
    const spec = Wizard.st.spec || (Wizard.st.spec = Wizard.blankSpec());
    if (f.type === 'json') {
      const t = String(raw || '').trim();
      if (!t) { spec[f.key] = {}; }
      else {
        try { spec[f.key] = JSON.parse(t); }
        catch (e) {
          toast('«' + f.label + '»: не JSON, не сохраняю (' + e.message + ')', true);
          Wizard.st.jsonError = f.label + ': ' + e.message;
        }
      }
    } else if (f.type === 'path' || f.type === 'list') {
      spec[f.key] = String(raw || '').split(/[,\n]/).map((s) => s.trim()).filter(Boolean);
    } else if (f.type === 'number') {
      spec[f.key] = raw === '' || raw === null ? null : (isNaN(+raw) ? raw : +raw);
    } else if (f.type === 'bool') {
      spec[f.key] = !!raw;
    } else {
      spec[f.key] = raw === undefined ? '' : String(raw);
    }
    if (f.key === 'key') Wizard.st.key = spec.key || '';
    if (f.key === 'title') Wizard.st.title = spec.title || '';
    if (f.key === 'url') Wizard.st.url = spec.url || '';
    if (f.key === 'fetch_mode') Wizard.st.mode = spec.fetch_mode || 'http';
    if (f.key === 'external') Wizard.st.external = !!spec.external;
    Wizard.st.jsonText = Wizard.prettyJson();
    Wizard.save();
    Wizard.refreshJsonArea();
    Wizard.applyVisibility();
  },

  prettyJson() {
    try { return JSON.stringify(Wizard.st.spec || {}, null, 2); }
    catch (e) { return '{}'; }
  },

  jsonBlock() {
    const ta = el('textarea', {
      id: 'wizJson', class: 'mono', rows: '18', spellcheck: 'false',
      'aria-label': 'Спека в формате JSON',
    });
    ta.value = Wizard.st.jsonText || Wizard.prettyJson();
    const box = el('div', { class: 'wiz-json', style: 'margin-top:12px' },
      el('div', { class: 'row tight' },
        el('b', {}, 'Спека как её видит сервер'),
        el('div', { class: 'spacer' }),
        el('button', {
          class: 'sm', type: 'button', onclick: () => Wizard.applyJson(),
        }, 'Применить JSON к форме'),
        el('button', {
          class: 'sm ghost', type: 'button',
          onclick: () => { Wizard.st.jsonText = Wizard.prettyJson(); Wizard.refreshJsonArea(); },
        }, '↺ Взять из формы')),
      el('div', { class: 'tiny muted', style: 'margin:6px 0' },
        'Двусторонняя связь: правка здесь перетирает форму, правка в форме — обновляет текст.'),
      ta,
      Wizard.st.jsonError ? el('div', {
        class: 'tiny', style: 'color:var(--danger)', role: 'alert',
      }, Wizard.st.jsonError) : null);
    return box;
  },

  toggleJson() {
    Wizard.st.showJson = !Wizard.st.showJson;
    if (Wizard.st.showJson) Wizard.st.jsonText = Wizard.prettyJson();
    Wizard.mount();
  },

  refreshJsonArea() {
    const ta = $('wizJson');
    if (ta && document.activeElement !== ta) ta.value = Wizard.st.jsonText || Wizard.prettyJson();
    const btn = $('wizJsonToggle');
    if (btn) {
      btn.textContent = Wizard.st.showJson ? 'Скрыть JSON' : 'Показать/править JSON';
      btn.setAttribute('aria-expanded', Wizard.st.showJson ? 'true' : 'false');
    }
  },

  applyJson() {
    const ta = $('wizJson');
    if (!ta) return;
    Wizard.st.jsonError = '';
    try {
      const obj = JSON.parse(ta.value || '{}');
      if (!obj || typeof obj !== 'object' || Array.isArray(obj)) {
        throw new Error('нужен объект { … }, а не список');
      }
      Wizard.st.spec = obj;
      Wizard.st.url = obj.url || Wizard.st.url;
      Wizard.st.key = obj.key || Wizard.st.key;
      Wizard.st.title = obj.title || Wizard.st.title;
      Wizard.st.external = !!obj.external;
      Wizard.st.mode = obj.fetch_mode === 'browser' ? 'browser' : 'http';
      Wizard.st.jsonText = ta.value;
      Wizard.goStep(3);
      toast('JSON применён к форме');
    } catch (e) {
      Wizard.st.jsonError = 'Разбор не удался: ' + e.message;
      Wizard.mount();
    }
  },

  applyVisibility() {
    const spec = asObj(Wizard.st.spec);
    const fmt = String(spec.format || 'json');
    const mode = String(spec.fetch_mode || 'http');
    document.querySelectorAll('.field-row[data-show-if]').forEach((row) => {
      const need = row.dataset.showIf;
      const on = need === 'xml' ? fmt === 'xml'
        : need === 'browser' ? mode === 'browser' : true;
      row.hidden = !on;
    });
  },

  syncSpecToForm() {
    Wizard.st.spec = asObj(Wizard.st.spec);
    if (!Object.keys(Wizard.st.spec).length) Wizard.st.spec = Wizard.blankSpec();
    if (Wizard.st.external != null) Wizard.st.spec.external = !!Wizard.st.external;
    Wizard.st.jsonText = Wizard.prettyJson();
    Wizard.st.jsonError = '';
  },

  async revalidate() {
    const spec = asObj(Wizard.st.spec);
    if (!spec.url) { toast('Нет URL — нечего проверять', true); return; }
    try {
      const r = await api.softPost('probe_spec', { spec, url: spec.url }, { timeout: 180000 });
      if (!r || r.ok === false) {
        toast((r && r.error) || 'Проверка не удалась', true);
        return;
      }
      Wizard.st.validation = asObj(r.validation || r);
      Wizard.st.report = asObj(r.report) && Object.keys(r.report).length ? r.report : Wizard.st.report;
      Wizard.save();
      Wizard.mount();
      toast('Проверка на живом ответе выполнена');
    } catch (e) { toast(e.message, true); }
  },

  goStep(n) {
    Wizard.st.step = n;
    Wizard.save();
    Wizard.mount();
    if (n === 4) Wizard.loadSample();
  },

  toSample() {
    const spec = asObj(Wizard.st.spec);
    const missing = ['key', 'url'].filter((k) => !String(spec[k] || '').trim());
    if (missing.length) {
      toast('Заполните: ' + (missing.includes('key') ? 'техническое имя (key)' : 'URL'), true);
      return;
    }
    if (!/^[A-Za-z][A-Za-z0-9_]*$/.test(String(spec.key || ''))) {
      toast('Техническое имя: латиница, цифры и «_», начинается с буквы', true);
      return;
    }
    Wizard.goStep(4);
  },

  /* ── блок «Почему так»: чем сервер объяснил свою спеку ─────────────────── */
  reportBlock() {
    const rep = asObj(Wizard.st.report);
    const notes = asList(rep.notes);
    const conf = rep.confidence;
    const pag = asObj(rep.pagination);
    if (!notes.length && conf == null && !Object.keys(pag).length) return null;
    const num = conf == null ? null : Math.round(Number(conf) * 100);
    const tone = num === null ? 'info' : num >= 70 ? 'ok' : num >= 45 ? 'warn' : 'crit';
    const lvlClass = { ok: 'ok', warn: 'warn', error: 'error', info: 'info' };
    const rows = notes.map((n) => el('div', {
      class: 'note ' + (lvlClass[n.level] || 'info'),
    },
      el('span', { class: 'note-kind mono' }, String(n.kind || '')),
      el('span', {}, String(n.text || ''))));
    return el('div', { class: 'wiz-why', style: 'margin-top:14px' },
      el('div', { class: 'row tight', style: 'flex-wrap:wrap' },
        el('h3', { style: 'margin:0' }, 'Почему спек получился таким'),
        num === null ? null : el('span', {
          class: 'score-badge score-' + tone, title: 'Уверенность авто-спеки',
        }, `уверенность ${num}%`),
        pag.style ? el('span', { class: 'pill info' }, 'пагинация: ' + pag.style) : null,
        pag.paginated != null ? el('span', {
          class: 'pill ' + (pag.paginated ? 'ok' : 'warn'),
        }, pag.paginated ? 'страницы различаются' : 'пагинация не подтверждена') : null),
      rows.length ? el('div', { style: 'margin-top:8px' }, rows)
        : el('div', { class: 'tiny muted', style: 'margin-top:6px' },
          'Замечаний нет — спек собран без сюрпризов.'),
      num !== null && num < 45 ? el('div', { class: 'note warn', style: 'margin-top:8px' },
        'Уверенность низкая: проверьте data_path, id_field и числовые поля, '
        + 'перед сохранением посмотрите пример записей на следующем шаге.') : null);
  },

  /* ── блок валидации: что парсер реально вытащил по этой спеке ──────────── */
  validationBlock() {
    const v = asObj(Wizard.st.validation);
    if (!Object.keys(v).length) {
      return el('div', { class: 'tiny muted', style: 'margin-top:12px' },
        'Валидация ещё не запускалась — нажмите «Перепроверить на живом ответе», '
        + 'пример записей появится на шаге 4.');
    }
    const pills = [
      el('span', { class: 'pill ' + (v.parse_ok ? 'ok' : 'crit') },
        v.parse_ok ? 'парсер читает ответ' : 'парсер не читает ответ'),
      el('span', { class: 'pill info' }, `записей: ${NUM.format(v.items_count || 0)}`),
      v.total_reported != null
        ? el('span', { class: 'pill info' }, `заявлено всего: ${NUM.format(v.total_reported)}`) : null,
      el('span', { class: 'pill info' }, `колонок: ${asList(v.columns).length}`),
      v.parse_error ? el('span', { class: 'pill crit' }, String(v.parse_error)) : null,
    ].filter(Boolean);
    const warns = asList(v.warnings);
    const checks = asList(v.checks);
    const lvlClass = { critical: 'error', warn: 'warn', warning: 'warn', info: 'info' };
    const cols = asList(v.columns);
    return el('div', { class: 'wiz-validation', style: 'margin-top:14px' },
      el('h3', {}, 'Проверка спеки на живом ответе'),
      el('div', { class: 'row tight', style: 'flex-wrap:wrap' }, pills),
      cols.length ? el('div', { class: 'row tight', style: 'margin-top:8px;flex-wrap:wrap' },
        cols.slice(0, 60).map((c) => el('span', { class: 'chip mono tiny' }, String(c)))) : null,
      warns.length ? el('div', { style: 'margin-top:10px' },
        warns.map((w) => el('div', {
          class: 'note ' + (lvlClass[w.level] || 'info'),
        },
          el('span', { class: 'note-kind mono' }, String(w.field || w.level || '')),
          el('span', {}, String(w.message || '')),
          w.advice ? el('span', { class: 'note-advice' }, ' → ' + String(w.advice)) : null))) : null,
      checks.length ? el('div', { class: 'tiny muted', style: 'margin-top:8px' },
        'Согласованность: ' + checks.map((c) => `${c.field}: ${c.message}`).join(' · ')) : null);
  },

  /* ── ШАГ 4: пример записей и сохранение ───────────────────────────────── */
  stepSample() {
    const spec = asObj(Wizard.st.spec);
    const rep = asObj(Wizard.st.report);
    const val = asObj(Wizard.st.validation);
    const sample = asList(rep.records_sample).length ? asList(rep.records_sample)
      : asList(val.sample);
    const conf = rep.confidence;
    const nodes = [
      el('div', { class: 'row tight', style: 'flex-wrap:wrap' },
        el('span', { class: 'chip mono' }, String(spec.key || '—')),
        spec.title ? el('span', {}, String(spec.title)) : null,
        el('span', { class: 'pill ' + (Wizard.st.external ? 'warn' : 'info') },
          Wizard.st.external ? 'внешний' : 'Redcat-пул'),
        conf == null ? null : el('span', {
          class: 'score-badge ' + (Number(conf) >= 0.7 ? 'score-ok'
            : Number(conf) >= 0.45 ? 'score-warn' : 'score-crit'),
        }, `уверенность ${Math.round(Number(conf) * 100)}%`),
        el('div', { class: 'spacer' }),
        el('button', {
          class: 'sm', type: 'button', onclick: () => Wizard.goStep(3),
        }, '← Править спеку'),
        el('button', {
          class: 'sm', type: 'button', onclick: (e) => Wizard.loadSample(e.currentTarget),
        }, '↻ Обновить пример')),
    ];

    if (conf != null && Number(conf) < 0.45) {
      nodes.push(el('div', { class: 'note warn', style: 'margin-top:10px' },
        'Низкая уверенность авто-спеки. Сохранить можно, но сначала сверьте пример '
        + 'записей ниже: если поля пустые или поехали — вернитесь на шаг «Спека».'));
    }

    nodes.push(el('div', { class: 'card soft', style: 'margin-top:12px' },
      el('h3', {}, 'Что реально выдаёт парсер по этой спеке'),
      el('div', { id: 'wizSampleBox' }, sample.length
        ? Wizard.sampleTable(sample)
        : el('div', { class: 'tiny muted' }, 'Пример ещё не получен — '
          + 'нажмите «Обновить пример».'))));

    nodes.push(el('div', { class: 'row tight', style: 'margin-top:12px;flex-wrap:wrap' },
      el('b', {}, 'Сохранить как:'),
      el('span', { class: 'mono tiny muted' },
        `${Wizard.st.external ? 'config/sources_external' : 'config/sources'}/${spec.key}.json`),
      el('label', { class: 'inline check-line' },
        el('input', {
          type: 'checkbox', id: 'wizOverwrite',
          checked: Wizard.st.sourceFile ? '' : null,
          disabled: Wizard.st.sourceFile ? '' : null,
        }),
        Wizard.st.sourceFile
          ? 'перезаписать существующий файл ' + Wizard.st.sourceFile
          : 'новый файл источника')));

    if (Wizard.st.saveErrors.length) {
      nodes.push(el('div', { class: 'err-box', role: 'alert', style: 'margin-top:12px' },
        el('div', { class: 'err-title' }, '⚠ Сервер не принял спеку'),
        ...Wizard.st.saveErrors.map((e) => el('div', { class: 'err-text' }, String(e)))));
    }
    if (Wizard.st.saveWarnings.length) {
      nodes.push(el('div', { style: 'margin-top:10px' },
        ...Wizard.st.saveWarnings.map((w) => el('div', { class: 'note warn' }, String(w)))));
    }

    if (Wizard.st.saved) {
      nodes.push(el('div', { class: 'card soft', style: 'margin-top:12px' },
        el('div', { class: 'row tight', style: 'flex-wrap:wrap' },
          el('span', { class: 'pill ok' }, '✓ сохранено: ' + String(Wizard.st.saved.file)),
          el('span', { class: 'tiny muted' }, 'Источник подхвачен без перезапуска сервера.'),
          el('div', { class: 'spacer' }),
          el('button', {
            class: 'primary sm', type: 'button',
            onclick: (e) => Wizard.runSource(e.currentTarget),
          }, '▶ Собрать только его'),
          el('button', {
            class: 'sm', type: 'button', onclick: () => Router.go('collect'),
          }, 'К запускам'),
          el('button', {
            class: 'sm ghost', type: 'button', onclick: () => { Wizard.hardReset(); Router.go('sources'); },
          }, 'Готово'))));
    } else {
      nodes.push(el('div', { class: 'row', style: 'margin-top:14px;flex-wrap:wrap' },
        el('button', {
          class: 'primary', type: 'button', id: 'wizSaveBtn',
          onclick: (e) => Wizard.saveSource(e.currentTarget),
        }, 'Сохранить источник')));
    }
    /* пример уже отрисован выше, если он у нас есть */
    return el('div', {}, ...nodes);
  },

  sampleTable(rows) {
    const first = asObj(rows[0]);
    const cols = Object.keys(first);
    if (!cols.length) {
      return el('div', { class: 'tiny muted' }, 'Записи есть, но поля не читаются как словарь.');
    }
    const shown = cols.slice(0, 12);
    const body = rows.slice(0, 5).map((r) => {
      const o = asObj(r);
      const row = {};
      shown.forEach((c) => {
        const v = o[c];
        row[c] = (v && typeof v === 'object') ? JSON.stringify(v) : v;
      });
      return row;
    });
    return el('div', {},
      renderTable(shown, body, { max: 42 }),
      el('div', { class: 'tiny muted', style: 'margin-top:6px' },
        `Показаны ${body.length} из ${rows.length} записей пробы, `
        + `полей: ${shown.length} из ${cols.length}.`));
  },

  async loadSample(btn) {
    const spec = asObj(Wizard.st.spec);
    if (!spec.url) { toast('Нет URL — пример не получить', true); return; }
    const box = $('wizSampleBox');
    if (box) box.replaceChildren(UI.skeleton('table', 4));
    Wizard.setBusy(btn, true, 'Читаю живой ответ…');
    try {
      const r = await api.softPost('spec_autogen', {
        url: spec.url, key: spec.key, title: spec.title,
        pagination_style: spec.pagination_strategy || 'auto',
        fetch_mode: spec.fetch_mode || 'http',
        browser_wait_for: spec.browser_wait_for || '',
        browser_wait_ms: spec.browser_wait_ms || 0,
      }, { timeout: 180000 });
      if (!r || r.ok === false) {
        if (box) box.replaceChildren(UI.errorBox(new Error((r && r.error)
          || 'Живой ответ не получен'), () => Wizard.loadSample(btn)));
        return;
      }
      const rep = asObj(r.report);
      Wizard.st.report = Object.keys(rep).length ? rep : Wizard.st.report;
      Wizard.st.validation = asObj(r.validation);
      Wizard.save();
      const sample = asList(rep.records_sample).length ? asList(rep.records_sample)
        : asList(asObj(r.validation).sample);
      if (box) {
        box.replaceChildren(sample.length ? Wizard.sampleTable(sample)
          : UI.empty({ icon: '📭', text: 'Парсер не вернул записей по этой спеке.' }));
      }
      toast('Пример обновлён');
    } catch (e) {
      if (box) box.replaceChildren(UI.errorBox(e, () => Wizard.loadSample(btn)));
    } finally {
      Wizard.setBusy(btn, false);
    }
  },

  async saveSource(btn) {
    const spec = Wizard.specFromForm();
    const problems = Wizard.validateLocally(spec);
    if (problems.length) {
      Wizard.st.saveErrors = problems;
      Wizard.st.saveWarnings = [];
      Wizard.mount();
      toast('Спека не готова: ' + problems[0], true);
      return;
    }
    Wizard.setBusy(btn, true, 'Сохраняю…');
    try {
      const r = await api.softPost('source_save', { spec, external: !!Wizard.st.external },
        { timeout: 60000 });
      if (!r || r.ok === false) {
        Wizard.st.saveErrors = asList(r && r.errors).length
          ? asList(r.errors) : [String((r && r.error) || 'Сервер отклонил спеку')];
        Wizard.st.saveWarnings = [];
        Wizard.st.saved = null;
        Wizard.mount();
        return;
      }
      Wizard.st.saveErrors = [];
      Wizard.st.saveWarnings = asList(r.warnings);
      Wizard.st.saved = { file: r.file, external: r.external };
      Wizard.st.sourceFile = r.file || Wizard.st.sourceFile;
      await App.loadMeta();
      Wizard.mount();
      toast('Источник сохранён: ' + r.file);
    } catch (e) {
      Wizard.st.saveErrors = [e.message];
      Wizard.mount();
    } finally {
      Wizard.setBusy(btn, false);
    }
  },

  async runSource(btn) {
    const key = asObj(Wizard.st.spec).key;
    if (!key) { toast('Нет технического имени', true); return; }
    Wizard.setBusy(btn, true, 'Запускаю…');
    try {
      await App.startRun({ only: [key] });
    } finally {
      Wizard.setBusy(btn, false);
    }
  },

  /* Форма уже пишет в Wizard.st.spec при каждой правке; здесь только
     доводим до JSON-готового вида и подставляем external из переключателя. */
  specFromForm() {
    const spec = JSON.parse(JSON.stringify(asObj(Wizard.st.spec)));
    spec.external = !!Wizard.st.external;
    if (!spec.key) spec.key = Wizard.st.key || '';
    if (!spec.url) spec.url = Wizard.st.url || '';
    if (Wizard.st.title && !spec.title) spec.title = Wizard.st.title;
    ['data_path', 'total_path', 'next_link_path', 'cursor_path', 'numeric_fields',
      'group_fields', 'track_fields', 'required_fields', 'positive_fields'].forEach((k) => {
      if (spec[k] != null && !Array.isArray(spec[k])) spec[k] = asList(spec[k]);
    });
    ['derived', 'mapping', 'headers', 'cross_check'].forEach((k) => {
      if (spec[k] != null && typeof spec[k] !== 'object') spec[k] = {};
    });
    spec.enabled = spec.enabled !== false;
    return spec;
  },

  validateLocally(spec) {
    const bad = [];
    if (!/^[A-Za-z][A-Za-z0-9_]*$/.test(String(spec.key || ''))) {
      bad.push('key: латиница, цифры и «_», начинается с буквы');
    }
    if (!/^https?:\/\//i.test(String(spec.url || ''))) {
      bad.push('url: нужен полный адрес, начиная с https://');
    }
    if (spec.format && !['json', 'xml', 'html'].includes(String(spec.format))) {
      bad.push(`format: «${spec.format}» неизвестен (json / xml / html)`);
    }
    ['data_path', 'total_path', 'next_link_path', 'cursor_path'].forEach((k) => {
      if (spec[k] != null && !Array.isArray(spec[k])) bad.push(`${k}: должен быть списком`);
    });
    ['derived', 'mapping', 'headers'].forEach((k) => {
      if (spec[k] != null && (typeof spec[k] !== 'object' || Array.isArray(spec[k]))) {
        bad.push(`${k}: должен быть объектом { … }`);
      }
    });
    if (Wizard.st.jsonError) bad.push('JSON-правка не применена: ' + Wizard.st.jsonError);
    const dp = asList(spec.data_path).join('.');
    if (String(spec.url).length && !dp && String(spec.format || 'json') === 'json') {
      bad.push('data_path пуст: парсер не знает, где в ответе список записей');
    }
    return bad;
  },

  setBusy(btn, on, label) {
    if (!btn) return;
    if (on) {
      btn.dataset.prevLabel = btn.textContent;
      btn.disabled = true;
      btn.setAttribute('aria-busy', 'true');
      btn.textContent = label || 'Работаю…';
    } else {
      btn.disabled = false;
      btn.removeAttribute('aria-busy');
      if (btn.dataset.prevLabel) btn.textContent = btn.dataset.prevLabel;
    }
  },
};

window.Wizard = Wizard;