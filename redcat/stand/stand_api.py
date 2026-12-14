"""stand_api — маршруты стенда без привязки к конкретному HTTP-серверу.

Зачем отдельный модуль
---------------------
Стенд живёт в двух местах одновременно: отдельный локальный сервер
(`stand_server`, порт 8899, запускается `content_stand.bat`) и экран внутри
основного продукта — студии (`redcat/web/web_routes_stand.py`, маршруты
`/api/stand/*`). Данные, правки и фильтры при этом одни и те же: `stand.db`
в корне, собранные базы только на чтение. Если бы логика маршрутов осталась
внутри `Handler`'а стенда, второму серверу пришлось бы её дублировать —
а дублирование в месте, где считается «нет цен» и налагаются слои правок,
это гарантированное расхождение: одна из двух копий обязательно уедет вперёд.

Поэтому здесь — чистые функции: на входе путь и параметры, на выходе
`Response`. Ни `self`, ни сокета, ни заголовков. Транспорт выбирает вызывающий:
стендовый сервер рисует ответы сам, студия — через свои `_send`/`_error`.

Что здесь важно
---------------
1. **Только локальная запись.** Модуль не ходит в сеть вообще: читает собранные
   базы через `stand_data` (`mode=ro`), пишет правки и импорт в `stand.db`.
   Перенос в студию (`/api/push`) — по явному `confirm`, как и раньше.
2. **Имена таблиц и колонок не берутся из запроса как есть.** Сначала проверка
   по схеме, затем экранирование; значения фильтров уходят только параметрами.
3. **Ошибки превращаются в код здесь**, а не в двух серверах: 400 для
   понятного отказа (неизвестная таблица, кривой JSON в `filters`, чужой id),
   404 для несуществующего адреса или пакета, 500 — с трейсбеком в лог.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from redcat.core import paths
from redcat.stand import (stand_catalog, stand_data, stand_import, stand_overlay,
                          stand_sources)

VERSION = "1.0"


@dataclass(frozen=True)
class Response:
    """Что отдать клиенту: json, файл CSV или ошибку с кодом.

    `kind` — "json" | "csv" | "error". Для "csv" в `payload` лежит текст, в
    `filename` — имя для `Content-Disposition`; для "error" в `payload` —
    человекочитаемая строка.
    """
    kind: str
    payload: object = None
    code: int = 200
    filename: str = ""


def as_json(payload, code: int = 200) -> Response:
    return Response("json", payload, code)


def as_error(code: int, message: str) -> Response:
    return Response("error", str(message), code)


def as_csv(filename: str, text: str) -> Response:
    return Response("csv", text, 200, filename)


# ──────────────────────────────────────────────────────────────
#  ТОЧКИ ВХОДА
# ──────────────────────────────────────────────────────────────
def get(path: str, q: dict) -> Response:
    """GET `/api/…`. `q` — плоский словарь: ключ → последнее значение."""
    try:
        return _get(path, q or {})
    except (stand_data.UnknownTable, ValueError, FileNotFoundError) as e:
        return as_error(400, str(e))
    except Exception as e:                                      # noqa: BLE001
        logging.exception("stand: GET %s", path)
        return as_error(500, f"{type(e).__name__}: {e}")


def post(path: str, body: dict) -> Response:
    """POST `/api/…`. Тело читает вызывающий: лимиты на размер — его, не наши."""
    try:
        return _post(path, body or {})
    except (stand_data.UnknownTable, ValueError, FileNotFoundError) as e:
        return as_error(400, str(e))
    except Exception as e:                                      # noqa: BLE001
        logging.exception("stand: POST %s", path)
        return as_error(500, f"{type(e).__name__}: {e}")


def _get(path: str, q: dict) -> Response:
    if path == "/api/health":
        return as_json({"ok": True, "version": VERSION,
                        "databases": {db: str(p) for db, (p, _) in
                                      stand_data.DATABASES.items()},
                        "stand_db": str(paths.STAND_DB)})
    if path == "/api/rules":
        return as_json({"rules": [dict(v, key=k) for k, v in
                                  stand_overlay.RULES.items()],
                        "max_batch": stand_overlay.MAX_BATCH})
    if path == "/api/overview":
        return as_json({"databases": [
            {"db": db, "title": title, "exists": stand_data.db_path(db).exists()}
            for db, (_, title) in stand_data.DATABASES.items()],
            "tables": stand_data.overview(),
            "stand": stand_overlay.stats(),
            "studio_layer": stand_overlay.studio_probe()})
    if path == "/api/rows":
        return as_json(rows(q))
    if path == "/api/record":
        return as_json(record(q))
    if path == "/api/catalog":
        return as_json(stand_catalog.catalog(
            db=q.get("db") or "redcat", q=q.get("q") or None,
            filters=query_filters(q), sort=q.get("sort"),
            order=q.get("order") or "asc",
            offset=int(q.get("offset") or 0),
            limit=int(q.get("limit") or stand_catalog.CARD_PAGE),
            ids=as_ids(q.get("ids")), lack=q.get("lack"), low=q.get("low"),
            # Регион — id или название из справочника собранной базы; список со
            # счётчиками приходит в этом же ответе (`regions`), отдельного
            # адреса под него нет.
            region=q.get("region")))
    if path == "/api/entrances":
        return as_json(stand_catalog.entrances(
            db=q.get("db") or "redcat", record_id=q.get("id"),
            per_entrance=int(q.get("per_entrance") or
                             stand_catalog.APARTMENTS_PER_ENTRANCE)))
    if path == "/api/batches":
        with stand_overlay.connect() as c:
            return as_json({"batches": stand_overlay.batches(
                c, db=q.get("db"), table=q.get("table"),
                limit=int(q.get("limit") or 50)),
                # счётчик в шапке должен означать одно и то же и после
                # перезагрузки страницы, и после каждой правки.
                "stand": stand_overlay.stats(c)})
    if path == "/api/batch":
        with stand_overlay.connect() as c:
            head = c.execute("SELECT * FROM batches WHERE id=?",
                             (int(q.get("id") or 0),)).fetchone()
            if head is None:
                return as_error(404, "пакета нет")
            return as_json({"batch": dict(head),
                            "changes": stand_overlay.batch_changes(
                                c, int(head["id"]),
                                limit=int(q.get("limit") or 200))})
    if path == "/api/imports":
        with stand_overlay.connect() as c:
            return as_json({"imports": stand_import.listing(c)})
    if path == "/api/import":
        with stand_overlay.connect() as c:
            return as_json(stand_import.rows_of(
                c, int(q.get("id") or 0), offset=int(q.get("offset") or 0),
                limit=int(q.get("limit") or 100)))
    if path == "/api/export.csv":
        # `fields` — выбранные колонки. Состав строк считаем по фильтрам, состав
        # колонок — по запросу: неизвестное имя колонки отвечает 400, а не
        # «молча выгрузили все 62» (см. `stand_import.pick_fields`).
        fl = [f.strip() for f in (q.get("fields") or "").split(",") if f.strip()]
        db = q.get("db") or "redcat"
        table = q.get("table") or ""
        ids = as_ids(q.get("ids"))
        lack, low, region = q.get("lack"), q.get("low"), q.get("region")
        scope = None
        if lack or low or region:
            # Фильтры витрины описывают только жилые комплексы: навесить их на
            # `apartments` нечем, и выгружать «всё, потому что фильтр не понял»
            # — значит выдать человеку не то, что он выбрал.
            if table != "housing_complexes":
                raise ValueError(
                    "фильтры «чего нет», «мало данных» и регион считаются по ЖК, "
                    f"а выгружается таблица «{table}» — снимите их или выгружайте "
                    "housing_complexes")
            scope = stand_catalog.showcase_scope(db, lack=lack, low=low,
                                                 region=region, ids=ids)
            ids = scope["ids"]
        filters = query_filters(q)
        if q.get("scope") == "catalog":
            # Выгрузка из витрины повторяет её правила до конца: сортировка
            # «Дешевле» прячет комплексы без цены и на экране, и в файле.
            filters, _ = stand_catalog.sort_filters(q.get("sort"), filters)
        name, text = stand_import.export_csv(
            db, table, fields=fl, ids=ids, q=q.get("q") or None,
            filters=filters, sort=q.get("sort") or None,
            order=q.get("order") or "asc",
            limit=int(q.get("limit") or stand_import.EXPORT_LIMIT),
            tag=export_tag(scope))
        return as_csv(name, text)
    return as_error(404, f"нет такого адреса: {path}")


def export_tag(scope) -> str:
    """Метка выбранных фильтров для имени файла: id региона + ключи флагов.

    Только ASCII: имя уходит в `Content-Disposition`, а заголовки — latin-1.
    Подпись региона («Крым») здесь не помещается, но id региона человек видит
    рядом с названием на экране, а ключи флагов — в подсказках чипов.
    """
    if not scope:
        return ""
    parts = []
    if scope.get("region"):
        parts.append("r" + str(scope["region"]))
    if scope.get("lack"):
        parts.append("+".join(scope["lack"]))
    if scope.get("low"):
        parts.append("low_" + "+".join(scope["low"]))
    return "_".join(parts)


def _post(path: str, body: dict) -> Response:
    db = body.get("db") or "redcat"
    table = body.get("table") or ""
    if path == "/api/preview":
        return as_json(stand_overlay.preview(
            db, table, body.get("field") or "", body.get("rule") or "",
            params=body.get("params"), ids=body.get("ids"),
            q=body.get("q") or None, filters=as_filters(body.get("filters")),
            sort=body.get("sort"), order=body.get("order")))
    if path == "/api/apply":
        return as_json(stand_overlay.apply(
            db, table, body.get("field") or "", body.get("rule") or "",
            params=body.get("params"), ids=body.get("ids"),
            q=body.get("q") or None, filters=as_filters(body.get("filters")),
            sort=body.get("sort"), order=body.get("order"),
            author=body.get("author") or "stand", note=body.get("note") or ""))
    if path == "/api/edit_cell":
        return as_json(edit_cell(body))
    if path == "/api/revert":
        return as_json(stand_overlay.revert(int(body.get("batch") or 0)))
    if path == "/api/push":
        if not body.get("confirm"):
            return as_error(400, "нужно подтверждение: правки уедут в студию")
        return as_json(stand_overlay.push(int(body.get("batch") or 0),
                                          author=body.get("author") or "stand"))
    if path == "/api/import":
        return as_json(import_file(body))
    if path == "/api/import/delete":
        with stand_overlay.connect() as c:
            return as_json(stand_import.drop(c, int(body.get("id") or 0)))
    if path == "/api/map":
        mapping, skipped = stand_import.mapping_from_text(body.get("text") or "")
        return as_json({"mapping": mapping, "pairs": len(mapping),
                        "skipped": skipped})
    return as_error(404, f"нет такого адреса: {path}")


# ──────────────────────────────────────────────────────────────
#  ОБРАБОТЧИКИ, КОТОРЫЕ УДОБНО ПРОВЕРЯТЬ ОТДЕЛЬНО
# ──────────────────────────────────────────────────────────────
def query_filters(q: dict) -> list:
    return as_filters(json.loads(q["filters"]) if q.get("filters") else None)


def as_filters(raw) -> list:
    if not raw:
        return []
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, list):
        raise ValueError("фильтры — список объектов")
    return raw


def as_ids(raw) -> list | None:
    """`ids` для витрины: JSON-список или перечисление через запятую.

    Нужен для режима «показать выбранные ЖК» — те же идентификаторы, что
    используются для массовых правок по выделению.
    """
    if raw in (None, ""):
        return None
    if isinstance(raw, (list, tuple)):
        return [str(i) for i in raw] or None
    try:
        parsed = json.loads(raw)
    except ValueError:
        parts = [s.strip() for s in str(raw).split(",") if s.strip()]
        return parts or None
    if isinstance(parsed, (list, tuple)):
        return [str(i) for i in parsed] or None
    raise ValueError("ids — список идентификаторов")


def rows(q: dict) -> dict:
    db = q.get("db") or "redcat"
    table = q.get("table") or ""
    page = stand_data.fetch(db, table, q=q.get("q") or None,
                            filters=query_filters(q), sort=q.get("sort"),
                            order=q.get("order") or "asc",
                            offset=int(q.get("offset") or 0),
                            limit=int(q.get("limit") or stand_data.DEFAULT_PAGE))
    # Источник — факт отчёта парсинга, а не колонка сборки. Приклеиваем его к
    # строкам до слоя правок: правка `id` не должна менять связь с отчётом.
    source_cols = stand_sources.virtual_fields(db, table)
    if source_cols:
        stand_sources.attach(db, table, page["rows"], page["id_field"])
        page["cols"] = page["cols"] + source_cols
    ids = [r.get(page["id_field"]) for r in page["rows"]]
    layers = [("studio", stand_overlay.studio_overlay(table, ids))]
    with stand_overlay.connect() as c:
        layers.append(("stand", stand_overlay.local_overlay(c, table, ids)))
        page["rows"] = stand_overlay.apply_overlay(page["rows"], page["id_field"],
                                                   *layers)
        # Сколько строк на этой странице изменено именно стендом (а не студией) —
        # чтобы в шапке было видно реальный объём работы, а не «что-то подсвечено».
        page["edited_here"] = sum(
            1 for r in page["rows"]
            if "stand" in (r.get("_edit_source") or {}).values())
    return page


def record(q: dict) -> dict:
    db = q.get("db") or "redcat"
    table = q.get("table") or ""
    rid = q.get("id")
    cols = stand_data.columns(db, table)
    id_field = stand_data.id_field(cols)
    row = stand_data.find_one(db, table, rid)
    if row is None:
        raise ValueError(f"записи «{rid}» в таблице «{table}» нет")
    # Источник показываем и в карточке: строкой в колонках и подробным списком
    # ссылок. `source_layer` говорит, есть ли вообще отчёт, — иначе пустой
    # список читался бы как «у этого ЖК источника нет» даже в урезанной базе.
    source_cols = stand_sources.virtual_fields(db, table)
    sources = stand_sources.entries(db, table, rid) if source_cols else []
    if source_cols:
        stand_sources.attach(db, table, [row], id_field)
    kids = stand_data.children(db, table, rid, limit=int(q.get("child_limit") or 50))
    layers = [("studio", stand_overlay.studio_overlay(table, [rid])),
              ("stand", {})]
    with stand_overlay.connect() as c:
        layers[1] = ("stand", stand_overlay.local_overlay(c, table, [rid]))
        for kid in kids:
            kid_ids = [r.get(kid["id_field"]) for r in kid["rows"]]
            kid_layers = [("studio", stand_overlay.studio_overlay(kid["table"], kid_ids)),
                          ("stand", stand_overlay.local_overlay(c, kid["table"], kid_ids))]
            stand_overlay.apply_overlay(kid["rows"], kid["id_field"], *kid_layers)
        stand_overlay.apply_overlay([row], id_field, *layers)
    return {"table": table, "db": db, "id_field": id_field, "row": row,
            "children": kids, "parent": stand_data.parent(db, table, row),
            "cols": cols + source_cols, "sources": sources,
            "source_layer": bool(source_cols)}


def edit_cell(body: dict) -> dict:
    """Одиночная правка ячейки — тот же пакетный механизм, одна строка."""
    db = body.get("db") or "redcat"
    table = body.get("table") or ""
    rid = body.get("record_id")
    fld = body.get("field") or ""
    if rid in (None, ""):
        raise ValueError("нужен record_id")
    cols = stand_data.columns(db, table)
    if fld not in {c["name"] for c in cols}:
        raise stand_data.UnknownTable(f"поля «{fld}» нет в «{table}»")
    return stand_overlay.apply(db, table, fld, "set",
                               params={"value": body.get("value", "")},
                               ids=[str(rid)],
                               author=body.get("author") or "stand",
                               note=body.get("note") or "одиночная правка")


def import_file(body: dict) -> dict:
    name = body.get("name") or body.get("filename") or "импорт"
    filename = body.get("filename") or ""
    if body.get("text") is not None:
        cols, rws, bad = stand_import.decode_text(body["text"])
    elif body.get("data_base64"):
        cols, rws, bad = stand_import.decode_base64(filename, body["data_base64"])
    else:
        raise ValueError("нужно поле text или data_base64")
    if not rws:
        raise ValueError("в файле нет ни одной строки с данными")
    with stand_overlay.connect() as c:
        stored = stand_import.store(c, name, filename, cols, rws,
                                    note=body.get("note") or "", bad=bad)
    stored["preview"] = rws[:stand_import.PREVIEW_ROWS]
    return stored


def flat_params(parsed_query: dict) -> dict:
    """`parse_qs`-словарь → плоский: ключ → последнее значение.

    Студия разбирает query своим `parse_qs` и получает списки; стенд исторически
    брал последнее значение. Одна функция — чтобы у обоих серверов «повторяющийся
    параметр» значил одно и то же.
    """
    out: dict = {}
    for key, values in (parsed_query or {}).items():
        out[key] = values[-1] if isinstance(values, (list, tuple)) else values
    return out
