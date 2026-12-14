"""
RedCat Scraper — универсальный сборщик данных по API
====================================================
Собирает любые описанные источники, нормализует, сравнивает с прошлым
запуском, ищет аномалии, проверяет качество данных и выгружает всё в
SQLite/Parquet + HTML-дашборд.

Источники описываются декларативно в папках:
  • sources/           — Redcat (ходит с Bearer-токеном)
  • sources_external/  — внешние (свой режим сбора, своя база)

Быстрый старт:
  pip install -r requirements.txt
  python -m redcat.collection.redcat_scraper --token "eyJ...ваш_токен"

Полезные флаги:
  --list-sources          показать все зарегистрированные источники
  --only apartments       собрать только указанные (зависимости подтянутся)
  --only fsk_apartments   собирает внешний источник без Redcat-токена
  --excel                 дополнительно записать .xlsx
  --no-anomalies          пропустить поиск аномалий
  --sensitivity 2.5       чувствительность аномалий (меньше = строже)
  --fail-on-critical      выйти с кодом 2 при критичных аномалиях

Токен НИКОГДА не хранится в скрипте: --token или REDCAT_TOKEN в .env.
"""
from __future__ import annotations


# Регистрирует fetch-стратегию "imap" через декоратор.
from redcat.collection import scrape_imap  # noqa: F401

import logging
import os
import sys
from datetime import datetime
from redcat.quality import anomalies as anomaly_lib
from redcat.core import api_guard
from redcat.quality import drift as quality
from redcat.reporting import report_html
from redcat.data import do_core, run_stats
from redcat.sources import registry as src
from redcat.collection.scrape_cli import build_arg_parser, run_diagnostics
from redcat.collection.scrape_collect import collect_source
from redcat.collection import scrape_hostlane, scrape_pool
from redcat.collection.scrape_dedup import dedup_rows
from redcat.collection.scrape_config import DASHBOARD_FILE, DATA_DB, EXTERNAL_DB, KEEP_RECORD_HISTORY_RUNS, OUTPUT_DIR, SOURCES_DIR, SOURCES_EXT_DIR, STATS_DB
from redcat.collection.scrape_enrich import _enrich_apartments_with_hc
from redcat.collection.scrape_env import _MISSING, print_dependency_help, requests, storage
from redcat.collection.scrape_snapshot import compare_snapshots, load_snapshot, save_snapshot
from redcat.collection.scrape_token import resolve_token



# ── Обратная совместимость ─────────────────────────────────────────────
# Раньше всё жило в одном файле (rs.collect_source, launcher: decode_jwt_payload и т. д.).
from redcat.collection.scrape_browser import (  # noqa: F401
    _collect_source_browser_sync,
    _collect_source_browser_xhr,
    _extract_items_from_html,
    _fetch_pages_browser_async,
    collect_source_browser,
)
from redcat.collection.scrape_config import (  # noqa: F401
    BASE_DIR,
    HISTORY_DIR,
    MAX_RETRIES,
    REQUEST_TIMEOUT,
    RETRY_DELAY_SEC,
    STUDIO_DB,
    _studio_store,
)
from redcat.collection.scrape_env import (  # noqa: F401
    REQUIRED_PACKAGES,
    _ENV_BAD_LINES,
    _ENV_FILE_USED,
    _SHADOWED_OS_TOKEN,
    _TOKEN_SOURCE,
    _os_token_before,
    aiohttp,
    browser_fetch,
    clean_token,
    dotenv_values,
    find_dotenv,
    missing_dependencies,
)
from redcat.collection.scrape_guard import (  # noqa: F401
    DEFAULT_CIRCUIT_COOLDOWN,
    DEFAULT_CIRCUIT_FAILURES,
    DEFAULT_RATE_RPS,
    _BREAKER_LOCK,
    _CIRCUIT_BREAKERS,
    _RATE_LIMITERS,
    _breaker_for,
    _rps_for,
    circuit_breaker_snapshot,
)
from redcat.collection.scrape_http import (  # noqa: F401
    _fetch_http_async,
    _fetch_http_sync,
)
from redcat.collection.scrape_pages import (  # noqa: F401
    TOTAL_PATHS,
    _fetch_json,
    _looks_deterministic,
    _next_url,
    _set_query_param,
    _window_limit_hint,
    fetch_pages,
    find_total,
)
from redcat.collection.scrape_probe import (  # noqa: F401
    probe_live_values,
    probe_total,
)
from redcat.collection.scrape_split import (  # noqa: F401
    ES_WINDOW,
    _fetch_one_split,
    _get_field,
    _norm_name,
    _rows_of,
    _total_of,
    fetch_split_async,
    preflight_check_split,
)
from redcat.collection.scrape_token import (  # noqa: F401
    decode_jwt_payload,
)


def plan_run(specs_all: list) -> dict:
    """Как распределить источники прогона по контурам доступа.

    `all_sources()` возвращает и припаркованные (enabled=false) спеки — их
    подтягивает обход зависимостей (родитель-справочник для дробления).
    Собирать их нельзя: после переезда платформы ручки портала мертвы, а
    попытка собрать такую спеку потребовала бы токен портала, которого больше
    нет. Дочерним источникам шлюза отсутствующий родитель не мешает — значения
    дробления есть в `split_values_extra`.

    Контуров три: `crm` (X-Auth-Token по логину), `cabinet` (шлюз кабинета,
    анонимно по X-Tenant-Id) и portal (api.redcat.ai, Bearer REDCAT_TOKEN) —
    плюс внешние площадки, которым портал-токен вообще не положен.
    """
    parked = [s.key for s in specs_all if not s.enabled]
    active = [s for s in specs_all if s.enabled]
    internal = [s for s in active if not getattr(s, "external", False)]
    return {
        "parked": parked,
        "specs": active,
        "crm": [s for s in internal
                if getattr(s, "auth_realm", "") == "crm"],
        "cabinet": [s for s in internal
                    if getattr(s, "auth_realm", "") == "cabinet"],
        "portal": [s for s in internal
                   if getattr(s, "auth_realm", "") not in ("crm", "cabinet")],
    }


def _tune_session_pool(session, size: int):
    """Раз пула соединений у сессии.

    urllib3 по умолчанию держит 10 соединений на хост. Пока источники ждали
    друг друга по очереди, этого хватало; теперь несколько тредов ходят на один
    хост одновременно, и лишние запросы открывают и закрывают TCP+TLS на каждом
    шаге — время прогона уползало бы по чисто локальной причине.
    """
    try:
        from requests.adapters import HTTPAdapter
    except ImportError:  # pragma: no cover — requests обязателен для сбора
        return session
    try:
        adapter = HTTPAdapter(pool_connections=4, pool_maxsize=max(4, int(size)),
                              max_retries=0)  # повторы делает фетчер, не транспорт
        session.mount("https://", adapter)
        session.mount("http://", adapter)
    except Exception as e:  # noqa: BLE001 — пул не повод ронять прогон
        logging.warning("Пул соединений сессии не настроен: %s", e)
    return session


def keep_on_incomplete() -> bool:
    """Пишет ли незавершённый источник поверх прошлого снимка.

    По умолчанию «нет». Цена по умолчанию «да» измерена 20.10.2026: прогон ЖК
    с серией таймаутов записал 541 строку вместо 1367, и база осталась с
    обрывком — сравнение молчит, витрина показывает меньше, чем есть.
    Выключается `REDCAT_KEEP_ON_INCOMPLETE=0`, когда нужно наоборот сохранить
    то, что успело собраться.
    """
    return str(os.environ.get("REDCAT_KEEP_ON_INCOMPLETE", "1")).strip().lower() \
        not in ("0", "false", "no", "выкл")


def protect_incomplete(tables: dict, incomplete_by_spec: dict, db_path) -> list:
    """Убирает из предстоящей записи незавершённые источники.

    Трогаем только те, чья таблица в базе уже есть: для нового источника
    частичная выгрузка лучше пустоты, а перетирать нечего. Возвращает
    [(key, сколько строк в базе)] — прогон обязан это напечатать, иначе
    «источник собран, но не сохранён» выглядит как потеря данных.
    """
    if not keep_on_incomplete():
        return []
    wanted = {k for k, v in (incomplete_by_spec or {}).items() if v and k in tables}
    if not wanted:
        return []
    try:
        existing = {t["name"]: t["rows"] for t in do_core.list_tables(db_path)}
    except Exception as e:  # noqa: BLE001 — база может быть недоступна
        logging.warning("Проверка незавершённых источников не удалась: %s", e)
        return []
    protected = [(k, existing.get(k, 0)) for k in sorted(wanted)
                 if existing.get(k)]
    for k, _rows in protected:
        tables.pop(k, None)
    return protected


def main():
    args = build_arg_parser().parse_args()
    run_started_at = datetime.now()

    loaded = src.load_from_dir(SOURCES_DIR)
    loaded_ext = src.load_from_dir(SOURCES_EXT_DIR)
    if loaded_ext:
        print(f"📦 Внешних источников загружено: {loaded_ext} "
              f"(папка {SOURCES_EXT_DIR.name}/)")
    params = src.env_params()

    if args.list_sources:
        print(f"Зарегистрировано источников: {loaded + loaded_ext}\n")
        for s in src.all_sources():
            tags = []
            if s.external:
                tags.append("[внешний]")
            if s.split_values_from:
                tags.append(f"← дробится по {s.split_values_from}")
            if getattr(s, "fetch_mode", "http") == "browser":
                tags.append("🌐 браузер")
            tag = ("  " + "  ".join(tags)) if tags else ""
            print(f"  • {s.key:20} {s.title or ''}{tag}")
            # Для split-источников показываем шаблон, а не url с {value}.
            # URL в консоли — с замаскированными секрет-сегментами пути.
            if s.split_url_template:
                print(f"    {src.mask_url_secrets(s.split_url_template)[:110]}")
            else:
                try:
                    print(f"    {src.mask_url_secrets(s.resolved_url(params))[:110]}")
                except ValueError as e:
                    print(f"    ⚠️ {e}")
        if _MISSING:
            print(f"\n⚠️ Для самого сбора не хватает: {', '.join(_MISSING)}")
        return 0

    if _MISSING:
        print_dependency_help(_MISSING)
        return 1

    if args.diagnose is not None:
        return run_diagnostics(args.diagnose, args.token, params)

    print("🚀 REDCAT SCRAPER")
    print("=" * 56)
    print(api_guard.status_text())
    print(f"📋 Источников загружено: {loaded + loaded_ext}")

    plan = plan_run(src.all_sources(only=args.only))
    if plan["parked"]:
        print("🅿️  Припаркованные источники выключены из сбора (описание формы "
              f"данных, ручка не жива): {', '.join(plan['parked'])}")
    specs_all = plan["specs"]
    crm_specs = plan["crm"]
    cabinet_specs = plan["cabinet"]
    redcat_specs = plan["portal"]

    if redcat_specs:
        token = resolve_token(args.token)
    else:
        token = ""
        if cabinet_specs:
            print("🔓 Собираются источники шлюза кабинета — токен портала не "
                  "нужен: каталог ЖК открыт анонимно, сеансовый токен "
                  "шлюза (REDCAT_CABINET_TOKEN) нужен только для тарифных "
                  "карт и регламентов.")
        elif crm_specs:
            print("🔓 Собираются CRM-источники — токен портала не требуется, "
                  "доступ возьмём из входа в CRM.")
        else:
            print("🔓 Собираются только внешние источники — Redcat-токен не требуется.")

    redcat_session = requests.Session()
    redcat_session.trust_env = False  # игнорировать HTTP_PROXY/HTTPS_PROXY
    redcat_session.headers.update({"Authorization": f"Bearer {token}",
                                   "Accept": "application/json"})
    external_session = requests.Session()
    external_session.trust_env = False  # игнорировать HTTP_PROXY/HTTPS_PROXY
    external_session.headers.update({"Accept": "application/json"})

    # Бюджет одновременных запросов на хост. Нужен именно потому, что
    # источники поехали параллельно: `spec.concurrency` считает слоты внутри
    # одного источника, а серверу все равно, от какого спека прилетели запросы.
    lane_cap = scrape_hostlane.set_cap(
        args.host_inflight if args.host_inflight is not None
        else os.environ.get("REDCAT_HOST_INFLIGHT", "") or None)
    if lane_cap:
        print(f"🚦 Бюджет хоста: до {lane_cap} запросов одновременно "
              f"(REDCAT_HOST_INFLIGHT, 0 — считать только параллельность "
              f"источника)")
    else:
        print("🚦 Бюджет хоста выключен — одновременных запросов столько, "
              "сколько наберётся по `concurrency` всех источников сразу")
    for _s in (redcat_session, external_session):
        _tune_session_pool(_s, max(4, lane_cap or 4))

    # CRM-сессия создаётся только если она реально нужна: без заполненных
    # REDCAT_CRM_LOGIN/PASSWORD сбор портала не должен падать из-за CRM.
    crm_session = None
    crm_token = ""
    if crm_specs:
        from redcat.collection import crm_auth
        try:
            crm_payload = crm_auth.login()
            crm_token = crm_payload["token"]
            crm_session = crm_auth.session_from(crm_payload)
            _tune_session_pool(crm_session, max(4, lane_cap or 4))
            st = crm_auth.status(crm_payload)
            print(f"🔑 CRM: вход выполнен — {st['fullName']}, тенант "
                  f"{st['tenantId']}, токен {st['token']}, годен до {st['expiresAt']}")
        except crm_auth.CrmAuthError as e:
            print(f"  ⚠️ CRM: вход не удался — {e}")
            logging.error("CRM auth failed: %s", e)
            crm_specs = []
            crm_session = None
            crm_token = ""

    # Сессия шлюза кабинета (gw.app.redcat-infra.ru). Каталог ЖК открыт анонимно
    # (один X-Tenant-Id), поэтому вход ни в CRM, ни в кабинет для него не
    # требуется — и чужие токены на этот хост не уходят. Сеансовый токен
    # шлюза нужен только закрытой половине ручек (тарифные карты, регламенты).
    cabinet_session = None
    if cabinet_specs:
        from redcat.collection import cabinet_auth
        cabinet_session = cabinet_auth.session()
        _tune_session_pool(cabinet_session, max(4, lane_cap or 4))
        st = cabinet_auth.status()
        print(f"🔑 Шлюз кабинета: {st['base']}, авторизация — "
              f"{st['source']}, тенант {st['tenant']}")
        if not st["hasToken"]:
            print("  ℹ️ " + st["notes"][0])

    timestamp = run_started_at.strftime("%Y%m%d_%H%M")
    specs = specs_all
    if not specs:
        print("❌ Нет источников для сбора. Проверьте папки sources/, "
              "sources_external/ и --only.")
        return 1
    if args.concurrency:
        for spec in specs:
            if spec.split_param:
                spec.concurrency = args.concurrency
        print(f"  ⚙️ Параллельность переопределена: {args.concurrency}")

    # ── 1. Сбор ──
    print(f"\n1️⃣ Сбор данных ({len(specs)} источник(ов))...")
    raw, normalized, totals, any_incomplete = {}, {}, {}, False
    incomplete_by_spec = {}
    dedup_info = {}

    def session_for(spec):
        """Какому контуру доступа принадлежит источник."""
        is_crm = (not spec.external) and getattr(spec, "auth_realm", "") == "crm"
        is_cabinet = (not spec.external) and \
            getattr(spec, "auth_realm", "") == "cabinet"
        if spec.external:
            return external_session, token
        if is_cabinet:
            return cabinet_session, token
        if is_crm:
            return crm_session, crm_token
        return redcat_session, token

    def needs_crm(spec):
        return ((not spec.external)
                and getattr(spec, "auth_realm", "") == "crm")

    def collect_one(spec, collected):
        """Сетевой сбор одного источника — это делает воркер в своём треде.

        `collected` — строки источников из уже законченных волн (родители для
        дробления). Пока волны меняются, его пишет только главный тред.
        """
        if needs_crm(spec) and crm_session is None:
            # Вход в CRM не состоялся — молча собрать нельзя, но и вешать
            # весь прогон из-за чужого контура доступа не стоит.
            print(f"  ⚠️ [{spec.key}] пропущен: нет доступа к CRM")
            return [], True, None
        session, run_token = session_for(spec)
        return collect_source(spec, session, run_token, params, collected)

    outcome = scrape_pool.gather(specs, collect_one,
                                 workers=args.source_workers)
    results = outcome["results"]

    # Разбор результатов — в исходном порядке спеков и в главном треде:
    # нормализация, дедуп и будущий порядок колонок не должны зависеть от
    # того, какой источник закончился раньше.
    for spec in specs:
        res = results.get(spec.key)
        if res is None:
            continue
        if res["error"]:
            kind, msg = res["error"]
            if kind == "spec":
                print(f"  ❌ [{spec.key}] {msg}")
            else:
                # Нештатное падение одного источника: говорим прямо и идём
                # дальше — соседи уже дособрались.
                print(f"  ❌ [{spec.key}] сбор упал: {msg}")
                last = (res.get("trace") or "").strip().splitlines()
                if last:
                    print(f"     {last[-1][:160]}")
            any_incomplete = True
            incomplete_by_spec[spec.key] = True
            continue
        rows, inc, total = res["rows"], res["incomplete"], res["total"]
        if needs_crm(spec) and crm_session is None:
            any_incomplete = True
            incomplete_by_spec[spec.key] = True
            continue
        if not rows and inc:
            print(f"  ⚠️ [{spec.key}] не собран — история и данные прошлого "
                  f"запуска сохранены, сравнение и аномалии по нему пропущены.")
            any_incomplete = True
            continue
        raw[spec.key] = rows
        totals[spec.key] = total
        any_incomplete |= inc
        incomplete_by_spec[spec.key] = inc
        rows_norm = src.normalize(rows, spec)
        # Дубли одного external_id в фиде раздувают объём, затирают друг
        # друга в сравнении и ломают record_history — убираем до сохранения
        # (памятка об этом попадёт в аномалии на шаге 4).
        kept, removed, dup_ids = dedup_rows(rows_norm, spec)
        if removed:
            print(f"  ♻️ [{spec.key}] дедупликация: убрано {removed} повторов "
                  f"{spec.id_field} (напр.: {', '.join(map(str, dup_ids[:3]))})")
            logging.warning("[%s] dedup: убрано %s дублей %s", spec.key,
                            removed, spec.id_field)
            dedup_info[spec.key] = {"removed": removed, "examples": dup_ids,
                                    "id_field": spec.id_field}
        normalized[spec.key] = kept

    # Обогащаем apartments связью с ЖК (housing_complex_id, name),
    # взяв её из apartments_estates + housing_complexes.
    _enrich_apartments_with_hc(normalized)

    if not normalized:
        print("❌ Не собрано ни одного источника.")
        return 1

    # ── 2. Сравнение с прошлым запуском ──
    print("\n2️⃣ Сравнение с прошлым запуском...")
    all_changes, new_snapshots, prev_snapshots = [], {}, {}
    changes_by_spec = {}
    id_less_by_spec = {}   # строки без id_field, исключённые из снапшота
    for spec in specs:
        if spec.key not in normalized:
            continue
        prev = load_snapshot(spec.key)
        prev_snapshots[spec.key] = prev
        if incomplete_by_spec.get(spec.key):
            print(f"  ⚠️ {spec.key}: сбор неполный — сравнение пропущено.")
            continue
        changes, snap, id_less = compare_snapshots(prev, normalized[spec.key], spec)
        new_snapshots[spec.key] = snap
        all_changes.extend(changes)
        changes_by_spec[spec.key] = len(changes)
        if id_less:
            id_less_by_spec[spec.key] = id_less
            print(f"  ⚠️ {spec.key}: строк без {spec.id_field!r} — {id_less}, "
                  f"в снапшот не попали, сравнение по ним невозможно.")
        if prev:
            print(f"  • {spec.key}: изменений {len(changes)}")
    is_first_run = not any(prev_snapshots.values())
    if is_first_run:
        print("  ℹ️ Первый запуск — сравнивать не с чем.")
    else:
        print(f"  🔄 Всего изменений: {len(all_changes)}")

    # ── 3. Качество данных ──
    print("\n3️⃣ Проверка качества данных...")
    quality_issues, profiles = [], {}
    for spec in specs:
        if spec.key not in normalized:
            continue
        prof = quality.profile(normalized[spec.key])
        profiles[spec.key] = prof
        old_prof = quality.load_profile(STATS_DB, spec.key)
        quality_issues.extend(quality.compare_profiles(old_prof, prof, spec.key))
    print(f"  🔍 Замечаний по схеме и заполненности: {len(quality_issues)}")

    # ── 4. Поиск аномалий ──
    found = []
    if not args.no_anomalies:
        print("\n4️⃣ Поиск аномалий...")
        found.extend(quality_issues)
        for spec in specs:
            if spec.key not in normalized:
                continue
            rows = normalized[spec.key]
            found.extend(anomaly_lib.detect_data_anomalies(
                rows, spec, z_threshold=args.sensitivity))
            found.extend(anomaly_lib.detect_identical_value_clusters(
                rows, spec))
            found.extend(anomaly_lib.detect_consistency_violations(rows, spec))
            found.extend(anomaly_lib.detect_zero_filled_fields(rows, spec))
            if not incomplete_by_spec.get(spec.key):
                found.extend(anomaly_lib.detect_record_change_anomalies(
                    prev_snapshots.get(spec.key), rows, spec))
                found.extend(anomaly_lib.detect_group_disappearance(
                    prev_snapshots.get(spec.key), rows, spec))
        for key, d in dedup_info.items():
            found.append(anomaly_lib.dedup_anomaly(
                key, d["removed"], d["examples"], d["id_field"])
            )
        print(f"  🔎 Найдено на уровне данных: {len(found)}")
    else:
        print("\n4️⃣ Поиск аномалий пропущен (--no-anomalies).")

    # ── 5. Выгрузка ──
    print("\n5️⃣ Сохранение данных...")
    skipped_notes = [
        {"Категория": f"{(src.get(key).title or key)}: сравнение пропущено",
         "ID": "", "Название": "", "Поле": "",
         "Было": "источник собран не полностью", "Стало": ""}
        for key in incomplete_by_spec if incomplete_by_spec.get(key) and key in normalized
    ]
    comparison_rows = all_changes + skipped_notes or [{"Информация":
        "Первый запуск — сравнивать не с чем" if is_first_run else "Изменений не найдено"}]

    redcat_tables = {k: v for k, v in normalized.items()
                     if not (src.get(k) and src.get(k).external)}
    external_tables = {k: v for k, v in normalized.items()
                       if src.get(k) and src.get(k).external}
    # Незавершённый сбор не должен затирать прошлый снимок (см.
    # keep_on_incomplete) — иначе прогон с таймаутами оставляет в базе обрывок
    # вместо полных данных, и это выглядит как «данных стало меньше».
    for key, rows in (protect_incomplete(redcat_tables, incomplete_by_spec, DATA_DB)
                      + protect_incomplete(external_tables, incomplete_by_spec,
                                           EXTERNAL_DB)):
        spec = src.get(key)
        print(f"  🛡️ [{key}] прогон неполный — в базе остаются {rows} строк "
              f"прошлого запуска (порог: REDCAT_KEEP_ON_INCOMPLETE=0)")
        logging.warning("[%s] неполный сбор: таблица не перезаписана, в базе "
                        "осталось %d строк", key, rows)
    redcat_tables["comparison_vs_previous"] = comparison_rows
    if external_tables:
        external_tables["comparison_vs_previous"] = comparison_rows

    files_written = []
    storage.write_sqlite(DATA_DB, redcat_tables)
    files_written.append(DATA_DB)
    print(f"  🗄️ SQLite (Redcat): {DATA_DB.name}")
    if external_tables:
        storage.write_sqlite(EXTERNAL_DB, external_tables)
        files_written.append(EXTERNAL_DB)
        print(f"  🗄️ SQLite (внешние): {EXTERNAL_DB.name}")

    columnar = storage.write_columnar(OUTPUT_DIR, redcat_tables, timestamp)
    if external_tables:
        columnar += storage.write_columnar(OUTPUT_DIR, external_tables,
                                           f"{timestamp}_ext")
    files_written.extend(columnar)
    if columnar:
        kind = "Parquet" if columnar[0].suffix == ".parquet" else "CSV"
        print(f"  📦 {kind}: {len(columnar)} файл(ов)")
        # Выгрузка пишется на каждый прогон и каждой таблицей — без уборки
        # папка reports/ разрастается до тысяч csv и её становится стыдно
        # открывать ни в веб-интерфейсе, ни человеку.
        removed = storage.prune_columnar(OUTPUT_DIR)
        if removed:
            print(f"  🧹 Удалено старых выгрузок: {removed}")

    if args.excel:
        ok, warns = storage.write_excel(
            OUTPUT_DIR / f"redcat_export_{timestamp}.xlsx",
            {k[:31]: v for k, v in redcat_tables.items()})
        for w in warns:
            print(f"  ⚠️ {w}")
        if ok:
            print("  📊 Excel записан")

    for key, snap in new_snapshots.items():
        save_snapshot(key, snap)

    try:
        from redcat.quality import hc_crosscheck
        apt_spec = next((sp for sp in specs if sp.key == "apartments"), None) or src.get("apartments")
        hc_crosscheck.run_from_scraper(normalized, load_snapshot, apt_spec, OUTPUT_DIR, timestamp)
    except Exception:  # noqa: BLE001
        logging.exception("Перекрёстная проверка ЖК не выполнена")
        print("  ⚠️ Перекрёстная проверка ЖК не выполнена — подробности в redcat_scraper.log")

    # ── 6. Метрики запуска ──
    print("\n6️⃣ История запусков...")
    primary = max(normalized, key=lambda k: len(normalized[k]))
    metrics = run_stats.compute_generic_metrics(
        normalized=normalized, totals=totals, changes=all_changes,
        incomplete=any_incomplete, started_at=run_started_at,
        finished_at=datetime.now(), primary=primary,
        primary_spec=src.get(primary),
        all_specs={sp.key: sp for sp in specs},
    )
    # Покрытие сверки витрина↔источники — в метрики запуска (колонки
    # <key>_coverage_right_pct): просадка покрытия становится видна
    # графиком в истории, а не ручным разбором сравнений.
    coverage_rep = {}
    try:
        from redcat.quality import coverage as cov
        coverage_rep = cov.report_from_normalized(normalized, specs)
        for k, c in coverage_rep.items():
            if c.get("coverage_right_pct") is not None:
                col = run_stats._ensure_column(
                    f"{k}_coverage_right_pct", "REAL")
                metrics[col] = c["coverage_right_pct"]
    except Exception:  # noqa: BLE001
        logging.exception("Покрытие сверки не посчитано")
    # Число изменений по каждому источнику — нужно feed_health для правила
    # «фид заморожен»: объём может прыгать, а содержимое три запуска подряд
    # не меняться ровно никак (случай etalon).
    for k, n in changes_by_spec.items():
        col = run_stats._ensure_column(f"{k}_changes", "INTEGER")
        metrics[col] = n
    # Что network_summary() печатает в итоге — то же самое уходит в историю
    # (guard_stats/limiter_stats снимаем один раз, чтобы строка и колонки
    # не расходились). Счётчик guard'а на процесс общий: если сборщик
    # запущен внутри веб-морды, туда попадают и блокировки веб-страницы.
    guard_stats = {"blocked": api_guard.blocked_count(),
                   "breakers": circuit_breaker_snapshot()}
    limiter_stats = _RATE_LIMITERS.snapshot()
    for col, value in network_metrics(guard_stats, limiter_stats).items():
        col = run_stats._ensure_column(col, "INTEGER")
        metrics[col] = value
    run_id = run_stats.save_run(STATS_DB, metrics)

    for spec in specs:
        if spec.key in profiles:
            quality.save_profile(STATS_DB, spec.key, run_id, profiles[spec.key])
        if spec.key in normalized and spec.numeric_fields:
            storage.append_record_history(
                STATS_DB, spec.key, run_id, normalized[spec.key],
                spec.id_field, spec.numeric_fields,
                run_started_at.isoformat(timespec="seconds"))
    storage.prune_record_history(STATS_DB, KEEP_RECORD_HISTORY_RUNS)

    history = run_stats.load_history(STATS_DB, limit=100)

    # ── 6b. Здоровье фидов: замороженный/пропавший источник — сразу в лог,
    # откуда строка попадает в телеграм-дайджест. ──
    try:
        from redcat.quality import feed_health
        states = feed_health.check(history, specs={sp.key: sp for sp in specs})
        rep = feed_health.format_report(states)
        if "замечаний нет" not in rep:
            print("\n📡 Здоровье фидов:\n" + rep)
    except Exception:  # noqa: BLE001
        logging.exception("Проверка здоровья фидов не выполнена")
    if coverage_rep:
        print("\n📊 Покрытие витрины источниками (сверка по ЖК):")
        for k, c in sorted(coverage_rep.items(),
                           key=lambda kv: -(kv[1].get("coverage_right_pct") or 0)):
            if c.get("coverage_right_pct") is not None:
                print(f"   {k:22} {c['coverage_right_pct']:5.1f}% витрины "
                      f"({c['rows_right_matched']}/{c['rows_right_total']})")

    if not args.no_anomalies:
        found.extend(anomaly_lib.detect_history_anomalies(
            history, z_threshold=args.sensitivity))
        for spec in specs:
            if spec.key not in normalized or incomplete_by_spec.get(spec.key):
                continue
            found.extend(anomaly_lib.detect_frozen_records(
                STATS_DB, spec.key, normalized[spec.key], spec))
    summary = anomaly_lib.summarize(found)
    storage.save_anomalies(STATS_DB, run_id, summary["items"],
                           run_started_at.isoformat(timespec="seconds"))
    print(f"  📈 Запуск #{run_id} записан (всего запусков: {len(history)}).")

    # ── 7. Дашборд ──
    dashboard = report_html.build_dashboard(
        history, DASHBOARD_FILE, files_written, summary,
        storage.load_anomaly_counts(STATS_DB))
    if dashboard:
        print(f"  📊 Дашборд: {dashboard}")

    # ── Итог ──
    print("\n" + "=" * 56)
    for key, rows in normalized.items():
        tag = " [внешний]" if (src.get(key) and src.get(key).external) else ""
        delta = run_stats.format_delta(history, f"{key}_count") if len(history) > 1 else ""
        print(f"   {key}: {len(rows)}{delta}{tag}")
    # Строки без id_field молча выпадают из снапшота (и из сравнения
    # запусков) — выводим их суммарно в итоге, чтобы это было видно.
    if id_less_by_spec:
        _n = sum(id_less_by_spec.values())
        _det = ", ".join(f"{k}: {v}" for k, v in sorted(id_less_by_spec.items()))
        print(f"\n⚠️ В снапшот не попали строки без id_field: {_n} "
              f"({_det}) — изменения по ним неотслеживаемы.")
    counts = summary["counts"]
    if summary["total"]:
        print(f"\n🔎 Аномалии: критичных {counts.get('critical', 0)}, "
              f"предупреждений {counts.get('warning', 0)}, "
              f"информационных {counts.get('info', 0)}")
        for a in summary["items"][:5]:
            icon = {"critical": "🔴", "warning": "🟡"}.get(a["severity"], "🔵")
            print(f"   {icon} {a['message']}")
        if summary["total"] > 5:
            print(f"   … ещё {summary['total'] - 5} — смотрите дашборд.")
    else:
        print("\n🔎 Аномалий не обнаружено.")

    if any_incomplete:
        print("\n⚠️ Часть данных не догрузилась — запуск помечен как неполный. "
              "Подробности в redcat_scraper.log")

    # Сеть прогона: пропущенные из-за 429 страницы выглядят как «данных
    # просто столько» — без этих строк недобор неотличим от тишины API.
    print("\n" + network_summary(guard_stats, limiter_stats))
    for line in lane_summary(outcome):
        print(line)

    if args.fail_on_critical and counts.get("critical"):
        print("\n❌ Есть критичные аномалии — выход с кодом 2.")
        return 2
    return 0


# ──────────────────────────────────────────────────────────────
#  ИТОГ ПО СЕТИ
# ──────────────────────────────────────────────────────────────
def _as_int(value, default=0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _guard_parts(guard_stats):
    """(блокировки, снимок breaker'ов) из того, что дал вызывающий.

    Форма — на совести вызывающего: int (api_guard.blocked_count()) либо
    {"blocked": int, "breakers": circuit_breaker_snapshot()}. Пустой или
    кривой снимок означает «ничего не известно», а не падение итога прогона.
    """
    if guard_stats is None:
        return 0, {}
    if isinstance(guard_stats, (int, float)):
        return _as_int(guard_stats), {}
    if not isinstance(guard_stats, dict):
        return 0, {}
    breakers = guard_stats.get("breakers") or {}
    if not isinstance(breakers, dict):
        breakers = {}          # кривой снимок = «неизвестно», но не падение
    return _as_int(guard_stats.get("blocked")), breakers


def _cooldown_sources(breakers) -> list:
    """Источники, у которых breaker срабатывал (open/half_open/был взрыв)."""
    out = []
    for key, st in (breakers or {}).items():
        if not isinstance(st, dict):
            continue
        if (st.get("state") in ("open", "half_open")
                or _as_int(st.get("total_opens"))
                or _as_int(st.get("consecutive_failures"))):
            out.append((key, st))
    return sorted(out, key=lambda kv: str(kv[0]))


def lane_summary(outcome) -> list:
    """Что показал бюджет хоста за прогон.

    Параллельный сбор без этой строки выглядит как «просто стало быстрее», и
    непонятно за счёт чего: ждали ли источники друг друга в лагерях или сервер
    сам тянет столько, сколько ему просят. `overflow` — запросы, ушедшие сверх
    бюджета после потолка ожидания: их много = параллельность пора убавлять.
    """
    workers = (outcome or {}).get("workers", 1)
    waves = (outcome or {}).get("plan", {}).get("depth", 0)
    cap = scrape_hostlane.cap()
    lines = [f"🧵 Источников одновременно: {workers} (волн: {waves}), "
             f"бюджет хоста: {cap or 'без лимита'}"]
    snap = scrape_hostlane.snapshot()
    for host, st in sorted(snap.items()):
        if not (st["waited_requests"] or st["overflow"]):
            continue
        lines.append(
            f"   🚦 {host}: пик {st['peak']}/{st['cap']}, ждали слота "
            f"{st['waited_requests']} из {st['requests']} запросов "
            f"({st['waited_sec']:.0f} с суммарно)"
            + (f", сверх бюджета прошло {st['overflow']}" if st["overflow"] else ""))
    return lines


def _throttled_hosts(limiter_stats) -> list:
    """Хосты, реально упёршиеся в лимит частоты: бакет пуст или в паузе
    после Retry-After (токены пополняются со скоростью rate)."""
    out = []
    for host, st in (limiter_stats or {}).items():
        if not isinstance(st, dict):
            continue
        try:
            tokens = float(st.get("tokens", 0.0))
        except (TypeError, ValueError):
            continue
        if tokens < 1.0:
            out.append((str(host), _as_float(st.get("rate"))))
    return sorted(out, key=lambda kv: kv[0])


def network_metrics(guard_stats, limiter_stats) -> dict:
    """Те же наблюдения числами — в колонки истории запусков.

    Имена без суффикса *_count: feed_health считает всякую такую колонку
    отдельным источником и придумал бы фантомный фид.
    """
    blocked, breakers = _guard_parts(guard_stats)
    cooling = _cooldown_sources(breakers)
    return {
        "network_blocked": blocked,
        "network_cooldown_sources": sum(
            1 for _, st in cooling if st.get("state") in ("open", "half_open")),
        "network_breaker_opens": sum(
            _as_int(st.get("total_opens")) for st in breakers.values()
            if isinstance(st, dict)),
        "network_limited_hosts": len(_throttled_hosts(limiter_stats)),
    }


def network_summary(guard_stats, limiter_stats) -> str:
    """Честная и компактная сводка: guard, breaker'ы, лимиты частоты.

    Ничего не считает сама — только разворачивает готовые снимки
    (api_guard.blocked_count(), circuit_breaker_snapshot(),
    HostRateLimiters.snapshot()). Чистый прогон — одна короткая строка без
    тревожных значков: сводка не должна выглядеть отчётом об инциденте,
    когда инцидента не было.
    """
    blocked, breakers = _guard_parts(guard_stats)
    cooling = _cooldown_sources(breakers)
    throttled = _throttled_hosts(limiter_stats)
    if not (blocked or cooling or throttled):
        return ("🌐 Сеть: чисто — guard не блокировал запросов, "
                "breaker'ы и лимит частоты не срабатывали.")
    lines = ["🌐 Сеть за прогон:"]
    if blocked:
        lines.append(f"   ⛔ Запросов на запись заблокировано: {blocked}")
    for key, st in cooling:
        state = st.get("state", "closed")
        reason = st.get("last_reason") or "причина не записана"
        if state == "open":
            left = _as_float(st.get("open_remaining_sec"))
            lines.append(f"   🔌 {key}: breaker открыт, cooldown ещё "
                         f"{left:.0f} сек ({reason})")
        elif state == "half_open":
            lines.append(f"   🔌 {key}: cooldown прошёл, идёт пробный "
                         f"запрос ({reason})")
        else:
            lines.append(f"   🔌 {key}: breaker срабатывал "
                         f"{_as_int(st.get('total_opens'))}× ({reason}), "
                         f"сейчас закрыт")
    for host, rate in throttled:
        lines.append(f"   🚦 {host}: бакет частоты пуст — запросы ждали "
                     f"разрешения ({rate:g} запр/сек)")
    return "\n".join(lines)


if __name__ == "__main__":
    from redcat.core import safe_stdout
    safe_stdout.enable()
    sys.exit(main())
