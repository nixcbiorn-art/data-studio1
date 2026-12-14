/* redcat/web/static/scan.js — раздел «Сканер сайтов».
   Отделённая от мастера поверхность: натравил адрес → получили список
   найденных API с оценка и ПРИЧИНАМИ (и принятых, и отклонённых) → оттуда
   можно передать готовый спек в мастер источника одной кнопкой.

   Скан долгий (на сервере wall-budget 120 с), поэтому он всегда async и
   опрашивается через GET /api/scan_result — как в мастере, но состояние
   живёт отдельно, чтобы возврат в раздел показывал предыдущий результат.

   Глобальное имя Scan использует ui.js ($, el, esc, api, UI, toast, short,
   fmtNum, asList, asObj) и Router/Wizard из app.js/wizard.js. */

const SCAN = {
  url: '',
  mode: 'http',
  maxProbes: 25,
  hosts: '',
  jobId: '',
  timer: null,
  result: null,
  error: '',
  running: false,
  showRejected: true,
};

const Scan = {
  /* app.js зовёт route(parts) при входе в раздел и boot() при первом рендере */
  route(parts) {
    Scan.mount();
    const wanted = (parts && parts[0]) || '';
    if (wanted && wanted !== SCAN.url) {
      SCAN.url = wanted;
      const box = $('scanUrl');
      if (box) box.value = wanted;
      Scan.start();
    }
  },

  boot() {
    Scan.mount();
  },

  /* только таймер опроса: «перестать ждать» не отменяет скан на сервере */
  stop() {
    if (SCAN.timer) { clearTimeout(SCAN.timer); SCAN.timer = null; }
  },

  abortWait() {
    Scan.stop();
    SCAN.running = false;
    Scan.mount();
  },

  mount() {
    const root = $('scanRoot');
    if (!root) return;
    Scan.stop();
    root.replaceChildren(Scan.form(), Scan.body());
    /* поле с адресом переживает перерисовку: значение держим в SCAN */
    const box = $('scanUrl');
    if (box && box.value !== SCAN.url) box.value = SCAN.url;
  },

  /* ── форма запуска ─────────────────────────────────────────────────────── */
  form() {
    return el('div', { class: 'card', id: 'scanForm' },
      el('div', { class: 'row tight', style: 'flex-wrap:wrap;gap:8px' },
        el('input', {
          id: 'scanUrl', class: 'grow', type: 'url', placeholder: 'https://example.ru',
          'aria-label': 'Адрес сайта', value: SCAN.url,
          oninput: (e) => { SCAN.url = e.target.value.trim(); },
          onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); Scan.start(); } },
        }),
        el('select', {
          id: 'scanMode', title: 'Как искать адреса',
          onchange: (e) => { SCAN.mode = e.target.value; },
        },
          el('option', { value: 'http' }, 'по HTTP (быстро, без браузера)'),
          el('option', { value: 'browser' }, 'через браузер (ловит XHR SPA)')),
        el('label', { class: 'tiny muted row tight' },
          'макс. запросов',
          el('input', {
            id: 'scanProbes', type: 'number', min: '1', max: '50', value: String(SCAN.maxProbes),
            style: 'width:72px',
            onchange: (e) => { SCAN.maxProbes = e.target.value; },
          })),
        el('button', {
          id: 'scanGo', class: 'primary', type: 'button',
          onclick: () => Scan.start(),
        }, 'Натравить сканер')),
      el('label', { class: 'tiny muted', for: 'scanHosts', style: 'display:block;margin-top:8px' },
        'Разрешённые чужие хосты (через запятую) — по умолчанию скан не выходит '
        + 'за пределы домена сайта',
        el('input', {
          id: 'scanHosts', class: 'grow', placeholder: 'cdn.example.ru, api.partner.ru',
          value: SCAN.hosts, style: 'margin-left:6px',
          oninput: (e) => { SCAN.hosts = e.target.value; },
        })),
      el('p', { class: 'tiny muted', style: 'margin-top:6px' },
        'Наружу уходят только GET-запросы; адреса из robots.txt с Disallow не '
        + 'пробуются; приватные сети блокируются, пока не выставлен '
        + 'REDCAT_PROBE_ALLOW_PRIVATE=1.'));
  },

  /* ── запуск и опрос ────────────────────────────────────────────────────── */
  async start() {
    const url = (SCAN.url || '').trim();
    if (!url) { toast('Введите адрес сайта', true); $('scanUrl')?.focus(); return; }
    if (!/^https?:\/\//i.test(url)) {
      toast('Адрес должен начинаться с http:// или https://', true);
      return;
    }
    SCAN.error = '';
    SCAN.running = true;
    SCAN.result = null;
    Scan.mount();
    Scan.renderStatus('Запускаю разведку…');
    const btn = $('scanGo');
    if (btn) { btn.disabled = true; btn.textContent = 'Сканирую…'; }
    try {
      const r = await api.softPost('scan_site', {
        url,
        mode: SCAN.mode === 'browser' ? 'browser' : 'http',
        max_probes: Math.min(50, Math.max(1, +SCAN.maxProbes || 25)),
        allowed_hosts: Scan.hostList(),
        async: true,
      }, { timeout: 60000 });
      if (!r || !r.ok) {
        SCAN.running = false;
        SCAN.error = String((r && r.error) || (r && r.busy
          ? 'Разведка уже идёт — дождитесь её окончания'
          : 'Не удалось запустить разведку'));
        Scan.mount();
        return;
      }
      SCAN.jobId = r.job_id;
      Scan.poll();
    } catch (e) {
      SCAN.running = false;
      SCAN.error = String(e.message || e);
      Scan.mount();
    }
  },

  hostList() {
    return String(SCAN.hosts || '').split(',').map((s) => s.trim()).filter(Boolean);
  },

  poll() {
    if (SCAN.timer) clearTimeout(SCAN.timer);
    const tick = async () => {
      if (!SCAN.running) return;
      let r;
      try {
        r = await api.softGet('scan_result', { job: SCAN.jobId }, { timeout: 30000 });
      } catch (e) {
        Scan.renderStatus('Нет связи с сервером — пробую снова');
        SCAN.timer = setTimeout(tick, 4000);
        return;
      }
      const state = String(r.state || 'running');
      const pr = asObj(r.progress);
      if (state === 'running') {
        Scan.renderStatus(Scan.progressText(pr) || 'сканирую…', pr);
        SCAN.timer = setTimeout(tick, 1500);
        return;
      }
      SCAN.timer = null;
      SCAN.running = false;
      if (state === 'error') {
        SCAN.error = String(r.error || 'Разведка завершилась ошибкой');
        Scan.mount();
        return;
      }
      SCAN.result = asObj(r.result);
      Scan.mount();
      const acc = asList(SCAN.result.accepted).length;
      if (!acc) toast('Принятых кандидатов нет — причины у отклонённых', true);
    };
    SCAN.timer = setTimeout(tick, 800);
  },

  progressText(pr) {
    const p = asObj(pr);
    const bits = [];
    if (p.probed != null) bits.push('проверено адресов: ' + p.probed);
    if (p.collected != null) bits.push('собрано кандидатов: ' + p.collected);
    if (p.accepted != null) bits.push('принято: ' + p.accepted);
    if (p.stage) bits.push(String(p.stage));
    if (p.current) bits.push(short(String(p.current), 60));
    return bits.join(' · ');
  },

  /* статус живёт отдельным узлом, чтобы не перерисовывать форму каждые 1,5 с */
  renderStatus(text, pr) {
    const box = $('scanStatus');
    if (box) {
      box.replaceChildren(
        el('span', { class: 'pill info' }, 'идёт'),
        el('span', { class: 'muted tiny' }, String(text || '')));
    }
    const p = asObj(pr);
    const known = (p.probed || 0) + (p.collected || 0);
    const bar = $('scanProgressBar');
    if (bar) {
      $('scanProgress').hidden = false;
      bar.style.width = Math.min(96, 10 + known * 3) + '%';
      const txt = $('scanProgressText');
      if (txt) txt.textContent = String(text || 'сканирую…');
    }
  },

  /* ── тело раздела ──────────────────────────────────────────────────────── */
  body() {
    if (SCAN.error) {
      return el('div', { class: 'card' },
        UI.errorBox(new Error(SCAN.error), () => Scan.start(), 'Скан не получился'));
    }
    if (SCAN.running) return Scan.runningCard();
    if (!SCAN.result) {
      return el('div', { class: 'card' }, UI.empty({
        icon: '🛰️',
        title: 'Разведку ещё не запускали',
        text: 'Укажите сайт — сканер соберёт адреса JSON- и XML-эндпоинтов со '
          + 'страниц, из robots.txt и карты сайта, отфильтрует непригодные и для '
          + 'выживших соберёт спеки.',
        actionLabel: 'Натравить на этот сайт',
        onAction: () => Scan.start(),
        hint: 'Для одностраничников, где данные приходят только по XHR из JS, '
          + 'выберите режим «через браузер».',
      }));
    }
    const res = SCAN.result;
    const acc = asList(res.accepted);
    const rej = asList(res.rejected);
    return el('div', { class: 'stack' },
      Scan.summary(res, acc, rej),
      Scan.candidates(acc, rej));
  },

  runningCard() {
    return el('div', { class: 'card', id: 'scanRunning' },
      el('div', { id: 'scanStatus', class: 'row tight' },
        el('span', { class: 'pill info' }, 'идёт'),
        el('span', { class: 'muted tiny' }, 'запускаю…')),
      progressBar('scanProgress', 'сканирую сайт…'),
      el('div', { class: 'row tight', style: 'margin-top:10px' },
        el('button', {
          class: 'sm ghost', type: 'button', onclick: () => Scan.abortWait(),
        }, 'Перестать ждать')));
  },

  /* правила фильтра приходят с сервера (api_filter), чтобы фронт не
     выдумывал свою мерку «хорошего скора» */
  criteria(res) {
    const c = asObj((res || SCAN.result || {}).criteria);
    return {
      threshold: fmtNum(c.accept_threshold ?? 250, 0),
      minRecords: Number(c.min_records ?? 3),
      minHomo: Number(c.min_homogeneity ?? 60),
    };
  },

  summary(res, acc, rej) {
    const stopped = String(res.stopped_reason || '');
    const errs = asList(res.errors);
    const robots = asObj(res.robots);
    const cr = Scan.criteria(res);
    return el('div', { class: 'card' },
      el('div', { class: 'row tight', style: 'flex-wrap:wrap' },
        el('span', { class: 'mono tiny' }, short(String(res.site || SCAN.url), 90)),
        el('div', { class: 'spacer' }),
        el('span', { class: 'pill ok' }, `принято: ${acc.length}`),
        el('span', { class: 'pill crit' }, `отклонено: ${rej.length}`),
        el('span', { class: 'pill info' }, `проверено: ${res.probed ?? '—'}`),
        el('span', { class: 'pill info' }, `собрано: ${res.collected ?? '—'}`),
        el('button', {
          class: 'sm', type: 'button', onclick: () => Scan.start(),
        }, '↻ Пересканировать')),
      el('p', { class: 'tiny muted', style: 'margin-top:6px' },
        `Принимает тот, у кого записей не меньше ${cr.minRecords}, одинаковой `
        + `формы не меньше ${cr.minHomo} % и оценка не ниже ${cr.threshold}. `
        + 'Оценку дают распознанные поля: цена, площадь, комнаты, ЖК, сроки.'),
      stopped ? el('p', { class: 'note warn', style: 'margin-top:8px' }, stopped) : null,
      !Number(res.collected || 0) && !stopped
        ? el('p', { class: 'note warn', style: 'margin-top:8px' },
          'Кандидатов нет, и стоп-причины сервер не назвал. Обычно это значит, '
          + 'что сайт не ответил ни на один запрос — смотрите список ошибок ниже '
          + 'или переключите режим на «через браузер».')
        : null,
      Object.keys(robots).length
        ? el('p', { class: 'tiny muted', style: 'margin-top:6px' },
          'robots.txt: ' + short(JSON.stringify(robots), 220))
        : null,
      errs.length
        ? el('details', { style: 'margin-top:8px' },
          el('summary', { class: 'tiny' }, `ошибки транспорта (${errs.length})`),
          el('ul', { class: 'cand-reasons' },
            errs.slice(0, 30).map((e) => el('li', { class: 'note info' },
              typeof e === 'object' ? esc(`${e.url || ''}: ${e.error || e.text || JSON.stringify(e)}`) : String(e)))))
        : null);
  },

  candidates(acc, rej) {
    const nodes = [];
    if (!acc.length) {
      nodes.push(el('div', { class: 'card' }, UI.empty({
        icon: '🚫',
        title: 'Ни один адрес не прошёл фильтр',
        text: 'Ниже причины по каждому кандидату: записи разноформенные '
          + '(служебный payload страницы), нет распознанных полей недвижимости, '
          + 'низкая оценка, чужой хост, robots.txt, слишком мало записей.',
      })));
    } else {
      nodes.push(el('div', { class: 'card' },
        el('h3', { class: 'card-title' }, 'Готовые источники'),
        el('p', { class: 'tiny muted' },
          'Оценка — насколько адрес похож на годный фид. «В мастер» отдаёт '
          + 'собранный спек на шаг правки: проверка на выборке и сохранение '
          + 'остаются за вами.'),
        ...acc.map((c, i) => Scan.card(c, i, false))));
    }
    nodes.push(el('div', { class: 'card' },
      el('div', { class: 'row tight' },
        el('h3', { class: 'card-title' }, `Отклонённые (${rej.length})`),
        el('div', { class: 'spacer' }),
        el('button', {
          class: 'sm ghost', type: 'button',
          onclick: () => { SCAN.showRejected = !SCAN.showRejected; Scan.mount(); },
        }, SCAN.showRejected ? 'Скрыть' : 'Показать')),
      SCAN.showRejected && rej.length
        ? el('div', { class: 'stack' }, rej.map((c, i) => Scan.card(c, i, true)))
        : (rej.length ? el('p', { class: 'tiny muted' }, 'список скрыт') : null),
      !rej.length ? el('p', { class: 'tiny muted' }, 'отклонять было нечего') : null));
    return el('div', { class: 'stack' }, ...nodes);
  },

  card(c, index, isRejected) {
    const reasons = asList(c.reasons);
    const cats = asList(c.categories);
    const spec = asObj(c.spec);
    const hasSpec = Object.keys(spec).length > 0;
    const accepted = String(c.verdict) === 'accept';
    const th = Scan.criteria().threshold;
    return el('div', { class: 'cand' + (isRejected ? ' rejected' : ' accepted') },
      el('div', { class: 'row tight' },
        el('span', { class: 'mono cand-url' }, short(c.url, 150)),
        el('div', { class: 'spacer' }),
        c.score != null
          ? el('span', {
            class: 'score-badge' + (accepted ? ' hi' : ' mid'),
            title: `Оценка пригодности против порога ${th}`,
          }, 'оценка ' + fmtNum(c.score, 0) + ' / ' + th)
          : null),
      el('div', { class: 'row tight', style: 'margin-top:5px;flex-wrap:wrap' },
        c.source ? el('span', { class: 'chip', title: 'Где найден адрес' },
          'откуда: ' + short(String(c.source), 50)) : null,
        c.records_count != null || c.records != null
          ? el('span', { class: 'pill info' }, `записей: ${fmtNum(c.records_count ?? c.records)}`)
          : null,
        c.homogeneity != null && Number(c.records) > 0
          ? el('span', {
            class: 'pill ' + (Number(c.homogeneity) >= Scan.criteria().minHomo ? 'ok' : 'crit'),
            title: 'Доля записей с общим набором полей: у выдачи API она почти 100 %',
          }, `похожих: ${fmtNum(c.homogeneity, 0)} %`)
          : null,
        c.status ? el('span', { class: 'pill ' + (Number(c.status) < 400 ? 'ok' : 'crit') },
          'HTTP ' + c.status) : null,
        c.verdict ? el('span', { class: 'pill ' + (c.verdict === 'accept' ? 'ok' : 'crit') },
          c.verdict === 'accept' ? 'принят' : 'отклонён') : null,
        el('div', { class: 'spacer' }),
        !isRejected && hasSpec
          ? el('button', {
            class: 'sm primary', type: 'button',
            onclick: () => Scan.toWizard(spec),
          }, 'В мастер')
          : null,
        !isRejected && !hasSpec
          ? el('button', {
            class: 'sm', type: 'button', onclick: () => Scan.autogen(c.url),
          }, 'Собрать спек')
          : null),
      cats.length
        ? el('div', { class: 'row tight', style: 'margin-top:6px;flex-wrap:wrap' },
          cats.map((x) => el('span', { class: 'chip cat-chip' }, String(x))))
        : null,
      reasons.length
        ? el('ul', { class: 'cand-reasons' },
          reasons.map((r) => el('li', { class: 'note ' + (isRejected ? 'warn' : 'info') },
            String(r))))
        : null);
  },

  toWizard(spec) {
    if (typeof Wizard === 'undefined' || !Wizard.openNew) {
      toast('Мастер не загрузился', true);
      return;
    }
    Wizard.openNew(spec, 'scan');
    Router.go('wizard');
    toast('Спек передан в мастер — проверьте выборку и сохраните');
  },

  /* адрес без спеки: просим автосоздатель собрать её по одному запросу */
  async autogen(url) {
    try {
      const r = await api.softPost('spec_autogen', { url, key: '', title: '' },
        { timeout: 120000 });
      if (!r || !r.ok || !asObj(r.spec).url) {
        toast(String((r && r.error) || 'Автосоздатель не собрал спеку'), true);
        return;
      }
      Scan.toWizard(r.spec);
    } catch (e) {
      toast(String(e.message || e), true);
    }
  },
};

window.Scan = Scan;
