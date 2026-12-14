/* redcat/web/static/scan_sources.js — раздел «Сканер источников».

   Отдельная поверхность от «Сканера сайтов»: там ищут адреса API на чужом
   сайте, здесь прогоняют уже описанные источники тем же парсером, что и
   полный сбор, но:
     • только по отмеченным источникам;
     • ничего не пишут в базы (только чтение);
     • результат каждого источника показывают сразу, как он готов —
       счётчики, ошибку и первые строки нормализованных данных.

   Живой канал — SSE (`scan:*`). Если он молчит, раздел сам опрашивает
   /api/scan_sources_result?since=… — события идут с номерами, поэтому
   дубли отсекаются, а пропущенное не теряется.

   Глобальные хелперы ($, el, esc, api, UI, toast, short, fmtNum, asList,
   asObj, renderTable, progressBar) дают ui.js/charts.js, как и для scan.js. */

const SS = {
  sources: [],
  loaded: false,
  loadError: '',
  selected: new Set(),
  preview: 20,
  workers: 4,
  filter: '',
  job: '',
  state: '',
  totalSources: 0,
  running: false,
  stopping: false,
  lastSeq: 0,
  seen: new Set(),
  events: [],
  byKey: {},
  counts: {},
  planWarnings: [],
  error: '',
  timer: null,
  resumed: false,
  schedule: {
    loaded: false,
    loading: false,
    saving: false,
    enabled: false,
    time: '08:00',
    days: 'daily',
    cron: '',
    cron_text: '',
    cron_error: '',
    next_run: '',
    last_run: '',
    last_result: {},
    error: '',
  },
};

const SS_DAYS = {
  daily: { label: 'каждый день', cron: '*' },
  weekdays: { label: 'по будням', cron: '1-5' },
  weekend: { label: 'по выходным', cron: '6,7' },
};

function ssWhen(value) {
  return String(value || '').replace('T', ' ').slice(0, 16);
}

const SourceScan = {
  /* ── маршрутизация ─────────────────────────────────────────────────── */
  route() {
    SourceScan.mount();
    SourceScan.loadSchedule(true);
    if (!SS.loaded) SourceScan.loadSources();
    else if (!SS.resumed) SourceScan.resumeLast();
  },

  boot() {
    SourceScan.mount();
  },

  stop() {
    if (SS.timer) { clearTimeout(SS.timer); SS.timer = null; }
  },

  /* ── источники: список для чекбоксов ───────────────────────────────── */
  async loadSources() {
    SS.loadError = '';
    SourceScan.mount();
    try {
      const r = await api.softGet('sources', {}, { timeout: 60000 });
      SS.sources = asList(r.items);
      if (r.error) SS.loadError = String(r.error);
    } catch (e) {
      SS.loadError = String((e && e.message) || e);
    }
    SS.loaded = !SS.loadError;
    SourceScan.mount();
    if (SS.loaded) SourceScan.resumeLast();
  },

  /* ── каркас раздела ────────────────────────────────────────────────── */
  mount() {
    const root = $('sourceScanRoot');
    if (!root) return;
    SourceScan.stop();
    root.replaceChildren(
      SourceScan.form(),
      SourceScan.scheduleCard(),
      SourceScan.statusCard(),
      el('div', { class: 'stack', id: 'ssStream' }));
    SourceScan.renderEvents();
    SourceScan.renderSummary();
    SourceScan.renderSchedule();
    SourceScan.applyFilter();
    if (SS.running) SourceScan.poll();
    if (!SS.schedule.loaded && !SS.schedule.loading) SourceScan.loadSchedule();
  },

  form() {
    if (SS.loadError) {
      return el('div', { class: 'card' }, UI.errorBox(
        new Error(SS.loadError), () => SourceScan.loadSources(),
        'Список источников не прочитан'));
    }
    if (!SS.sources.length) {
      return el('div', { class: 'card' }, UI.empty({
        icon: '🔌',
        title: SS.loaded ? 'Источников нет' : 'Загружаю список источников…',
        text: SS.loaded
          ? 'В папках sources/ и sources_external/ нет описаний — сканировать нечего. '
            + 'Добавьте источник через мастер.'
          : 'Читаю spec-файлы.',
      }));
    }

    const btnGo = el('button', {
      id: 'ssGo', class: 'primary', type: 'button',
      onclick: () => SourceScan.start(),
    }, '▶ Сканировать выбранные');
    const btnStop = el('button', {
      id: 'ssStop', type: 'button', onclick: () => SourceScan.requestStop(),
    }, '⏹ Остановить');

    const filter = el('input', {
      id: 'ssFilter', class: 'grow', placeholder: 'фильтр по ключу или названию',
      value: SS.filter,
      oninput: (e) => { SS.filter = e.target.value.trim().toLowerCase(); SourceScan.applyFilter(); },
    });

    const preview = el('select', {
      id: 'ssPreview', 'aria-label': 'Строк в предпросмотре',
      title: 'Сколько первых строк показывать по каждому источнику',
      onchange: (e) => { SS.preview = Number(e.target.value) || 0; },
    }, ...[0, 10, 20, 50, 100].map((n) => el('option', {
      value: String(n), selected: SS.preview === n ? 'selected' : null,
    }, n ? `${n} строк` : 'без строк')));

    const workers = el('select', {
      id: 'ssWorkers', 'aria-label': 'Сколько источников одновременно',
      title: 'Сколько источников сканер тянет параллельно',
      onchange: (e) => { SS.workers = Number(e.target.value) || 4; },
    }, ...[1, 2, 4, 8].map((n) => el('option', {
      value: String(n), selected: SS.workers === n ? 'selected' : null,
    }, `${n} пар.`)));

    const list = el('div', {
      id: 'ssList', style: 'max-height:340px;overflow:auto;margin-top:10px;'
        + 'border:1px solid var(--line);border-radius:8px;padding:6px 8px',
    }, ...SS.sources.map((s) => SourceScan.sourceRow(s)));

    const card = el('div', { class: 'card' },
      el('div', { class: 'row tight', style: 'flex-wrap:wrap;gap:8px' },
        el('b', {}, 'Что проверяем'),
        el('span', { class: 'pill info', id: 'ssSelCount' }, `выбрано ${SS.selected.size}`),
        el('div', { class: 'spacer' }),
        el('button', { class: 'sm ghost', type: 'button', onclick: () => SourceScan.selectAll(true) },
          'все'),
        el('button', { class: 'sm ghost', type: 'button', onclick: () => SourceScan.selectAll(false) },
          'ничего')),
      el('div', { class: 'row tight', style: 'margin-top:8px;flex-wrap:wrap;gap:8px' },
        filter, preview, workers, btnGo, btnStop),
      list,
      el('p', { class: 'tiny muted', style: 'margin-top:8px' },
        'Сканер только читает: базы источников и снимки не перезаписываются. '
        + 'Наружу уходят те же GET-запросы, что у полного сбора. '
        + 'Дробящиеся источники (например, apartments) лучше брать вместе с '
        + 'родителем — иначе дочерний возьмёт статический список значений.'),
      el('p', { class: 'tiny muted' },
        'Остановка действует между источниками: текущий запрос дожидаемся, '
        + 'новые не начинаются.'));
    card._ssGo = btnGo;
    card._ssStop = btnStop;
    return card;
  },

  /* ── расписание: «каждый день в 08:00» ────────────────────────────── */
  scheduleCard() {
    const on = el('input', {
      type: 'checkbox', id: 'ssSchedOn',
      checked: SS.schedule.enabled ? 'checked' : null,
      onchange: () => SourceScan.renderSchedule(),
    });
    const time = el('input', {
      type: 'time', id: 'ssSchedTime', value: SS.schedule.time || '08:00',
      'aria-label': 'Время проверки', style: 'width:110px',
    });
    const days = el('select', {
      id: 'ssSchedDays', 'aria-label': 'Дни проверки',
    }, ...Object.keys(SS_DAYS).map((key) => el('option', {
      value: key,
      selected: SS.schedule.days === key ? 'selected' : null,
    }, SS_DAYS[key].label)));
    const btn = el('button', {
      id: 'ssSchedBtn', class: 'primary', type: 'button',
      onclick: () => SourceScan.saveSchedule(),
    }, 'Сохранить расписание');

    return el('div', { class: 'card', id: 'ssSchedule' },
      el('div', { class: 'row tight', style: 'flex-wrap:wrap;gap:8px' },
        el('b', {}, 'По расписанию'),
        el('span', { class: 'pill info', id: 'ssSchedPill' }, '…'),
        el('div', { class: 'spacer' }),
        el('span', { class: 'tiny muted', id: 'ssSchedNext' }, '')),
      el('div', { class: 'row tight',
        style: 'margin-top:8px;flex-wrap:wrap;gap:8px' },
        el('label', { class: 'inline',
          style: 'display:flex;align-items:center;gap:6px' },
          on, el('span', {}, 'проверять все источники')),
        time, days, btn),
      el('p', { class: 'tiny muted', id: 'ssSchedInfo',
        style: 'margin-top:8px' }, ''),
      el('p', { class: 'tiny muted', id: 'ssSchedLast' }, ''),
      el('p', { class: 'note crit', id: 'ssSchedErr', hidden: '' }, ''));
  },

  renderSchedule() {
    const s = SS.schedule;
    const pill = $('ssSchedPill');
    if (!pill) return;
    if (s.loading) {
      pill.className = 'pill info'; pill.textContent = 'загружаю…';
    } else if (s.error) {
      pill.className = 'pill crit'; pill.textContent = 'расписание не прочитано';
    } else if (s.enabled) {
      pill.className = 'pill ok'; pill.textContent = 'включено';
    } else {
      pill.className = 'pill info'; pill.textContent = 'выключено';
    }

    const on = $('ssSchedOn');
    if (on) on.checked = !!s.enabled;
    const time = $('ssSchedTime');
    if (time && document.activeElement !== time) time.value = s.time || '08:00';
    const days = $('ssSchedDays');
    if (days) {
      days.value = SS_DAYS[s.days] ? s.days : 'daily';
      days.disabled = !!s.saving || !!s.loading;
    }
    const btn = $('ssSchedBtn');
    if (btn) btn.disabled = !!s.saving || !!s.loading;

    const next = $('ssSchedNext');
    if (next) {
      const bits = [];
      if (s.enabled) {
        if (s.cron_text) bits.push(s.cron_text);
        if (s.next_run) bits.push('следующий: ' + ssWhen(s.next_run));
      } else {
        bits.push('по расписанию не запускается');
      }
      next.textContent = bits.join(' · ');
    }
    const info = $('ssSchedInfo');
    if (info) {
      info.textContent = 'Проверка идёт, только пока запущена студия. Пропущенное '
        + 'время (до 8 суток) догоняется при следующем запуске. В базы ничего '
        + 'не пишется — свежий сбор это отдельная задача «Данные RedCat» в Хабе.';
    }
    const last = $('ssSchedLast');
    if (last) {
      const lr = asObj(s.last_result);
      const counts = asObj(lr.counts);
      const bits = [];
      if (s.last_run) bits.push('последняя: ' + ssWhen(s.last_run));
      if (lr.state) bits.push(String(lr.state === 'done' ? 'завершена' : lr.state));
      if (lr.sources) bits.push(`источников: ${lr.sources}`);
      if (counts.done) bits.push(`собрано: ${counts.done}`);
      if (counts.failed) bits.push(`ошибок: ${counts.failed}`);
      if (counts.rows) bits.push(`строк: ${fmtNum(counts.rows)}`);
      if (lr.error) bits.push(String(lr.error));
      last.textContent = bits.join(' · ');
    }
    const err = $('ssSchedErr');
    if (err) {
      err.hidden = !s.error;
      err.textContent = s.error || '';
    }
  },

  async loadSchedule(force) {
    const s = SS.schedule;
    if (s.loading) return;
    if (s.loaded && !force) { SourceScan.renderSchedule(); return; }
    s.loading = true;
    s.error = '';
    SourceScan.renderSchedule();
    try {
      const r = await api.softGet('hub', {}, { timeout: 30000 });
      const job = asList(r.jobs).find((j) => String(j.key) === 'scan_sources');
      if (!job) {
        s.loaded = false;
        s.error = 'Задача расписания не найдена — перезапустите студию, '
          + 'чтобы появилась задача «🌊 Сканер источников» в Хабе.';
      } else {
        s.enabled = !!job.enabled;
        s.cron = String(job.cron || '');
        s.cron_text = String(job.cron_text || '');
        s.cron_error = String(job.cron_error || '');
        s.next_run = String(job.next_run || '');
        s.last_run = String(job.last_run || '');
        s.last_result = asObj(job.last_result);
        const parsed = SourceScan.parseCron(s.cron);
        if (parsed) {
          s.time = parsed.time;
          if (parsed.days) s.days = parsed.days;
        }
        if (s.cron_error) {
          s.error = 'Расписание сохранено, но не читается: ' + s.cron_error;
        }
        s.loaded = true;
      }
    } catch (e) {
      s.loaded = false;
      s.error = 'Статус расписания не прочитан: '
        + String((e && e.message) || e);
    } finally {
      s.loading = false;
      SourceScan.renderSchedule();
    }
  },

  parseCron(cron) {
    const parts = String(cron || '').trim().split(/\s+/);
    if (parts.length !== 5) return null;
    const [minute, hour, dom, month, dow] = parts;
    if (!/^\d{1,2}$/.test(minute) || !/^\d{1,2}$/.test(hour)) return null;
    if (dom !== '*' || month !== '*') return null;
    if (Number(minute) > 59 || Number(hour) > 23) return null;
    const time = `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`;
    let days = '';
    if (dow === '*') days = 'daily';
    else if (dow === '1-5') days = 'weekdays';
    else if (['6,7', '0,6', '6', '0', '7'].includes(dow)) days = 'weekend';
    return { time, days };
  },

  async saveSchedule() {
    const s = SS.schedule;
    const on = !!($('ssSchedOn') && $('ssSchedOn').checked);
    const time = String(($('ssSchedTime') || {}).value || '08:00').trim();
    const days = String(($('ssSchedDays') || {}).value || 'daily');
    const m = time.match(/^(\d{1,2}):(\d{2})$/);
    if (!m || Number(m[1]) > 23 || Number(m[2]) > 59) {
      toast('Укажите время в формате ЧЧ:ММ', true);
      return;
    }
    const day = SS_DAYS[days] || SS_DAYS.daily;
    const cron = `${Number(m[2])} ${Number(m[1])} * * ${day.cron}`;
    s.saving = true;
    s.error = '';
    SourceScan.renderSchedule();
    try {
      const r = await api.softPost('hub_job_save', {
        key: 'scan_sources', enabled: on, cron,
      }, { timeout: 30000 });
      if (!r || !r.ok) {
        s.error = String((r && r.error) || 'Расписание не сохранено');
        toast(s.error, true);
        return;
      }
      toast(on ? `Включено: ${day.label} в ${time}` : 'Расписание выключено');
      s.loaded = false;
      await SourceScan.loadSchedule(true);
    } catch (e) {
      s.error = String((e && e.message) || e);
      toast(s.error, true);
    } finally {
      s.saving = false;
      SourceScan.renderSchedule();
    }
  },

  sourceRow(s) {
    const key = String(s.key || '');
    const parked = s.enabled === false;
    const cb = el('input', {
      type: 'checkbox', value: key,
      disabled: parked ? 'disabled' : null,
      checked: SS.selected.has(key) ? 'checked' : null,
      onchange: (e) => {
        if (e.target.checked) SS.selected.add(key); else SS.selected.delete(key);
        SourceScan.syncControls();
      },
    });
    const row = el('label', {
      class: 'inline', 'data-key': key, 'data-enabled': parked ? '0' : '1',
      'data-text': (key + ' ' + (s.title || '')).toLowerCase(),
      style: 'display:flex;align-items:center;gap:7px;padding:4px 2px'
        + (parked ? ';opacity:.55' : ''),
    }, cb,
      el('span', {}, s.title ? String(s.title) : key),
      el('span', { class: 'mono tiny muted' }, key),
      s.external ? el('span', { class: 'pill info' }, 'внешний') : null,
      parked ? el('span', { class: 'pill info',
        title: 'Описание в каталоге есть, но в сбор не входит: enabled: false '
          + 'или спек не прошёл проверку' },
        'выключен') : null);
    return row;
  },

  applyFilter() {
    document.querySelectorAll('#ssList [data-key]').forEach((row) => {
      const t = String(row.getAttribute('data-text') || '');
      row.style.display = (!SS.filter || t.includes(SS.filter)) ? 'flex' : 'none';
    });
  },

  selectAll(on) {
    const visible = [];
    document.querySelectorAll('#ssList [data-key]').forEach((row) => {
      if (row.style.display === 'none') return;
      // «все» — это все проверяемые: выключенные описания (enabled: false)
      // в сбор не входят, их отметка дала бы только «пропущен».
      if (on && row.getAttribute('data-enabled') === '0') return;
      visible.push(row.getAttribute('data-key'));
    });
    visible.forEach((k) => {
      if (on) SS.selected.add(k); else SS.selected.delete(k);
      const cb = document.querySelector(`#ssList [data-key="${CSS.escape(k)}"] input[type="checkbox"]`);
      if (cb) cb.checked = on;
    });
    SourceScan.syncControls();
  },

  syncControls() {
    const n = SS.selected.size;
    const pill = $('ssSelCount');
    if (pill) pill.textContent = `выбрано ${n}`;
    const card = $('ssList')?.closest('.card');
    if (card) {
      if (card._ssGo) card._ssGo.disabled = !n || SS.running;
      if (card._ssStop) card._ssStop.disabled = !SS.running || SS.stopping;
    }
  },

  /* ── статус прогона ────────────────────────────────────────────────── */
  statusCard() {
    return el('div', { class: 'card', id: 'ssStatus' },
      el('div', { class: 'row tight', style: 'flex-wrap:wrap;gap:8px' },
        el('span', { id: 'ssStatePill', class: 'pill info' }, 'ещё не запускали'),
        el('span', { id: 'ssCounts', class: 'tiny muted' }, ''),
        el('div', { class: 'spacer' }),
        el('span', { id: 'ssProgressText', class: 'tiny muted' }, '')),
      el('div', { class: 'bar-track', id: 'ssTrack', hidden: '',
        style: 'margin-top:8px' },
        el('div', { class: 'bar-fill', id: 'ssBar', style: 'width:0%' })),
      el('div', { id: 'ssWarn' }),
      el('div', { id: 'ssError' }));
  },

  renderSummary() {
    const counts = SS.counts || {};
    const pill = $('ssStatePill');
    const stateMap = {
      running: ['info', 'идёт'],
      done: ['ok', 'завершено'],
      stopped: ['warn', 'остановлено'],
      error: ['crit', 'ошибка'],
      '': ['info', 'ещё не запускали'],
    };
    const [cls, text] = stateMap[SS.state] || stateMap[''];
    if (pill) {
      pill.className = 'pill ' + cls;
      pill.textContent = text + (SS.job ? ` · ${SS.job}` : '');
    }
    const head = $('sourceScanPill');
    if (head) {
      head.replaceChildren(el('span', { class: 'pill ' + cls }, text));
    }
    const total = SS.totalSources || SS.selected.size;
    const rows = Number(counts.rows || 0);
    const parts = [];
    if (total) parts.push(`источников: ${total}`);
    if (counts.done) parts.push(`собрано: ${counts.done}`);
    if (counts.empty) parts.push(`пусто: ${counts.empty}`);
    if (counts.incomplete) parts.push(`неполных: ${counts.incomplete}`);
    if (counts.failed) parts.push(`ошибок: ${counts.failed}`);
    if (counts.skipped) parts.push(`пропущено: ${counts.skipped}`);
    if (rows) parts.push(`строк: ${fmtNum(rows)}`);
    const line = $('ssCounts');
    if (line) line.textContent = parts.join(' · ');
    const track = $('ssTrack');
    const bar = $('ssBar');
    const ptxt = $('ssProgressText');
    if (track && bar) {
      track.hidden = !SS.totalSources;
      const handled = ['done', 'empty', 'incomplete', 'failed', 'skipped']
        .reduce((a, k) => a + Number(counts[k] || 0), 0);
      bar.style.width = SS.totalSources
        ? Math.min(100, Math.round(100 * handled / SS.totalSources)) + '%' : '0%';
      if (ptxt) ptxt.textContent = SS.totalSources ? `${handled} из ${SS.totalSources}` : '';
    }
    const warn = $('ssWarn');
    if (warn) {
      warn.replaceChildren(...(SS.planWarnings || []).map((w) =>
        el('p', { class: 'note warn', style: 'margin-top:8px' }, String(w))));
    }
    const err = $('ssError');
    if (err) {
      err.replaceChildren(...(SS.error
        ? [el('p', { class: 'note crit', style: 'margin-top:8px' }, String(SS.error))]
        : []));
    }
    SourceScan.syncControls();
  },

  renderEvents() {
    const box = $('ssStream');
    if (!box) return;
    if (!SS.events.length) {
      box.replaceChildren(el('div', { class: 'card' }, UI.empty({
        icon: '🌊',
        title: 'Потока пока нет',
        text: 'Отметьте источники и запустите сканер. Каждый источник появится '
          + 'здесь сразу, как закончит: счётчики, ошибка (если была) и первые '
          + 'строки данных. В базы ничего не записывается.',
      })));
      return;
    }
    box.replaceChildren(...SS.events
      .filter((ev) => ev.type === 'scan:source')
      .map((ev) => SourceScan.sourceCard(asObj(ev.data))));
  },

  /* ── запуск / остановка ────────────────────────────────────────────── */
  async start() {
    const keys = [...SS.selected];
    if (!keys.length) { toast('Отметьте хотя бы один источник', true); return; }
    SS.error = '';
    SS.events = [];
    SS.byKey = {};
    SS.counts = {};
    SS.seen.clear();
    SS.lastSeq = 0;
    SS.state = 'running';
    SS.running = true;
    SS.stopping = false;
    SS.totalSources = keys.length;
    SS.planWarnings = [];
    try {
      const r = await api.softPost('scan_sources_start', {
        sources: keys,
        preview: SS.preview,
        workers: SS.workers,
      }, { timeout: 60000 });
      if (!r || !r.ok) {
        SS.running = false;
        SS.state = '';
        SS.error = String((r && r.error) || 'Не удалось запустить сканер');
        SourceScan.mount();
        toast(SS.error, true);
        return;
      }
      SS.job = String(r.job || '');
      SourceScan.mount();
      SourceScan.poll(true);
      toast('Сканер запущен: ' + keys.length + ' источник(ов)');
    } catch (e) {
      SS.running = false;
      SS.state = '';
      SS.error = String((e && e.message) || e);
      SourceScan.mount();
      toast(SS.error, true);
    }
  },

  async requestStop() {
    SS.stopping = true;
    SourceScan.syncControls();
    try {
      const r = await api.softPost('scan_sources_stop', {}, { timeout: 30000 });
      toast(String((r && r.note) || (r && r.error) || 'Остановка запрошена'),
        !(r && r.ok));
    } catch (e) {
      SS.stopping = false;
      SourceScan.syncControls();
      toast(String((e && e.message) || e), true);
    }
  },

  /* ── опрос (страховка, когда SSE нет) ─────────────────────────────── */
  poll(force) {
    if (!SS.job) return;
    if (SS.timer) clearTimeout(SS.timer);
    const tick = async () => {
      let r;
      try {
        r = await api.softGet('scan_sources_result',
          { job: SS.job, since: SS.lastSeq }, { timeout: 30000 });
      } catch (e) {
        SS.timer = setTimeout(tick, 4000);
        return;
      }
      if (r && r.state === 'empty') {
        SS.running = false;
        SS.error = String(r.error || 'Запуск не найден в памяти сканера');
        SS.state = 'error';
        SourceScan.renderSummary();
        return;
      }
      asList(r.events).forEach((ev) => SourceScan.applyEvent(ev));
      if (r.state) SS.state = String(r.state);
      SS.counts = asObj(r.counts);
      const plan = asObj(r.plan);
      if (asList(plan.warnings).length) SS.planWarnings = asList(plan.warnings);
      SS.running = SS.state === 'running';
      if (!SS.running) SS.stopping = false;
      SourceScan.renderSummary();
      if (SS.running) {
        const ms = (window.App && App.stream && App.stream.connected) ? 4000 : 1500;
        SS.timer = setTimeout(tick, ms);
      } else {
        SS.timer = null;
      }
    };
    SS.timer = setTimeout(tick, force ? 200 : 800);
  },

  /* ── SSE: тот же формат события, что у опроса ─────────────────────── */
  onStream(type, payload) {
    const p = asObj(payload);
    if (!SS.job || String(p.job || '') !== SS.job) return;
    SourceScan.applyEvent({ seq: p.seq, type, ts: p.ts, data: asObj(p.data) });
  },

  applyEvent(ev) {
    const seq = Number(ev && ev.seq || 0);
    if (seq && SS.seen.has(seq)) return;
    const type = String(ev && ev.type || '');
    const data = asObj(ev && ev.data);
    if (seq) {
      SS.seen.add(seq);
      SS.lastSeq = Math.max(SS.lastSeq, seq);
    }
    SS.events.push({ seq, type, ts: ev.ts, data });

    if (type === 'scan:start') {
      /* requested — сколько просили проверить, включая выключенные и
         неизвестные. Сумма состояний должна сходиться с этой цифрой, а не с
         числом реально запущенных: иначе «141 источник, 211 ошибок». */
      const requested = Number(data.requested || 0);
      SS.totalSources = requested || asList(data.sources).length || SS.totalSources;
      SS.planWarnings = asList(data.plan_warnings);
      const parked = asList(data.disabled).length;
      if (parked) {
        SS.planWarnings = SS.planWarnings.concat([
          `выключено описаний (enabled: false): ${parked} — они не сканируются`,
        ]);
      }
      SourceScan.renderSummary();
      return;
    }
    if (type === 'scan:source') {
      const key = String(data.key || '');
      SS.byKey[key] = data;
      SS.counts = SourceScan.deriveCounts();
      const box = $('ssStream');
      if (box) {
        /* пустое состояние — не данные: убираем ровно при первом источнике */
        const shown = SS.events.filter((e) => e.type === 'scan:source').length;
        if (shown === 1) box.replaceChildren();
        box.appendChild(SourceScan.sourceCard(data));
      }
      SourceScan.renderSummary();
      return;
    }
    if (type === 'scan:done' || type === 'scan:stopped' || type === 'scan:error') {
      SS.state = String(data.state || (type === 'scan:done' ? 'done'
        : type === 'scan:stopped' ? 'stopped' : 'error'));
      SS.running = false;
      SS.stopping = false;
      if (data.counts) SS.counts = asObj(data.counts);
      if (data.error) { SS.error = String(data.error); }
      if (data.note && SS.state === 'stopped') toast(String(data.note));
      if (type === 'scan:done') {
        toast(`Сканер закончил: ${(SS.counts.done || 0)} собрано, `
          + `${(SS.counts.failed || 0)} с ошибкой`);
      }
      SourceScan.renderSummary();
    }
  },

  deriveCounts() {
    const out = { done: 0, empty: 0, incomplete: 0, failed: 0, skipped: 0, rows: 0 };
    Object.values(SS.byKey).forEach((s) => {
      const st = String(s.state || '');
      if (out[st] != null) out[st] += 1;
      const n = Number(s.collected || 0);
      if (n) out.rows += n;
    });
    return out;
  },

  /* ── карточка источника ────────────────────────────────────────────── */
  sourceCard(s) {
    const state = String(s.state || 'done');
    const meta = {
      done: ['ok', 'собрано'],
      empty: ['warn', 'пусто'],
      incomplete: ['warn', 'неполный'],
      failed: ['crit', 'ошибка'],
      skipped: ['info', 'пропущен'],
    }[state] || ['info', state];

    const bits = [];
    if (s.collected != null) bits.push(`строк: ${fmtNum(s.collected)}`);
    if (s.raw != null && s.raw !== s.collected) bits.push(`сырых: ${fmtNum(s.raw)}`);
    if (s.total != null) bits.push(`заявлено: ${fmtNum(s.total)}`);
    if (s.gap) bits.push(`не хватает: ${fmtNum(s.gap)}`);
    if (s.dedup_removed) bits.push(`дублей: ${fmtNum(s.dedup_removed)}`);
    if (s.duration_sec != null) bits.push(`${fmtNum(s.duration_sec, 1)} с`);

    const rows = asList(s.preview).map((r) => asObj(r));
    const cols = [];
    rows.forEach((r) => Object.keys(r).forEach((k) => {
      if (!cols.includes(k) && cols.length < 14) cols.push(k);
    }));
    const hiddenCols = rows.length
      ? Math.max(0, Object.keys(rows[0] || {}).length - cols.length) : 0;

    return el('div', { class: 'card' },
      el('div', { class: 'row tight', style: 'flex-wrap:wrap;gap:8px' },
        el('span', { class: 'pill ' + meta[0] }, meta[1]),
        el('b', {}, String(s.title || s.key || '—')),
        el('span', { class: 'mono tiny muted' }, String(s.key || '')),
        s.external ? el('span', { class: 'pill info' }, 'внешний') : null,
        s.realm && s.realm !== 'external'
          ? el('span', { class: 'chip' }, String(s.realm)) : null,
        el('div', { class: 'spacer' }),
        el('span', { class: 'tiny muted' }, bits.join(' · '))),
      s.error
        ? el('p', { class: 'note crit', style: 'margin-top:8px' }, String(s.error))
        : null,
      s.note
        ? el('p', { class: 'note info', style: 'margin-top:8px' }, String(s.note))
        : null,
      s.gap
        ? el('p', { class: 'note warn', style: 'margin-top:8px' },
          `источник заявил ${fmtNum(s.total)}, а отдал ${fmtNum(s.raw)} `
          + `— не хватает ${fmtNum(s.gap)}. Парсер не считает это неполнотой, `
          + `но разница настоящая: сверьте с источником.`)
        : null,
      s.preview_error
        ? el('p', { class: 'note warn', style: 'margin-top:8px' }, String(s.preview_error))
        : null,
      rows.length
        ? el('div', { style: 'margin-top:8px' },
          renderTable(cols, rows, { max: 70 }),
          el('p', { class: 'tiny muted', style: 'margin-top:5px' },
            (s.preview_note ? String(s.preview_note) : 'первые строки') +
            (hiddenCols ? ` · колонок показано ${cols.length}, ещё ${hiddenCols}` : '') +
            ' · в базу не записано'))
        : el('p', { class: 'tiny muted', style: 'margin-top:8px' },
          state === 'failed' ? 'строк нет — причина выше'
            : state === 'incomplete'
              ? 'строк нет — источник проверен не полностью, причина выше'
              : state === 'skipped' ? 'источник не проверялся'
                : 'источник вернул 0 строк'));
  },

  /* ── после перезагрузки: показать последний запуск ─────────────────── */
  async resumeLast() {
    if (SS.resumed) return;
    SS.resumed = true;
    if (SS.job) return;
    try {
      const r = await api.softGet('scan_sources_result', {}, { timeout: 30000 });
      if (!r || !r.events || !asList(r.events).length) return;
      SS.job = String(r.job || '');
      SS.state = String(r.state || '');
      SS.events = [];
      SS.byKey = {};
      SS.seen.clear();
      SS.lastSeq = 0;
      SS.counts = asObj(r.counts);
      const plan = asObj(r.plan);
      SS.planWarnings = asList(plan.warnings);
      asList(r.events).forEach((ev) => SourceScan.applyEvent(ev));
      SS.running = SS.state === 'running';
      SourceScan.mount();
      if (SS.running) SourceScan.poll();
    } catch (e) { /* нет последнего запуска — обычное пустое состояние */ }
  },
};

window.SourceScan = SourceScan;
