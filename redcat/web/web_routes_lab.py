"""web_routes_lab — маршруты «лаборатории»: запросы, снимки, связи, обработка,
бэкапы, машина времени, cron и оповещения.

Почему отдельный миксин
-----------------------
`web_routes_get.py` и `web_routes_post.py` разрослись до сотен строк, и
вписывать туда ещё шесть блоков было бы хуже для читателя. Здесь один файл
и один договор: метод возвращает True, если маршрут его, и False — если нет,
тогда основной диспетчер доходит до своей обычной 404-ответки.

Правила, общие для всех маршрутов файла
---------------------------------------
* Собранные базы открываются только на чтение; пишут эти маршруты лишь в
  studio.db (слой пользователя) и в папку backups.
* Ошибки пользователя (ValueError из модулей) — 400 с текстом причины.
  Неожиданное падение — 500 одной строкой через `self._fail`.
* Пустые данные не выдаются за сбой и наоборот: `reason_kind` есть в
  ответах там, где пустота двусмысленна.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from redcat.collection import cron_spec
from redcat.data import (alert_plan, analytics_kit, backups, dataops,
                         dictionary, do_sql, duplicates, empty_fields,
                         field_deps, field_profile,
                         find_everywhere,
                         link_candidates, links, number_scale, record_dossier,
                         saved_queries,
                         similar_values, text_hygiene, uniqueness,
                         value_formats)
from redcat.data import (do_core, segments, snapshot_pair, snapshots,
                         studio_store as store, timetravel, workflow)
from redcat.quality import alerts
from redcat.reporting import printable
from redcat.web import web_alerts
from redcat.web.web_config import (DATA_DB, EXTERNAL_DB, OUTPUT_DIR, STATS_DB,
                                   STUDIO_DB)


BACKUP_DIR = OUTPUT_DIR / "backups"

# Куда разрешено возвращать копии: имя → путь. Без этого списка «restore»
# превратился бы в «запиши файл куда скажут».
BACKUP_TARGETS = {
    "redcat_data": DATA_DB,
    "external_data": EXTERNAL_DB,
    "run_stats": STATS_DB,
    "studio": STUDIO_DB,
}


class LabRoutes:
    """Маршруты новых блоков. Возвращают True, когда маршрут обработан."""

    # ── мелочь, без которой маршруты начинают врать ────────────────────────
    def _lab_int(self, value, name, default, minimum=1, maximum=5000):
        """(число, ошибка): мусор в query не должен превращаться в 500."""
        if value is None or str(value).strip() == "":
            return default, None
        text = str(value).strip()
        if "_" in text:
            return None, f"{name}={value} — подчёркивания недопустимы"
        try:
            num = int(text)
        except ValueError:
            return None, f"«{value}» — {name} должен быть целым числом"
        if not minimum <= num <= maximum:
            return None, f"{name}={num} вне диапазона {minimum}…{maximum}"
        return num, None

    def _lab_table_db(self, table):
        from redcat.web.web_data import db_for_table
        return db_for_table(table)

    def _bad(self, message, status=400):
        return self._error(message, status) or True

    # ── GET ─────────────────────────────────────────────────────────────────
    def _api_lab_get(self, route, one) -> bool:
        if route == "lab_summary":
            return self._lab_summary()

        if route == "saved_queries":
            return self._send({
                "items": saved_queries.list_queries(STUDIO_DB),
                "databases": _databases(),
            }) or True

        if route == "snapshot_list":
            return self._send({
                "items": snapshots.list_snapshots(STUDIO_DB),
                "stats": snapshots.stats(STUDIO_DB),
            }) or True

        if route == "snapshot_rows":
            sid, error = self._lab_int(one("id"), "id", 0, 0, 10 ** 9)
            if error:
                return self._bad(error)
            limit, error = self._lab_int(one("limit"), "limit", 200, 1, 2000)
            if error:
                return self._bad(error)
            offset, error = self._lab_int(one("offset"), "offset", 0, 0, 10 ** 9)
            if error:
                return self._bad(error)
            snap = snapshots.get_snapshot(STUDIO_DB, sid)
            if snap is None:
                return self._bad("Снимок не найден", 404)
            return self._send({"snapshot": snap,
                               "rows": snapshots.rows(STUDIO_DB, sid, limit,
                                                      offset)}) or True

        if route == "snapshot_diff":
            sid, error = self._lab_int(one("id"), "id", 0, 0, 10 ** 9)
            if error:
                return self._bad(error)
            try:
                return self._send(snapshots.diff(STUDIO_DB, sid)) or True
            except ValueError as e:
                return self._bad(str(e))

        if route == "snapshot_pair":
            return self._snapshot_pair(one)

        if route == "segment_list":
            return self._send({
                "items": segments.list_segments(STUDIO_DB),
                "databases": _databases(),
            }) or True

        if route == "segment_measure":
            return self._segment_measure(one)

        if route == "segment_overlap":
            return self._segment_overlap(one)

        if route == "link_list":
            return self._send({"items": links.list_links(STUDIO_DB)}) or True

        if route == "link_check":
            lid, error = self._lab_int(one("id"), "id", 0, 0, 10 ** 9)
            if error:
                return self._bad(error)
            link = links.get(STUDIO_DB, lid)
            if link is None:
                return self._bad("Связь не найдена", 404)
            return self._send(links.check(
                STUDIO_DB, lid, self._lab_table_db(link["left_source"]),
                self._lab_table_db(link["right_source"]))) or True

        if route == "link_candidates":
            return self._link_candidates(one)

        if route == "record_dossier":
            return self._record_dossier(one)

        if route == "empty_fields":
            return self._empty_fields(one)

        if route == "field_profile":
            return self._field_profile(one)

        if route == "dupe_groups":
            return self._dupe_groups(one)

        if route == "uniqueness":
            return self._uniqueness(one)

        if route == "value_formats":
            return self._value_formats(one)

        if route == "number_scale":
            return self._number_scale(one)

        if route == "text_hygiene":
            return self._text_hygiene(one)

        if route == "field_deps":
            return self._field_deps(one)

        if route == "link_rows":
            lid, error = self._lab_int(one("id"), "id", 0, 0, 10 ** 9)
            if error:
                return self._bad(error)
            link = links.get(STUDIO_DB, lid)
            if link is None:
                return self._bad("Связь не найдена", 404)
            value = one("value", "")
            size, serr = self._lab_int(one("limit"), "limit", 100, 1, 1000)
            if serr:
                return self._bad(serr)
            return self._send(links.linked_rows(
                STUDIO_DB, lid, value,
                self._lab_table_db(link["left_source"]),
                self._lab_table_db(link["right_source"]), page_size=size)) or True

        if route == "workflow_board":
            return self._send(workflow.board(STUDIO_DB,
                                             one("source") or None)) or True

        if route == "workflow_get":
            table = one("table", "")
            rid = one("id", "")
            if not table or rid == "":
                return self._bad("Нужны таблица и id записи")
            return self._send({
                "state": workflow.get_state(STUDIO_DB, table, rid),
                "statuses": workflow.DEFAULT_STATUSES,
            }) or True

        if route == "backup_list":
            data = backups.list_backups(BACKUP_DIR)
            data["targets"] = sorted(BACKUP_TARGETS)
            return self._send(data) or True

        if route == "backup_verify":
            stamp = one("stamp", "")
            return self._send(backups.verify(BACKUP_DIR, stamp)) or True

        if route == "timetravel_availability":
            table = one("table", "")
            db = self._lab_table_db(table) if table else DATA_DB
            return self._send(timetravel.availability(db)) or True

        if route in ("timetravel_timeline", "timetravel_asof",
                     "timetravel_between"):
            table = one("table", "")
            rid = one("id", "")
            if not table or rid == "":
                return self._bad("Нужны таблица и id записи")
            db = self._lab_table_db(table)
            try:
                if route == "timetravel_timeline":
                    limit, e = self._lab_int(one("limit"), "limit", 500, 1, 5000)
                    if e:
                        return self._bad(e)
                    payload = timetravel.record_timeline(db, table, rid, limit)
                elif route == "timetravel_asof":
                    moment = one("at", "")
                    if not moment:
                        return self._bad("Нужна дата (at=ГГГГ-ММ-ДД)")
                    payload = timetravel.as_of(db, table, rid, moment)
                else:
                    payload = timetravel.changed_between(
                        db, table, rid, one("start", ""), one("finish", ""))
            except ValueError as e:
                return self._bad(str(e))
            return self._send(payload) or True

        if route == "cron_preview":
            spec = one("spec", "")
            now = _now_or_none(one("now"))
            return self._send(cron_spec.preview(spec, now)) or True

        if route == "alerts_status":
            limit, error = self._lab_int(one("limit"), "limit", 50, 1, 500)
            if error:
                return self._bad(error)
            return self._send(web_alerts.status(STUDIO_DB, limit)) or True

        if route == "report_list":
            return self._send({"items": printable.list_reports(STUDIO_DB),
                               "limit_max": printable.LIMIT_MAX}) or True

        if route == "report_page":
            return self._report_page(one)

        if route == "dictionary_view":
            return self._dictionary_view(one)

        if route == "dictionary_index":
            return self._send(dictionary_index()) or True

        if route in ("analytics_schema", "analytics_groups",
                     "analytics_scatter", "analytics_series",
                     "analytics_pareto", "analytics_pivot",
                     "analytics_distribution", "analytics_similar"):
            return self._analytics(one, route.split("analytics_")[1])

        if route == "analytics_compare":
            return self._compare(one)

        if route == "find":
            return self._find(one)

        if route == "alert_plan":
            return self._alert_plan(one)

        return False

    # ── аналитика по собранным данным ───────────────────────────────────────
    def _analytics_inventory(self) -> dict:
        """Сколько таблиц блок вообще видит: аналитика ничего не накапливает.

        Плашка «аналитика: 0» на Обзоре означала бы «модуль пустой», если бы
        считалась по сохранённым объектам. Здесь счётчик — количество доступных
        для разбора таблиц, и это честно: пусто тогда, когда собирать нечего.
        """
        total = 0
        seen = []
        for db_id, path in (("redcat", DATA_DB), ("external", EXTERNAL_DB)):
            try:
                if not Path(str(path)).exists():
                    continue
                names = analytics_kit.table_names(path)
            except (OSError, sqlite3.Error, do_core.DataError):
                continue
            if names:
                seen.append(db_id)
                total += len(names)
        return {"tables": total, "databases": seen}

    def _lab_db_id(self, table) -> str:
        """В какой из читаемых баз живёт таблица — именем, а не путём.

        Имя нужно, чтобы результат аналитики можно было передать в печатный
        отчёт: тотResolver базу именно по `db`, а не по пути на диске.
        """
        try:
            return ("external" if self._lab_table_db(table) == EXTERNAL_DB
                    else "redcat")
        except Exception:                                       # noqa: BLE001
            return "redcat"

    def _analytics_filter(self, one):
        """Один фильтр field/op/value — те же словари, что у SQL-консоли."""
        field = (one("field", "") or "").strip()
        if not field:
            return None
        return [{"field": field, "op": (one("op", "") or "eq").strip(),
                 "value": one("value", "")}]

    def _analytics(self, one, kind) -> bool:
        table = (one("table", "") or "").strip()
        if not table:
            return self._bad("Нужно выбрать таблицу")
        db = self._lab_table_db(table)
        db_id = self._lab_db_id(table)
        filters = self._analytics_filter(one)
        match = (one("match", "") or "AND").strip()

        if kind == "schema":
            payload = dict(analytics_kit.schema(db, table))
            payload["db"] = db_id
            payload.update(analytics_kit.OPTION_LABELS)
            return self._send(payload) or True

        limit_default = {"groups": 60, "series": 400, "pareto": 200,
                         "pivot": 60, "distribution": 12,
                         "similar": 20}.get(kind, 60)
        limit, error = self._lab_int(one("limit"), "limit", limit_default,
                                     1, 2000)
        if error:
            return self._bad(error)
        agg = (one("agg", "") or ("avg" if kind == "groups" else "count")).strip()

        try:
            if kind == "groups":
                got = analytics_kit.groups(
                    db, table, (one("dimension", "") or "").strip(),
                    (one("metric", "") or "").strip(), agg=agg,
                    filters=filters, match=match, limit=limit)
            elif kind == "scatter":
                got = analytics_kit.scatter(
                    db, table, (one("x", "") or "").strip(),
                    (one("y", "") or "").strip(), filters=filters, match=match)
            elif kind == "series":
                got = analytics_kit.series(
                    db, table, (one("date", "") or "").strip(),
                    granularity=(one("granularity", "") or "month").strip(),
                    metric=(one("metric", "") or "").strip() or None,
                    agg=agg, filters=filters, match=match, limit=limit)
            elif kind == "pivot":
                got = analytics_kit.pivot(
                    db, table, (one("row", "") or "").strip(),
                    (one("col", "") or "").strip(),
                    metric=(one("metric", "") or "").strip() or None,
                    agg=agg, filters=filters, match=match, max_rows=limit)
            elif kind == "distribution":
                got = analytics_kit.distribution(
                    db, table, (one("dimension", "") or "").strip(),
                    bins=limit, filters=filters, match=match)
            elif kind == "similar":
                # порог похожести выбирает человек: 0,8 склеит «ул.» с «улица»,
                # 0,95 — не склеит ничего. Подставить своё значение молча было
                # бы обманом, поэтому пустой параметр трактуется открыто.
                raw = (one("threshold", "") or "").strip()
                try:
                    thr = float(raw) if raw else similar_values.DEFAULT_THRESHOLD
                except ValueError:
                    raise ValueError("Похожесть должно быть числом от 0,05 до 1")
                if not 0.05 <= thr <= 1.0:
                    raise ValueError("Похожесть должно быть числом от 0,05 до 1")
                got = similar_values.scan(
                    db, table, (one("dimension", "") or "").strip(),
                    threshold=thr, filters=filters, match=match, limit=limit)
            else:
                got = analytics_kit.ranking(
                    db, table, (one("dimension", "") or "").strip(),
                    metric=(one("metric", "") or "").strip() or None,
                    agg=agg, filters=filters, match=match, limit=limit)
        except (ValueError, do_core.DataError) as e:
            return self._bad(analytics_kit.human_reason(
                getattr(e, "message", None) or str(e)))
        got["db"] = db_id
        got["table"] = table
        return self._send(got) or True

    def _side(self, one, prefix):
        """Одна выборка сравнения: `<prefix>_field / _op / _value` или пусто.

        Пустая сторона — это «вся таблица», а не ошибка: «все лоты против
        лотов со скидкой» законный вопрос. Ошибка начинается там, где условие
        есть, а поля нет: человек набрал «не равно „скидка“», но не выбрал,
        по чему сравнивать.
        """
        field = (one(prefix + "_field", "") or "").strip()
        op = (one(prefix + "_op", "") or "").strip()
        value = one(prefix + "_value", "")
        if not field and not (op or (value or "").strip()):
            return []
        if not field:
            raise ValueError(f"У {('первой' if prefix == 'a' else 'второй')}"
                             " выборки не указано поле")
        return [{"field": field, "op": op or "eq", "value": value}]

    def _compare(self, one) -> bool:
        table = (one("table", "") or "").strip()
        if not table:
            return self._bad("Нужно выбрать таблицу")
        db = self._lab_table_db(table)
        db_id = self._lab_db_id(table)
        limit, error = self._lab_int(one("limit"), "limit", 12, 1, 40)
        if error:
            return self._bad(error)
        fields = [f.strip() for f in (one("fields", "") or "").split(",")
                  if f.strip()]
        try:
            got = analytics_kit.compare(
                db, table, a=self._side(one, "a"), b=self._side(one, "b"),
                agg=(one("agg", "") or "avg").strip(),
                fields=fields or None,
                match=(one("match", "") or "AND").strip(), limit=limit)
        except (ValueError, do_core.DataError) as e:
            return self._bad(analytics_kit.human_reason(
                getattr(e, "message", None) or str(e)))
        got["db"] = db_id
        got["table"] = table
        return self._send(got) or True

    # ── кандидаты связей между двумя таблицами ──────────────────────────────
    def _link_candidates(self, one) -> bool:
        """Программа перебирает формы имён, а человек подтверждает цифрами.

        Каждая пара считается тем же движком, что проверяет объявленную связь,
        поэтому «кандидат» и «проверка связи» не могут показать разные проценты.
        """
        table = (one("table", "") or "").strip()
        table2 = (one("table2", "") or "").strip()
        if not table or not table2:
            return self._bad("Нужно выбрать обе таблицы: левую и правую")
        limit, error = self._lab_int(one("limit"), "limit", 12, 1, 40)
        if error:
            return self._bad(error)
        got = link_candidates.suggest(
            STUDIO_DB, self._lab_table_db(table), table,
            self._lab_table_db(table2), table2, limit=limit)
        got["a"]["db"] = self._lab_db_id(table)
        got["b"]["db"] = self._lab_db_id(table2)
        if not got.get("ok"):
            return self._bad(got.get("reason") or "связь не посчиталась")
        return self._send(got) or True

    def _record_dossier(self, one) -> bool:
        """Что связано с одной записью — по всем объявленным связям сразу.

        Ответ отдаётся даже когда досье пустое: «связей не объявили» и «такой
        таблицы нет» человек чинит разными руками, и экран обязан показать
        разницу, а не превращать её в 400.
        """
        table = (one("table", "") or "").strip()
        field = (one("field", "") or "").strip()
        value = (one("value", "") or "").strip()
        if not table or not field or not value:
            return self._bad("Нужны таблица, поле и значение записи")
        size, error = self._lab_int(one("limit"), "limit",
                                    record_dossier.PAGE_DEFAULT, 1,
                                    record_dossier.PAGE_MAX)
        if error:
            return self._bad(error)
        from redcat.web.web_data import db_for_table
        got = record_dossier.build(STUDIO_DB, table, field, value,
                                   db_for_table, page_size=size)
        got["db"] = self._lab_db_id(table)
        return self._send(got) or True

    # ── «провалы»: сколько в поле настоящих значений ────────────────────────

    def _empty_fields(self, one) -> bool:
        """Профиль полей всей таблицы, а не выборки.

        Экран «📖 Словарь» отвечает на «описано ли поле и кто за него
        отвечает», здесь другой вопрос: «есть ли в поле данные». Ответ
        отдаётся и когда он пустой: «в таблице нет строк» и «нет такой
        таблицы» чинят разными руками.
        """
        table = (one("table", "") or "").strip()
        if not table:
            return self._bad("Нужно выбрать таблицу: посчитать провалы по всем"
                             " базе нельзя")
        cap, error = self._lab_int(one("limit"), "limit",
                                   empty_fields.MAX_FIELDS, 1,
                                   empty_fields.MAX_FIELDS)
        if error:
            return self._bad(error)
        started = time.perf_counter()
        got = empty_fields.scan(self._lab_table_db(table), table,
                                max_fields=cap)
        # время в ответе: заглушки узнаёт Python-функция, и проход по десяткам
        # тысяч строк выглядит как зависший запрос, если цифр нет
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        got["db"] = self._lab_db_id(table)
        return self._send(got) or True

    def _field_profile(self, one) -> bool:
        """Перепись настоящих значений одного поля по всей таблице.

        Ответ отдаётся и когда перепись пуста: «в поле одни заглушки» и «нет
        такого поля» — разное, и человек чинит их разными руками.
        """
        table = (one("table", "") or "").strip()
        field = (one("field", "") or "").strip()
        if not table or not field:
            return self._bad("Нужны таблица и поле: профилировать поле по"
                             " имени таблицы нельзя")
        cap, error = self._lab_int(one("top"), "top",
                                   field_profile.TOP_DEFAULT, 1,
                                   field_profile.TOP_MAX)
        if error:
            return self._bad(error)
        started = time.perf_counter()
        got = field_profile.profile(self._lab_table_db(table), table, field,
                                    top=cap)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        got["db"] = self._lab_db_id(table)
        return self._send(got) or True

    def _dupe_groups(self, one) -> bool:
        """Группы повторяющихся строк по выбранным ключевым полям.

        Ключей может быть несколько, и порядок их не важен; мусор в списке
        (пустые имена, повторы) убирает движок, а не маршрут. Ответ отдаётся и
        когда групп нет: «дубликатов нет» и «нет такого поля» — разные новости.
        """
        table = (one("table", "") or "").strip()
        if not table:
            return self._bad("Нужно выбрать таблицу и хотя бы одно ключевое"
                             " поле")
        keys = [k.strip() for k in (one("keys", "") or "").split(",")
                if k.strip()]
        if not keys:
            return self._bad("Нужно выбрать хотя бы одно ключевое поле:"
                             " искать дубликаты «по ничему» нельзя")
        cap, error = self._lab_int(one("limit"), "limit",
                                   duplicates.LIMIT_DEFAULT, 1,
                                   duplicates.LIMIT_MAX)
        if error:
            return self._bad(error)
        started = time.perf_counter()
        got = duplicates.find(self._lab_table_db(table), table, keys,
                              limit=cap)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        got["db"] = self._lab_db_id(table)
        return self._send(got) or True

    def _uniqueness(self, one) -> bool:
        """Сколько разных настоящих написаний в каждом поле всей таблицы.

        Экран выбирает по этому ответу ключ для «👯 Дубликатов», поэтому маршрут
        отдаёт и таблицы без ключей: «ключа нет» — тоже результат, а не ошибка.
        """
        table = (one("table", "") or "").strip()
        if not table:
            return self._bad("Нужно выбрать таблицу: уникальность поля без"
                             " таблицы проверить нельзя")
        cap, error = self._lab_int(one("limit"), "limit",
                                   uniqueness.MAX_FIELDS, 1,
                                   uniqueness.MAX_FIELDS)
        if error:
            return self._bad(error)
        started = time.perf_counter()
        got = uniqueness.scan(self._lab_table_db(table), table,
                              max_fields=cap)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        got["db"] = self._lab_db_id(table)
        return self._send(got) or True

    def _value_formats(self, one) -> bool:
        """В каких написаниях приходит значение поля — по всей таблице.

        Ответ отдаётся и когда писать нечего: «в поле нет настоящих значений» и
        «нет такого поля» — разные новости, первую чинят сбором, вторую — именем.
        """
        table = (one("table", "") or "").strip()
        field = (one("field", "") or "").strip()
        if not table or not field:
            return self._bad("Нужны таблица и поле: форму значения без поля"
                             " не назвать")
        started = time.perf_counter()
        got = value_formats.scan(self._lab_table_db(table), table, field)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        got["db"] = self._lab_db_id(table)
        return self._send(got) or True

    def _number_scale(self, one) -> bool:
        """Порядок величин по числовым полям таблицы: где единицы подменены.

        Поля можно не перечислять — тогда считаются все колонки таблицы, до
        предела `MAX_FIELDS`; список сужает перепись, если человек ищет
        подмену единиц в заведомо одном месте.
        """
        table = (one("table", "") or "").strip()
        if not table:
            return self._bad("Нужно выбрать таблицу: порядок величин считается"
                             " по таблице целиком")
        fields = [f.strip() for f in (one("fields", "") or "").split(",")
                  if f.strip()]
        cap, error = self._lab_int(one("limit"), "limit",
                                   number_scale.MAX_FIELDS, 1,
                                   number_scale.MAX_FIELDS)
        if error:
            return self._bad(error)
        started = time.perf_counter()
        got = number_scale.scan(self._lab_table_db(table), table,
                                fields or None, max_fields=cap)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        got["db"] = self._lab_db_id(table)
        return self._send(got) or True

    def _text_hygiene(self, one) -> bool:
        """Гигиена текста: мусор вокруг букв в текстовых полях таблицы.

        Экран отвечает на вопрос, который не задают ни провалы, ни формы: чем
        испорчено написание, если значение на вид приличное. Поля можно не
        перечислять — тогда переписываются все текстовые колонки таблицы до
        предела `MAX_FIELDS`.
        """
        table = (one("table", "") or "").strip()
        if not table:
            return self._bad("Нужно выбрать таблицу: мусор в написании"
                             " ищется в полях конкретной таблицы")
        fields = [f.strip() for f in (one("fields", "") or "").split(",")
                  if f.strip()]
        cap, error = self._lab_int(one("limit"), "limit",
                                   text_hygiene.MAX_FIELDS, 1,
                                   text_hygiene.MAX_FIELDS)
        if error:
            return self._bad(error)
        started = time.perf_counter()
        got = text_hygiene.scan(self._lab_table_db(table), table,
                                fields or None, max_fields=cap)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        got["db"] = self._lab_db_id(table)
        return self._send(got) or True

    def _field_deps(self, one) -> bool:
        """Что достаётся по выбранному полю: однозначность или противоречие.

        Поле обязательно: «зависимость таблицы» без ключа — не вопрос, а шум.
        Список полей сужает перебор, если человека интересует одна пара.
        """
        table = (one("table", "") or "").strip()
        if not table:
            return self._bad("Нужно выбрать таблицу: зависимость считается"
                             " внутри одной таблицы")
        field = (one("field", "") or "").strip()
        if not field:
            return self._bad("Нужно назвать поле: блок отвечает, что достаётся"
                             " по выбранному полю, а не по таблице вообще")
        targets = [t.strip() for t in (one("targets", "") or "").split(",")
                   if t.strip()]
        cap, error = self._lab_int(one("limit"), "limit",
                                   field_deps.MAX_TARGETS, 1,
                                   field_deps.MAX_TARGETS)
        if error:
            return self._bad(error)
        started = time.perf_counter()
        got = field_deps.scan(self._lab_table_db(table), table, field,
                              targets or None, max_targets=cap)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        got["db"] = self._lab_db_id(table)
        return self._send(got) or True

    def _segment_path(self, db_name):
        """Имя базы → путь. Пути берутся из тех же имён, что видит экран.

        Файла может ещё не быть — это ответ движка (`empty`), а не ошибка
        маршрута: человек должен увидеть «базы нет», а не «400».
        """
        from redcat.web import web_data
        mapping = {"redcat": web_data.DATA_DB, "external": web_data.EXTERNAL_DB,
                   "studio": web_data.STUDIO_DB, "stats": web_data.STATS_DB}
        if db_name not in mapping:
            return None, f"неизвестная база «{db_name}»: доступны " \
                f"{', '.join(sorted(mapping))}"
        return str(mapping[db_name]), None

    def _segment_measure(self, one) -> bool:
        sid, error = self._lab_int(one("id"), "id", 0, 0, 10 ** 9)
        if error:
            return self._bad(error)
        sample, error = self._lab_int(one("sample"), "sample",
                                      segments.SAMPLE_DEFAULT, 1,
                                      segments.SAMPLE_MAX)
        if error:
            return self._bad(error)
        seg = segments.get(STUDIO_DB, sid)
        path = None
        if seg is not None:
            path, error = self._segment_path(seg["db"])
            if error:
                return self._bad(error)
        started = time.perf_counter()
        got = segments.measure(STUDIO_DB, sid, path, sample=sample)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        return self._send(got) or True

    def _segment_overlap(self, one) -> bool:
        a, error = self._lab_int(one("a"), "a", 0, 0, 10 ** 9)
        if error:
            return self._bad(error)
        b, error = self._lab_int(one("b"), "b", 0, 0, 10 ** 9)
        if error:
            return self._bad(error)
        sample, error = self._lab_int(one("sample"), "sample",
                                      segments.SAMPLE_DEFAULT, 1,
                                      segments.SAMPLE_MAX)
        if error:
            return self._bad(error)
        if not a or not b:
            return self._bad("Нужно выбрать оба сегмента: пересекаются два"
                             " набора условий, а не один")
        path, error = self._segment_path(
            (segments.get(STUDIO_DB, a) or {}).get("db") or "redcat")
        if error:
            return self._bad(error)
        started = time.perf_counter()
        got = segments.overlap(STUDIO_DB, a, b, path, sample=sample)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        return self._send(got) or True

    def _snapshot_pair(self, one) -> bool:
        """Два заморозка одной таблицы: что сдвинулось между ними по полям.

        Нужны именно два снимка: «изменение за неделю» нельзя вывести из одного,
        а живой срез к этому времени уже пересобран.
        """
        a, error = self._lab_int(one("a"), "a", 0, 0, 10 ** 9)
        if error:
            return self._bad(error)
        b, error = self._lab_int(one("b"), "b", 0, 0, 10 ** 9)
        if error:
            return self._bad(error)
        if not a or not b:
            return self._bad("Нужно выбрать оба снимка: сравниваются два"
                             " заморозка, а не один")
        sample, error = self._lab_int(one("sample"), "sample",
                                      snapshot_pair.KEY_SAMPLE, 1, 500)
        if error:
            return self._bad(error)
        fields = [f.strip() for f in (one("fields", "") or "").split(",")
                  if f.strip()]
        started = time.perf_counter()
        got = snapshot_pair.compare(STUDIO_DB, a, b, fields or None,
                                    key_sample=sample)
        got["took_ms"] = int((time.perf_counter() - started) * 1000)
        return self._send(got) or True

    # ── «где это?»: поиск значения по всем таблицам ─────────────────────────
    def _find(self, one) -> bool:
        """Перебор таблиц делает программа, а не человек по памяти о схеме.

        Таблица сужает перебор, и если её передали без базы, база берётся там,
        где таблица лежит на самом деле: иначе поиск по внешней таблице всегда
        давал бы пустой ответ в собранной базе.
        """
        from redcat.web.web_data import resolve_sql_db

        table = (one("table", "") or "").strip()
        db_id = (one("db", "") or "").strip()
        if db_id:
            try:
                db = resolve_sql_db(db_id)
            except (do_core.DataError, ValueError) as e:
                return self._bad(str(e))
        elif table:
            db = self._lab_table_db(table)
            db_id = self._lab_db_id(table)
        else:
            db, db_id = DATA_DB, "redcat"

        limit, error = self._lab_int(one("limit"), "limit",
                                     find_everywhere.DEFAULT_LIMIT,
                                     1, 200)
        if error:
            return self._bad(error)
        try:
            got = find_everywhere.search(
                db, one("q", "") or "",
                mode=(one("mode", "") or "contains").strip(),
                tables=[table] if table else None, limit=limit)
        except (ValueError, do_core.DataError) as e:
            return self._bad(analytics_kit.human_reason(
                getattr(e, "message", None) or str(e)))
        got["db"] = db_id
        got["modes"] = find_everywhere.MODE_OPTIONS
        return self._send(got) or True

    def _alert_plan(self, one) -> bool:
        """Порог правила считается по данным, а не пишется с потолка.

        Таблица обязательна: без неё «сколько строк должно быть» превратилось
        бы в перебор всех баз сразу, а это уже не ответ, а гадание. `%` здесь
        дробный, поэтому не `_lab_int`, а обычный float с проверкой движком.
        """
        table = (one("table", "") or "").strip()
        if not table:
            return self._bad("Укажите таблицу: порог считается по её данным, "
                             "а не по всем базам сразу.")
        text = (one("pct", "") or "").strip()
        try:
            pct = float(text) if text else 10
        except ValueError:
            return self._bad(f"«{one('pct', '')}» — чувствительность должна "
                             "быть числом, например 10")
        try:
            got = alert_plan.plan(
                self._lab_table_db(table), table,
                kind=(one("kind", "") or "rows").strip(),
                field=(one("field", "") or "").strip() or None,
                agg=(one("agg", "") or "avg").strip(),
                pct=pct)
        except (ValueError, do_core.DataError) as e:
            return self._bad(analytics_kit.human_reason(
                getattr(e, "message", None) or str(e)))
        got["db"] = self._lab_db_id(table)
        got["kinds"] = alert_plan.KIND_OPTIONS
        return self._send(got) or True

    # ── печатный отчёт ──────────────────────────────────────────────────────
    def _report_page(self, one) -> bool:
        """Страница А4 как ответ: её можно сохранить, распечатать, прислать
        ссылкой — поэтому content-type здесь html, а не json."""
        from redcat.web.web_data import resolve_sql_db
        limit, error = self._lab_int(one("limit"), "limit",
                                     printable.DEFAULT_LIMIT,
                                     printable.LIMIT_MIN, printable.LIMIT_MAX)
        if error:
            return self._bad(error)
        title = (one("title", "") or "").strip()
        note = (one("note", "") or "").strip()
        rid = (one("report_id", "") or "").strip()
        qid = (one("query_id", "") or "").strip()
        try:
            if rid:
                report = printable.get_report(STUDIO_DB, int(rid))
                if report is None:
                    return self._bad("Отчёт не найден — его удалили?", 404)
                blocks = report["blocks"]
                title = title or report["title"] or report["name"]
                note = note or (report["note"] or "")
            elif qid:
                query = saved_queries.get(STUDIO_DB, int(qid))
                if query is None:
                    return self._bad("Сохранённый запрос не найден", 404)
                blocks = [{"query_id": query["id"]}]
                title = title or query["name"]
            else:
                sql = (one("sql", "") or "").strip()
                if not sql:
                    return self._bad("Нужен отчёт (report_id), сохранённый "
                                     "запрос (query_id) или текст sql")
                # guard срабатывает здесь же, где и в консоли: ссылкой на
                # «отчёт» не должно получаться выполнить UPDATE
                blocks = printable.clean_blocks(
                    [{"db": one("db", "redcat"), "sql": sql, "title": title}])
                title = title or "Отчёт RedCat"
        except ValueError as e:
            return self._bad(str(e))
        payload = printable.build(STUDIO_DB, blocks, resolve_sql_db,
                                  title=title, note=note, limit=limit)
        return self._send(printable.to_html(payload), 200,
                          "text/html; charset=utf-8") or True

    # ── словарь полей ───────────────────────────────────────────────────────
    def _dictionary_view(self, one) -> bool:
        table = one("table", "")
        if not table:
            return self._bad("Не указана таблица")
        limit, error = self._lab_int(one("sample"), "sample", 400, 10, 5000)
        if error:
            return self._bad(error)
        db = self._lab_table_db(table)
        conn = snapshots.open_data_ro(db)
        if conn is None:
            return self._send({
                "table": table, "columns": [],
                "reason": f"базы «{db.name}» ещё нет — сбор не запускался",
                "reason_kind": "empty"}) or True
        try:
            columns = snapshots.table_columns(conn, table)
            if not columns:
                return self._send({
                    "table": table, "columns": [],
                    "reason": f"таблицы «{table}» в базе нет",
                    "reason_kind": "empty"}) or True
            rows, capped = snapshots._read_rows(conn, table, columns, limit)
        finally:
            conn.close()
        from redcat.data import field_labels
        profile = dictionary.merge(
            dictionary.profile_columns(rows, columns, rows_total=None),
            dictionary.notes(STUDIO_DB, table))
        for item in profile:
            item["label"] = field_labels.label_for(item["field"])
        return self._send({
            "table": table, "db": str(db), "columns": profile,
            "coverage": dictionary.coverage(profile),
            "sampled": len(rows), "capped": bool(capped),
            "note": ("профиль посчитан по выборке"
                     f" {len(rows)} строк, не по всей таблице"
                     if capped else None),
        }) or True

    def _lab_summary(self) -> bool:
        """Одна плашка для Обзора: сколько накоплено в каждом блоке."""
        out = {}
        for key, func in (
                ("saved_queries", lambda: saved_queries.counts(STUDIO_DB)),
                ("alerts", lambda: alerts.counts(STUDIO_DB)),
                ("dictionary", lambda: dictionary.counts(STUDIO_DB)),
                ("snapshots", lambda: snapshots.stats(STUDIO_DB)),
                ("links", lambda: {"links": len(links.list_links(STUDIO_DB))}),
                ("workflow", lambda: {"states": _count(
                    "SELECT COUNT(*) FROM record_workflow")}),
                ("reports", lambda: printable.counts(STUDIO_DB)),
                ("analytics", self._analytics_inventory),
        ):
            try:
                out[key] = func()
            except sqlite3.Error as e:
                out[key] = {"error": str(e),
                            "reason_kind": "broken"}
        try:
            b = backups.list_backups(BACKUP_DIR)
            out["backups"] = {"sets": len(b.get("sets") or []),
                              "reason": b.get("reason")}
        except Exception as e:                              # noqa: BLE001
            out["backups"] = {"error": str(e), "reason_kind": "broken"}
        return self._send(out) or True

    # ── POST ────────────────────────────────────────────────────────────────
    def _api_lab_post(self, route, b) -> bool:
        if route == "saved_query_save":
            try:
                res = saved_queries.save(
                    STUDIO_DB, b.get("name"), b.get("db") or "redcat",
                    b.get("sql"), b.get("note") or "")
            except ValueError as e:
                return self._bad(str(e))
            return self._send({"saved": res,
                               "items": saved_queries.list_queries(STUDIO_DB)}) or True

        if route == "saved_query_rename":
            try:
                return self._send(saved_queries.rename(
                    STUDIO_DB, b.get("id"), b.get("name"))) or True
            except ValueError as e:
                return self._bad(str(e))

        if route == "saved_query_delete":
            if not b.get("id"):
                return self._bad("Нет id")
            return self._send({"deleted": saved_queries.delete(
                STUDIO_DB, b["id"])}) or True

        if route == "saved_query_run":
            return self._run_saved_query(b)

        if route == "segment_save":
            table = str(b.get("table") or "").strip()
            try:
                res = segments.add(
                    STUDIO_DB, b.get("name"),
                    b.get("db") or self._lab_db_id(table), table,
                    b.get("line") or b.get("filters") or "",
                    match=b.get("match") or "AND", note=b.get("note") or "")
            except ValueError as e:
                return self._bad(str(e))
            return self._send({"saved": res,
                               "items": segments.list_segments(STUDIO_DB)}) or True

        if route == "segment_delete":
            if not b.get("id"):
                return self._bad("Нет id")
            return self._send({"deleted": segments.delete(STUDIO_DB, b["id"]),
                               "items": segments.list_segments(STUDIO_DB)}) or True

        if route == "snapshot_capture":
            return self._capture_snapshot(b)

        if route == "snapshot_delete":
            if not b.get("id"):
                return self._bad("Нет id")
            return self._send(snapshots.delete(STUDIO_DB, b["id"])) or True

        if route == "link_save":
            try:
                res = links.save(
                    STUDIO_DB, b.get("name"), b.get("left_source"),
                    b.get("left_field"), b.get("right_source"),
                    b.get("right_field"), b.get("note") or "")
            except ValueError as e:
                return self._bad(str(e))
            return self._send({"saved": res,
                               "items": links.list_links(STUDIO_DB)}) or True

        if route == "link_delete":
            if not b.get("id"):
                return self._bad("Нет id")
            return self._send({"deleted": links.delete(STUDIO_DB, b["id"])}) or True

        if route == "workflow_set":
            table = (b.get("table") or "").strip()
            rid = b.get("id")
            if not table or rid in (None, ""):
                return self._bad("Нужны таблица и id записи")
            state = workflow.set_state(
                STUDIO_DB, table, str(rid), status=b.get("status"),
                assignee=b.get("assignee"), due=b.get("due"),
                note=b.get("note"))
            from redcat.web.web_stream import publish
            publish("workflow:changed", {"source": table, "id": str(rid),
                                         "status": state.get("status")})
            return self._send({"state": state}) or True

        if route == "workflow_forget":
            table = (b.get("table") or "").strip()
            rid = b.get("id")
            if not table or rid in (None, ""):
                return self._bad("Нужны таблица и id записи")
            return self._send({"removed": workflow.forget(
                STUDIO_DB, table, str(rid))}) or True

        if route == "backup_create":
            return self._send(_create_backup(b.get("label") or "")) or True

        if route == "backup_restore":
            return self._restore_backup(b)

        if route == "backup_prune":
            keep, error = self._lab_int(b.get("keep"), "keep", 5, 1, 200)
            if error:
                return self._bad(error)
            return self._send(backups.prune(
                BACKUP_DIR, keep=keep, confirm=bool(b.get("confirm")))) or True

        if route == "alert_save":
            try:
                res = alerts.save_rule(STUDIO_DB, b)
            except ValueError as e:
                return self._bad(str(e))
            return self._send({"saved": res,
                               "status": web_alerts.status(STUDIO_DB)}) or True

        if route == "alert_delete":
            if not b.get("id"):
                return self._bad("Нет id")
            removed = alerts.delete_rule(STUDIO_DB, b["id"])
            return self._send({"deleted": removed,
                               "status": web_alerts.status(STUDIO_DB)}) or True

        if route == "alert_run":
            rid = b.get("id")
            if rid:
                rule = alerts.get_rule(STUDIO_DB, rid)
                if rule is None:
                    return self._bad("Правило не найдено", 404)
                res = web_alerts.run_rule(STUDIO_DB, rule,
                                          notify=bool(b.get("notify", True)))
                return self._send({"result": res,
                                   "status": web_alerts.status(STUDIO_DB)}) or True
            res = web_alerts.run_all(STUDIO_DB, only_due=False,
                                     notify=bool(b.get("notify", True)))
            return self._send({"run": res,
                               "status": web_alerts.status(STUDIO_DB)}) or True

        if route == "alert_test":
            return self._send(web_alerts.test_delivery()) or True

        if route == "report_save":
            try:
                res = printable.save_report(STUDIO_DB, b)
            except ValueError as e:
                return self._bad(str(e))
            return self._send({"saved": res,
                               "items": printable.list_reports(STUDIO_DB)}) or True

        if route == "report_delete":
            if not b.get("id"):
                return self._bad("Нет id")
            return self._send({"deleted": printable.delete_report(
                STUDIO_DB, b["id"]),
                "items": printable.list_reports(STUDIO_DB)}) or True

        if route == "dict_note":
            table = (b.get("table") or "").strip()
            field = (b.get("field") or "").strip()
            if not table or not field:
                return self._bad("Нужны таблица и поле")
            res = dictionary.set_note(
                STUDIO_DB, table, field, title=b.get("title"),
                description=b.get("description"), owner=b.get("owner"))
            return self._send(res) or True

        if route == "cron_check":
            spec = " ".join(str(b.get("spec") or "").split())
            reason = cron_spec.validate(spec)
            return self._send({"ok": not reason, "reason": reason,
                               "describe": (cron_spec.describe(spec)
                                            if not reason else None),
                               "spec": spec}) or True

        return False

    # ── сложные POST-ветки ──────────────────────────────────────────────────
    def _run_saved_query(self, b) -> bool:
        qid = b.get("id")
        query = (saved_queries.get(STUDIO_DB, qid) if qid
                 else _by_name(saved_queries.list_queries(STUDIO_DB),
                               b.get("name")))
        if query is None:
            return self._bad("Запрос не найден", 404)
        from redcat.web.web_data import resolve_sql_db
        limit, error = self._lab_int(b.get("limit"), "limit", 500, 1, 5000)
        if error:
            return self._bad(error)
        try:
            path = resolve_sql_db(query["db"])
            result = do_sql.run_sql(path, query["sql"], limit=limit)
        except (dataops.DataError, ValueError) as e:
            return self._bad(str(e))
        saved_queries.mark_run(STUDIO_DB, query["id"])
        result["query"] = {"id": query["id"], "name": query["name"],
                           "db": query["db"]}
        return self._send(result) or True

    def _capture_snapshot(self, b) -> bool:
        name = (b.get("name") or "").strip()
        sql = (b.get("sql") or "").strip()
        table = (b.get("table") or "").strip()
        key_field = (b.get("key_field") or "").strip() or None
        note = b.get("note") or ""
        try:
            if sql:
                from redcat.web.web_data import resolve_sql_db
                res = snapshots.capture_query(
                    STUDIO_DB, name, resolve_sql_db(b.get("db") or "redcat"),
                    sql, key_field, note)
            elif table:
                res = snapshots.capture(
                    STUDIO_DB, name, self._lab_table_db(table), table,
                    key_field, note)
            else:
                return self._bad("Нужна таблица или SQL-запрос")
        except ValueError as e:
            return self._bad(str(e))
        return self._send({"saved": res,
                           "items": snapshots.list_snapshots(STUDIO_DB)}) or True

    def _restore_backup(self, b) -> bool:
        stamp = str(b.get("stamp") or "").strip()
        target = str(b.get("target") or "").strip()
        if not stamp:
            return self._bad("Не указана копия (stamp)")
        if target not in BACKUP_TARGETS:
            return self._bad(
                "Неизвестная база для восстановления. Можно вернуть: "
                + ", ".join(sorted(BACKUP_TARGETS)))
        name = str(b.get("name") or "").strip()
        try:
            res = _restore_from_backup(BACKUP_DIR, stamp, name,
                                       BACKUP_TARGETS[target],
                                       confirm=bool(b.get("confirm")))
        except ValueError as e:
            return self._bad(str(e))
        return self._send(res) or True


# ─────────────────────────────────────────────────────────────────────────────
#  Обёртки над backups: они знают список разрешённых баз (BACKUP_TARGETS)
#  и умеют подставлять имя копии, которое пользователь помнить не должен.
# ─────────────────────────────────────────────────────────────────────────────
def _create_backup(label) -> dict:
    return backups.create(BACKUP_DIR,
                          [(name, path) for name, path in BACKUP_TARGETS.items()],
                          label=label)


def _restore_from_backup(folder, stamp, name, target, confirm) -> dict:
    if not name:
        name = _default_backup_name(folder, stamp, target)
    return backups.restore(folder, stamp, name, target, confirm=confirm)


def _default_backup_name(folder, stamp, target) -> str:
    """Имя копии, соответствующее восстанавливаемой базе, — чтобы не надо
    было помнить, как файл назывался внутри."""
    info = backups.list_backups(folder)
    wanted = Path(str(target)).name
    for item in info.get("sets") or []:
        if item.get("stamp") != stamp:
            continue
        for entry in item.get("items") or []:
            if Path(str(entry.get("source") or "")).name == wanted:
                return entry.get("name") or ""
    return ""


def _databases() -> list:
    from redcat.web.web_data import sql_databases
    try:
        return sql_databases()
    except Exception:                                       # noqa: BLE001
        return [{"id": "redcat", "title": "Данные RedCat"}]


def _count(sql) -> int:
    with store.connect(STUDIO_DB) as conn:
        row = conn.execute(sql).fetchone()
        return int(row[0] or 0)


def _by_name(items, name):
    clean = str(name or "").strip()
    return next((i for i in items if i.get("name") == clean), None)


def _now_or_none(text):
    from datetime import datetime
    if not text:
        return datetime.now()
    try:
        return datetime.fromisoformat(str(text))
    except ValueError:
        return datetime.now()


def dictionary_index() -> dict:
    """Сводка по словарю: какие таблицы и сколько в них колонок описано."""
    from redcat.web.web_data import load_specs
    rows = []
    described = dictionary.counts(STUDIO_DB)
    try:
        specs = load_specs()
    except Exception:                                       # noqa: BLE001
        specs = {}
    notes_per_source: dict = {}
    try:
        with store.connect(STUDIO_DB) as conn:
            for r in conn.execute("SELECT source, field FROM field_dictionary"):
                notes_per_source.setdefault(r["source"], set()).add(r["field"])
    except Exception:                                       # noqa: BLE001
        pass
    for key in sorted(specs):
        got = notes_per_source.get(key) or set()
        rows.append({"source": key, "title": getattr(specs[key], "title", key),
                     "described": len(got)})
    return {"sources": rows, "counts": described,
            "hint": ("число колонок видно на экране словаря — здесь только "
                     "сколько полей уже описано")}
