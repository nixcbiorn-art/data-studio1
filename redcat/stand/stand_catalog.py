"""stand_catalog — карточки «как в каталоге»: цены по типам лотов и подъезды.

Что здесь считается и откуда
----------------------------
Витрина каталога RedCat показывает ЖК карточкой: обложка, процент сверху
справа, название, застройщик, метро и строчки «ст / 1к / 2к — от N ₽ —
сколько шт». Поля «от N ₽ по типу» в собранной базе нет (`apartment_type_data`
приходит пустым), поэтому строки считаются по таблице `apartments` — ровно как
договорились: только реальные цены реальных лотов, ничего не дорисовываем.

Два правила, которые здесь важны
---------------------------------
1. **Только чтение.** Базы сборки открывает `stand_data` (строка `mode=ro`),
   агрегаты нигде не материализуются — посчитали и отдали.
2. **Правки стенда видны в агрегатах.** Если контент-менеджер поправил цену
   лота — в студии или здесь, в стенде, — карточка каталога обязана показать
   исправленное значение, а не сырьё из сборки. Поэтому перед группировкой к
   лотам применяется тот же слой, что и к таблице: `studio_overlay` +
   `local_overlay`. Нулевая цена — это «по запросу», в «от N ₽» она не идёт.

Метро в сборке не лежит (`hc_metros` — это id без справочника), поэтому в
карточке второй строкой показываем адрес; вранья про метро быть не должно.

Фильтры «чего нет» — вторая половина модуля
--------------------------------------------
Контент-менеджер выбирает не «какой ЖК», а «что в нём доделать»: нет рендеров,
нет описания, нет цен. Секция `LACK_FLAGS` считает такие дыры по всей базе
сразу (открывает ЖК один раз, а не по странице), обязательно поверх слоя
правок — и отдаёт счётчики для чипов. Подробности и честные границы — там же,
в комментарии над списком флагов.

Регионы — третья половина
-------------------------
Работа часто распределяется по субъектам: «сегодня Крым, завтра Свердловская».
Счётчики регионов считаются в том же проходе, что и флаги «чего нет», и тоже
поверх слоёв правок: поправил `region_id` — комплекс переехал в другой регион
и в списке, и в выдаче. Названия берутся из справочника `regions` собранной
базы; если поля или справочника нет — фильтр честно сообщает об этом, а не
показывает пустой список.

Один фильтр на экран и на выгрузку
----------------------------------
`showcase_scope()` — единственное место, где решается, какие комплексы остаются
под выбранными фильтрами. Им пользуются и витрина (`catalog`), и выгрузка CSV
(`/api/export.csv`): если «что я вижу» и «что скачалось» считать разными
строками кода, они неизбежно разойдутся, а человек будет выгружать не то, что
выбрал. Сюда же относится правило сортировок (`sort_filters`).
"""
from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path

from redcat.core import paths
from redcat.stand import stand_data, stand_overlay, stand_sources

# Сколько карточек на страницу и максимум за раз.
CARD_PAGE = 24
MAX_CARDS = 120
# Подъездов и квартир внутри подъезда на карточку ЖК.
MAX_ENTRANCES = 80
APARTMENTS_PER_ENTRANCE = 40

# Порядок групп в карточке: жильё, потом нежилые форматы.
_KIND_RANK = {"": 0, "ап": 1, "м/м": 2, "кладовка": 3, "помещение": 4,
              "таунхаус": 5, "дом": 6}

# Сортировки, в которых пустое значение должно уйти в конец, а не в начало
# (SQLite ставит NULL первым, и «Дешевле» открывалось бы комплексами без цены).
# Пустые значения здесь просто не показываем — это честно сказано в ответе.
NULL_LAST_SORTS = ("min_price_apartments", "deadline", "total_apartments")


def sort_filters(sort, filters=()) -> tuple:
    """Правило «пустое в конец» превращается в фильтр: сортировка «Дешевле»
    не должна показывать комплексы без цены. Возвращает (фильтры, пояснение).

    Одна функция, потому что то же правило обязана применять и выгрузка: иначе
    «что я вижу, отсортировав по цене» и «что скачалось» — разные выборки.
    """
    if sort in NULL_LAST_SORTS:
        return (list(filters or ()) + [{"field": sort, "op": "not_empty"}],
                f"сортировка «{sort}»: комплексы без этого значения скрыты")
    return list(filters or ()), ""


# ──────────────────────────────────────────────────────────────
#  НАЗВАНИЯ ТИПОВ
# ──────────────────────────────────────────────────────────────
def _kind(low: str) -> str:
    """Короткая метка формата лота по строке типа (в нижнем регистре)."""
    if "кладов" in low:
        return "кладовка"
    if "машино-мест" in low or "машиноместо" in low or "паркинг" in low or "машиномест" in low:
        return "м/м"
    if "апартамент" in low:
        return "ап"
    if "таунхаус" in low:
        return "таунхаус"
    if "помещен" in low or "коммерч" in low:
        return "помещение"
    if "квартира" in low or "квартир" in low:
        return ""
    if "дом" in low or "загород" in low or "коттедж" in low:
        return "дом"
    return ""


def short_type(raw_type, object_type=None) -> tuple:
    """(метка, ключ сортировки) для типа лота.

    Метка — как в каталоге: «ст», «1к», «2е», «1к ап», «м/м», «кладовка».
    Неизвестный тип не выкидываем и не переименовываем: отдаём его исходную
    строку, чтобы человек видел, что данные именно такие.
    """
    s = str(raw_type or object_type or "").strip()
    low = s.casefold()
    if not low:
        return "без типа", (9, 99)
    kind = _kind(low)
    rooms = re.match(r"^(\d+)\s*[ке]", low)
    studio = low.startswith("студия") or low == "ст"
    if rooms:
        n = int(rooms.group(1))
        letter = low[rooms.end() - 1]              # «к» или «е» — разный подбор
        label = f"{n}{letter}" + (f" {kind}" if kind else "")
        return label, (_KIND_RANK.get(kind, 8), n)
    if studio:
        return "ст" + (f" {kind}" if kind else ""), (_KIND_RANK.get(kind, 8), 0)
    if kind:
        return kind, (_KIND_RANK.get(kind, 8), 50)
    return s[:18], (9, 50)


def money(value):
    """«5 468 241» из «5468241.00» — или None, если цены реально нет."""
    if value in (None, ""):
        return None
    text = str(value).replace("\u00a0", " ").replace(" ", "").replace(",", ".")
    try:
        num = float(text)
    except ValueError:
        return None
    if num <= 0:
        return None                                # 0 = «по запросу»
    return f"{num:,.0f}".replace(",", " ")


def _price_number(value):
    text = str(value if value is not None else "").replace("\u00a0", " ")
    text = text.replace(" ", "").replace(",", ".")
    try:
        num = float(text)
    except ValueError:
        return None
    return num if num > 0 else None


# ──────────────────────────────────────────────────────────────
#  ЛОТЫ ЖИЛОГО КОМПЛЕКСА (с наложенным слоем правок)
# ──────────────────────────────────────────────────────────────
def lots_by_complex(hc_ids, overlay_conn=None) -> dict:
    """{id ЖК: [лоты]} — id, тип, цена, подъезд, номер, площадь, этаж, срок.

    Лоты читаются из СОБРАННОЙ базы (только чтение), а слой правок — из базы
    стенда: это два разных файла, и смешивать их соединения нельзя. Правки
    наложены до группировки: карточка обязана показывать то, что человек уже
    поправил, а не сырьё сборки.
    """
    ids = [str(i) for i in (hc_ids or []) if i not in (None, "")]
    if not ids:
        return {}
    db = stand_data.child_table_db("apartments")
    cols = {c["name"] for c in stand_data.columns(db, "apartments")}
    want = ["id", "housing_complex_id"] + [
        c for c in ("type", "object_type", "price", "entrance_id",
                    "entrance_number", "number", "total_area", "floor",
                    "delivery_date") if c in cols]
    select = (f"SELECT {', '.join(stand_data.quote(c) for c in want)} "
              f"FROM {stand_data.quote('apartments')} "
              f"WHERE CAST({stand_data.quote('housing_complex_id')} AS TEXT) IN ")
    out: dict = {}

    def overlay(conn, rows):
        keys = [r["id"] for r in rows]
        stand_overlay.apply_overlay(
            rows, "id",
            ("studio", stand_overlay.studio_overlay("apartments", keys)),
            ("stand", stand_overlay.local_overlay(conn, "apartments", keys)))

    if overlay_conn is not None:
        with stand_data.opened(db) as src:
            _collect(src, select, ids, out, lambda rows: overlay(overlay_conn, rows))
        return out
    with stand_data.opened(db) as src, stand_overlay.connect() as ov:
        _collect(src, select, ids, out, overlay=lambda rows: overlay(ov, rows))
    return out


def _collect(src, select, ids, out, overlay):
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        rows = [dict(r) for r in src.execute(
            select + "(" + ",".join("?" * len(chunk)) + ")", chunk)]
        overlay(rows)
        for r in rows:
            out.setdefault(str(r.get("housing_complex_id")), []).append(r)
    return out


def type_rows(lots, limit: int = 0) -> list:
    """Строки «тип — от N ₽ — сколько шт» для одного ЖК."""
    groups: dict = {}
    for lot in lots:
        label, key = short_type(lot.get("type"), lot.get("object_type"))
        g = groups.setdefault(label, {"label": label, "key": key, "count": 0,
                                      "min": None, "types": set()})
        g["count"] += 1
        g["types"].add(str(lot.get("type") or lot.get("object_type") or ""))
        price = _price_number(lot.get("price"))
        if price is not None and (g["min"] is None or price < g["min"]):
            g["min"] = price
    rows = [{"label": g["label"], "count": g["count"], "min_price": g["min"],
             "min_price_formatted": money(g["min"]) if g["min"] else None,
             "type": "; ".join(sorted(t for t in g["types"] if t))[:80],
             "_key": g["key"]}
            for g in groups.values()]
    # жильё раньше нежилых форматов, внутри — по числу комнат
    rows.sort(key=lambda r: r["_key"])
    for r in rows:
        r.pop("_key", None)
    if limit:
        rest = rows[limit:]
        rows = rows[:limit]
        if rest:
            tail_min = min([r["min_price"] for r in rest if r["min_price"]],
                           default=None)
            rows.append({"label": "ещё", "count": sum(r["count"] for r in rest),
                         "min_price": tail_min,
                         "min_price_formatted": money(tail_min),
                         "type": ", ".join(r["label"] for r in rest)[:80],
                         "collapsed": True})
    return rows


# ──────────────────────────────────────────────────────────────
#  ВИТРИНА
# ──────────────────────────────────────────────────────────────
def percent_text(row) -> str:
    """«3,3–5» из percent_min/percent_max: хвост «.0» у целых убираем."""
    parts = []
    for v in (row.get("percent_min"), row.get("percent_max")):
        if v in (None, "", "None"):
            continue
        try:
            parts.append(f"{float(v):g}")
        except (TypeError, ValueError):
            parts.append(str(v))
    if len(parts) == 2 and parts[0] == parts[1]:
        parts = parts[:1]                            # «1,7–1,7» → «1,7»
    return "–".join(parts)


def card(row, lots, sources=()) -> dict:
    """Одна карточка каталога из строки ЖК + её лотов + источников отчёта.

    `sources` — уже собранный список для этого ЖК (`stand_sources.entries_many`):
    в карточке он показывается одной строкой, а подробности открываются в
    детальной карточке. Пустой список означает «в отчёте ссылки нет» — это
    честный факт, а не повод подставить сайт застройщика.
    """
    img = (row.get("image.links.large") or row.get("image.links.original")
           or row.get("image.links.preview") or row.get("image.links.thumb"))
    rows = type_rows(lots, limit=5)
    cheapest = min([r["min_price"] for r in rows if r.get("min_price")],
                   default=None)
    return {
        "id": row.get("id"),
        "name": row.get("name") or row.get("title") or "",
        "developer": row.get("developer") or row.get("developer_name") or "",
        "address": row.get("address") or "",
        "image": img or "",
        "percent": percent_text(row),
        "deadline": row.get("deadline") or row.get("delivery_date_formatted") or "",
        "complex_class": row.get("class.name") or "",
        "site_state": row.get("site_state") or "",
        "rows": rows,
        "lots_total": len(lots),
        "min_price_formatted": money(cheapest),
        "source": row.get("_источник") or "",
        "source_urls": row.get("_источник_url") or "",
        "sources": list(sources or ()),
        "_edit_source": row.get("_edit_source") or {},
    }


# ──────────────────────────────────────────────────────────────
#  ЧЕГО В БАЗЕ НЕТ — фильтры по характеристикам
# ──────────────────────────────────────────────────────────────
# Работа контент-менеджера — это не «все ЖК», а дырки: где нет описания, где
# не загружены рендеры, где цена до сих пор «по запросу». Поэтому флаг отвечает
# на вопрос «есть ли у комплекса непустое значение», а не «есть ли колонка».
#
# Три вещи, которые здесь специально учтены:
#
# • Слой правок наложен ДО проверки. Заполнили описание в стенде (или в
#   студии) — комплекс уходит из «нет описания», иначе фильтр показывает
#   уже сделанную работу и человек правит одно и то же дважды.
# • «Нет рендеров» — это когда пусты ВСЕ варианты картинок, а не одна ссылка:
#   сборка кладёт original/large/preview/thumb и generated_conversions.
# • «Нет цен» и «нет лотов» смотрят не только на поля ЖК, но и в таблицу
#   `apartments`: у комплекса может стоять прочерк в `min_price_apartments`,
#   но при этом лежать лоты с ценами. Нулевая цена — «по запросу», она не
#   считается ценой (то же правило, что и в строках «от N ₽»).
#
# Правки цены отдельного лота тоже входят в счёт: проставили цену в стенде или
# в студии — комплекс выходит из «нет цен». Для этого к группировке по собранной
# базе применяются оба слоя правок поля `price` (`_price_edits`), а не только
# поля самого ЖК.
LACK_FLAGS = (
    {"key": "renders", "label": "нет рендеров",
     "cols": ("renders_count", "image.links.original", "image.links.preview",
              "image.links.large", "image.links.thumb",
              "image.generated_conversions.large",
              "image.generated_conversions.preview", "image.generated_conversions.thumb",
              "image.collection_name"),
     "hint": "после нового сбора — пустой массив images; в старой базе — пусты "
             "все ссылки на основную картинку"},
    {"key": "description", "label": "нет описания", "cols": ("description",),
     "hint": "поле `description` пустое"},
    {"key": "price", "label": "нет цен",
     "cols": ("min_price_apartments", "min_price_apartments_formatted"),
     "needs_lots": "priced",
     "hint": "пустое поле цены ЖК и ни одного лота с ценой (правки цен тоже)"},
    {"key": "lots", "label": "нет лотов", "cols": ("total_apartments",),
     "needs_lots": "any",
     "hint": "в собранной таблице квартир по комплексу пусто"},
    {"key": "deadline", "label": "нет срока сдачи",
     "cols": ("deadline", "deadline_min"), "hint": "оба поля срока пустые"},
    {"key": "address", "label": "нет адреса", "cols": ("address",)},
    # Колонка `class` в сборке пустая у всех (в ней лежит объект, а не подпись),
    # поэтому флаг смотрит на читаемое `class.name`.
    {"key": "class", "label": "нет класса", "cols": ("class.name",),
     "hint": "поле `class.name` пустое"},
    {"key": "transport", "label": "нет транспортной доступности",
     "cols": ("railways",)},
    {"key": "percent", "label": "нет вознаграждения",
     "cols": ("percent_min", "percent_max"), "hint": "0% тоже считается пустым"},
    {"key": "curator", "label": "нет куратора",
     "cols": ("curator.fio", "curator.phone", "curator.email")},
    {"key": "geo", "label": "нет координат", "cols": ("latitude", "longitude")},
    {"key": "announce", "label": "только анонс (не онлайн)", "state": "site_state",
     "not": "online", "hint": "`site_state` отличается от `online`"},
    {"key": "parsing", "label": "сборка не прошла", "state": "parsing_status",
     "hint": "`parsing_status` не единичка"},
)
LACK_BY_KEY = {f["key"]: f for f in LACK_FLAGS}

# «Мало данных» — отдельный класс, а не подмножество «чего нет». Ноль остаётся
# в LACK_FLAGS, ровно один элемент попадает сюда. Начинаем с наблюдаемых
# величин без произвольных порогов «2–4»: один рендер, один лот, одна цена.
# Разные размеры одной обложки (original/large/preview/thumb) НЕ считаются
# отдельными рендерами. Точное число даёт renders_count, посчитанный из images[]
# при сборе; без этой колонки чип галереи скрывается, а не выдаёт обложку за галерею.
LOW_FLAGS = (
    {"key": "renders", "label": "один рендер", "metric": "renders",
     "cols": ("renders_count",),
     "hint": "в массиве images у ЖК ровно одно изображение; размеры обложки "
             "не считаются отдельными рендерами"},
    {"key": "lots", "label": "один лот", "metric": "lots",
     "hint": "в собранной таблице apartments по ЖК ровно одна запись"},
    {"key": "price", "label": "одна цена", "metric": "priced",
     "hint": "только у одного лота есть ненулевая цена; правки цен учитываются"},
)
LOW_BY_KEY = {f["key"]: f for f in LOW_FLAGS}

# Держим результат секунды, а не вечность: счётчики нужны на каждый запрос
# страницы, а пересчёт — это полный проход по ЖК. Ключ — число активных
# правок, так что своя же правка обновляет флаги сразу.
LACK_TTL = 15.0
_lack_cache: dict = {}


def _blank(value) -> bool:
    """Пусто ли значение «по-человечески»: пустая строка, NULL, 0, «[]»."""
    s = str(value if value is not None else "").replace("\u00a0", " ").strip()
    return s in ("", "0", "0.0", "0.00", "None", "none", "null", "[]", "{}")


def flag_cols(flag: dict) -> tuple:
    """Какие колонки ЖК нужны флагу (в том числе служебная `state`)."""
    return tuple(flag.get("cols", ())) + ((flag["state"],) if flag.get("state") else ())


def _lots_stats(db: str) -> dict:
    """{id ЖК: (лотов, лотов с ценой)} — одним запросом плюс поправки на правки.

    Считаем по собранной базе (её цены), а затем поверх накладываем правки цены
    лотов: человек проставил цену в стенде — комплекс выходит из «нет цен».
    Без этого фильтр показывал бы уже сделанную работу.
    """
    adb = stand_data.child_table_db("apartments")
    cols = {c["name"] for c in stand_data.columns(adb, "apartments")}
    if "housing_complex_id" not in cols:
        return {}
    price = stand_data.quote("price") if "price" in cols else None
    # та же чистка строки цены, что в `_price_number`: неразрывный пробел,
    # обычные пробелы, запятая как десятичный разделитель
    expr = ("COALESCE(CAST(REPLACE(REPLACE(REPLACE(CAST(%s AS TEXT), "
            "char(160), ' '), ' ', ''), ',', '.') AS REAL), 0) > 0" % price)
    q = (f"SELECT CAST({stand_data.quote('housing_complex_id')} AS TEXT), COUNT(*)"
         + (f", SUM(CASE WHEN {expr} THEN 1 ELSE 0 END)" if price else ", 0")
         + f" FROM {stand_data.quote('apartments')} GROUP BY 1")
    with stand_data.opened(adb) as conn:
        stats = {str(r[0]): (int(r[1]), int(r[2] or 0)) for r in conn.execute(q)}
    if price and "id" in cols:
        stats = _apply_price_edits(adb, stats, _price_edits())
    return stats


def _price_edits() -> dict:
    """{id лота: новое значение цены} из обоих слоёв правок.

    Слой студии читаем строго `mode=ro` — её база стенду не принадлежит, — а
    правки стенда кладём поверх: именно в таком порядке их накладывает
    `apply_overlay`.
    """
    out: dict = {}
    path = Path(paths.STUDIO_DB)
    if path.exists():
        try:
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as st:
                out.update({str(r[0]): r[1] for r in st.execute(
                    "SELECT record_id, new_value FROM edits "
                    "WHERE source = 'apartments' AND field = 'price' "
                    "AND active = 1")})
        except sqlite3.Error as e:
            logging.debug("stand_catalog: цен студии не видим: %s", e)
    with stand_overlay.connect() as c:
        out.update({str(r[0]): r[1] for r in c.execute(
            "SELECT record_id, new_value FROM sedits "
            "WHERE source = 'apartments' AND field = 'price' AND active = 1")})
    return out


def _apply_price_edits(adb, stats: dict, edits: dict) -> dict:
    """Правка цены лота двигает счётчик «лотов с ценой» его комплекса."""
    ids = list(edits)
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        marks = ",".join("?" * len(chunk))
        with stand_data.opened(adb) as conn:
            rows = conn.execute(
                f"SELECT CAST({stand_data.quote('id')} AS TEXT), "
                f"CAST({stand_data.quote('housing_complex_id')} AS TEXT), "
                f"{stand_data.quote('price')} "
                f"FROM {stand_data.quote('apartments')} "
                f"WHERE CAST({stand_data.quote('id')} AS TEXT) IN ({marks})", chunk)
            for lot_id, hc_id, original in rows:
                if hc_id not in stats:
                    continue
                was = _price_number(original) is not None
                now = _price_number(edits.get(lot_id)) is not None
                if was == now:
                    continue
                n, priced = stats[hc_id]
                stats[hc_id] = (n, max(0, priced + (1 if now else -1)))
    return stats


def _render_details(db: str) -> dict:
    """{id ЖК: точное число images[]} из карточек, если их уже собрали."""
    try:
        cols = {c["name"] for c in stand_data.columns(db, "housing_complexes_details")}
    except (stand_data.UnknownTable, FileNotFoundError):
        return {}
    if not {"id", "renders_count"} <= cols:
        return {}
    with stand_data.opened(db) as conn:
        return {str(r[0]): r[1] for r in conn.execute(
            "SELECT CAST(id AS TEXT), renders_count FROM housing_complexes_details "
            "WHERE renders_count IS NOT NULL")}


def _known_render_count(row: dict) -> bool:
    return str(row.get("renders_count_known") or "0").strip() in ("1", "1.0", "true")


def _flag_is_lacking(flag: dict, row: dict, stats) -> bool:
    if flag.get("state"):
        value = str(row.get(flag["state"]) or "").strip().lower()
        if flag.get("not") is not None:
            return value != flag["not"]           # «не онлайн», например
        return value in ("", "0", "none", "null")  # флаг-признак: не единичка
    # Точная метрика отражает всю галерею images[]. Если галерею ещё не
    # запрашивали, неизвестное значение нельзя считать ни нулём, ни единицей.
    if flag["key"] == "renders" and flag["cols"] == ("renders_count",):
        return _known_render_count(row) and _blank(row.get("renders_count"))
    # Флаг с несколькими полями срабатывает, только если пусты ВСЕ они:
    # «нет рендеров» в старой базе — когда не осталось ни одной ссылки.
    if not all(_blank(row.get(c)) for c in flag["cols"]):
        return False
    need = flag.get("needs_lots")
    if need:
        # лоты привязаны к идентификатору из сборки, а не к тому, что в поле
        # `id` осталось после правок
        n, priced = stats.get(str(row.get("_origin_id") or row.get("id")), (0, 0))
        return priced == 0 if need == "priced" else n == 0
    return True


def _flag_is_low(flag: dict, row: dict, stats) -> bool:
    """Ровно один элемент по конкретному показателю; ноль сюда не входит."""
    metric = flag["metric"]
    if metric == "renders":
        if not _known_render_count(row):
            return False
        try:
            return float(str(row.get("renders_count")).strip().replace(",", ".")) == 1
        except (TypeError, ValueError):
            return False
    n, priced = stats.get(str(row.get("_origin_id") or row.get("id")), (0, 0))
    if metric == "lots":
        return n == 1
    if metric == "priced":
        return priced == 1
    raise ValueError(f"неизвестный показатель «мало данных»: {metric}")


def _overlay_signature() -> str:
    """Отпечаток обоих слоёв правок: по нему протухает кэш скана.

    Одного числа активных правок мало: замена значения в той же строке их число
    не меняет, а откат — меняет, но не добавляет строк. Поэтому считаем три
    числа: строк всего, максимальный rowid и сколько из них активно. Так
    «поставил цену → снял цену → откатил» всегда дают новый скан.

    Базу студии читаем строго `mode=ro` и своим соединением, а не
    `stand_overlay.connect`: то соединение создаёт файл и включает WAL, а для
    чужой базы студии так нельзя. Файла нет или чтение упёрлось в WAL — слой в
    подпись не входит, и `/api/overview` об этом скажет сам.
    """
    with stand_overlay.connect() as probe:
        rows, top, active = probe.execute(
            "SELECT COUNT(*), COALESCE(MAX(rowid), 0), COALESCE(SUM(active), 0) "
            "FROM sedits").fetchone()
    sig = f"stand:{rows}:{top}:{active}"
    path = Path(paths.STUDIO_DB)
    if path.exists():
        try:
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as st:
                rows, top, active = st.execute(
                    "SELECT COUNT(*), COALESCE(MAX(rowid), 0), "
                    "COALESCE(SUM(active), 0) FROM edits").fetchone()
            sig += f"|studio:{rows}:{top}:{active}"
        except sqlite3.Error as e:
            logging.debug("stand_catalog: слой студии в подпись не вошёл: %s", e)
    return sig


def lack_scan(db: str = "redcat") -> dict:
    """{id ЖК: [флагов]} + счётчики по всем комплексам, с наложенными правками."""
    hc_db = db                                   # спрашиваем ровно ту базу, что назвали
    # В ключе — путь к базе: в тестах база подменяется каждый раз, и счётчик
    # правок сам по себе разные файлы не различает.
    key = (str(stand_data.db_path(db)), _overlay_signature(),
           int(time.time() // LACK_TTL))
    if key in _lack_cache:
        return _lack_cache[key]

    cols = {c["name"] for c in stand_data.columns(hc_db, "housing_complexes")}
    want = ["id", "name"]
    if "renders_count_known" in cols:
        want.append("renders_count_known")
    # Регионы считаем этим же проходом: отдельный проход по 1360 ЖК с наложением
    # слоёв был бы вторым полным чтением базы ради тех же строк.
    has_region = "region_id" in cols
    if has_region:
        want.append("region_id")
    for flag in LACK_FLAGS + LOW_FLAGS:             # нужные колонки обоих классов
        for c in flag_cols(flag):
            if c in cols and c not in want:
                want.append(c)
    select = (f"SELECT {', '.join(stand_data.quote(c) for c in want)} "
              f"FROM {stand_data.quote('housing_complexes')}")
    with stand_data.opened(hc_db) as conn:
        rows = [dict(r) for r in conn.execute(select)]
    details = _render_details(hc_db)
    has_exact_renders = bool(details) or "renders_count_known" in cols
    # Список ЖК не содержит images[]. Старый renders_count, выведенный из
    # обложки, стираем как неизвестный; точную галерею берём из карточек.
    # Слой ручных правок применяется после этой подстановки и не затирается.
    for r in rows:
        r["_origin_id"] = str(r.get("id"))
        if r["_origin_id"] in details:
            r["renders_count"] = details[r["_origin_id"]]
            r["renders_count_known"] = 1
        elif not _known_render_count(r):
            r["renders_count"] = None
            r["renders_count_known"] = 0
    table = "housing_complexes"
    with stand_overlay.connect() as ov:
        stand_overlay.apply_overlay(
            rows, stand_data.id_field([{"name": c} for c in want]),
            ("studio", stand_overlay.studio_overlay(table, [r["_origin_id"] for r in rows])),
            ("stand", stand_overlay.local_overlay(ov, table, [r["_origin_id"] for r in rows])))
    stats = _lots_stats(db)
    lot_cols = {c["name"] for c in stand_data.columns(db, "apartments")}
    # Флаг считается по тем колонкам, которые в базе действительно есть: в
    # кривой или урезанной сборке `image.links.thumb` может отсутствовать, и
    # это не повод терять «нет рендеров» целиком.
    usable = []
    for f in LACK_FLAGS:
        if f["key"] == "renders" and "renders_count" in cols and has_exact_renders:
            usable.append(dict(f, cols=("renders_count",)))
            continue
        have = [c for c in flag_cols(f) if c in cols]
        if not have:
            continue
        usable.append(f if f.get("state") else dict(f, cols=tuple(have)))
    usable_low = []
    for f in LOW_FLAGS:
        if f["metric"] == "renders":
            if "renders_count" in cols and has_exact_renders:
                usable_low.append(f)
        elif f["metric"] == "lots" and "housing_complex_id" in lot_cols:
            usable_low.append(f)
        elif f["metric"] == "priced" and "price" in lot_cols:
            usable_low.append(f)
    flags: dict = {}
    counts = {f["key"]: 0 for f in LACK_FLAGS}
    low: dict = {}
    low_counts = {f["key"]: 0 for f in LOW_FLAGS}
    region_of: dict = {}
    region_counts: dict = {}
    for r in rows:
        mine = [f["key"] for f in usable if _flag_is_lacking(f, r, stats)]
        flags[r["_origin_id"]] = mine
        for k in mine:
            counts[k] += 1
        mine_low = [f["key"] for f in usable_low if _flag_is_low(f, r, stats)]
        low[r["_origin_id"]] = mine_low
        for k in mine_low:
            low_counts[k] += 1
        if has_region:
            raw = r.get("region_id")
            rid = "" if _blank(raw) else str(raw).strip()
            region_of[r["_origin_id"]] = rid
            region_counts[rid] = region_counts.get(rid, 0) + 1
    out = {"flags": flags, "counts": counts, "total": len(rows),
           "keys": [f["key"] for f in usable],
           "low": low, "low_counts": low_counts,
           "low_keys": [f["key"] for f in usable_low],
           "region_field": has_region, "regions": region_counts,
           "region_of": region_of,
           "key": key,
           "note": "флаги считаются по собранным полям с наложенными правками "
                   "стенда и студии; «нет/мало цен» и «нет/мало лотов» смотрят "
                   "ещё и в таблицу apartments — её цены тоже с правками"}
    _lack_cache.clear()                            # одна живая запись, не разрастается
    _lack_cache[key] = out
    return out


def lack_flags_public(scan: dict) -> list:
    """Список чипов для фронта: ключ, подпись, счётчик, подсказка.

    Флагов, для которых в базе нет ни одной подходящей колонки, в списке нет
    сознательно: чип «нет рендеров 0» на базе без колонок про картинки врал бы,
    что проверять там нечего.
    """
    keys = set(scan.get("keys") or LACK_BY_KEY)
    return [{"key": f["key"], "label": f["label"], "count": scan["counts"][f["key"]],
             "hint": f.get("hint", "")} for f in LACK_FLAGS if f["key"] in keys]


def low_flags_public(scan: dict) -> list:
    """Чипы «мало данных»: считаются отдельно от одноимённых фильтров отсутствия."""
    keys = set(scan["low_keys"] if "low_keys" in scan else LOW_BY_KEY)
    return [{"key": f["key"], "label": f["label"],
             "count": scan["low_counts"][f["key"]], "hint": f.get("hint", "")}
            for f in LOW_FLAGS if f["key"] in keys]


def _parse_keys(raw, allowed: dict) -> list:
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        keys = [str(x) for x in raw]
    else:
        keys = [s.strip() for s in str(raw).split(",")]
    out = []
    for k in keys:
        if not k:
            continue
        if k not in allowed:
            raise ValueError("неизвестный фильтр «%s»; есть: %s"
                             % (k, ", ".join(allowed)))
        if k not in out:
            out.append(k)
    return out


def parse_lack(raw) -> list:
    """`renders,price` → ['renders', 'price']; неизвестный ключ — ошибка."""
    return _parse_keys(raw, LACK_BY_KEY)


def parse_low(raw) -> list:
    """Ключи «мало данных» проверяются отдельно: смысл у `low` другой."""
    return _parse_keys(raw, LOW_BY_KEY)


# ──────────────────────────────────────────────────────────────
#  РЕГИОНЫ — фильтр по субъекту
# ──────────────────────────────────────────────────────────────
# Что здесь важно:
#
# • Счётчики берутся из того же прохода, что и флаги «чего нет», и поверх обоих
#   слоёв правок: поправил `region_id` — комплекс уже считается в новом регионе.
# • Подписи берём из справочника `regions` СОБРАННОЙ базы, а не на подумать:
#   в базе 47 регионов, и выдуманное название было бы враньем о данных.
# • id сравниваются как текст: сборка кладёт `region_id` строкой ('20003956'),
#   а `regions.id` — целым, и числовое «=» не нашло бы ни одного ЖК.
# • Регионы справочника без комплексов остаются в списке с нулём, а id, которого
#   в справочнике нет, виден отдельной строкой — иначе «регион 20008234: 1»
#   выглядел бы потерянным комплексом.
REGIONS_TABLE = "regions"
NO_REGION_LABEL = "регион не указан"


def _region_names(db: str = "redcat") -> dict:
    """{id региона: название} из справочника собранной базы; {} если его нет."""
    try:
        cols = {c["name"] for c in stand_data.columns(db, REGIONS_TABLE)}
    except stand_data.UnknownTable:
        return {}
    if "id" not in cols or "name" not in cols:
        return {}
    with stand_data.opened(db) as conn:
        return {str(r[0]): str(r[1] or "").strip() for r in conn.execute(
            f"SELECT CAST({stand_data.quote('id')} AS TEXT), "
            f"{stand_data.quote('name')} FROM {stand_data.quote(REGIONS_TABLE)}")}


def region_label(rid: str, names: dict) -> str:
    if not rid:
        return NO_REGION_LABEL
    return names.get(rid) or f"нет в справочнике ({rid})"


def region_list(scan: dict, names: dict) -> list:
    """[{id, name, count}] — по убыванию комплексов, затем по названию."""
    counts = scan.get("regions", {})
    out = [{"id": rid, "name": region_label(rid, names),
            "count": counts.get(rid, 0)}
           for rid in set(counts) | set(names)]
    out.sort(key=lambda r: (-r["count"], r["name"].casefold()))
    return out


def resolve_region(raw, scan: dict, names: dict) -> str:
    """Значение фильтра → id региона. Принимает и id, и название.

    Неизвестное значение — ошибка, а не пустой экран: человек должен увидеть,
    что фильтр набран мимо, а не решать, что в регионе нет комплексов.
    """
    s = str(raw if raw is not None else "").strip()
    if not s:
        return ""
    if not scan.get("region_field"):
        raise ValueError("в собранной базе нет поля `region_id` — фильтром по "
                         "региону пользоваться нечем")
    if s in scan["regions"] or s in names:
        return s
    hits = sorted(rid for rid, nm in names.items() if nm.casefold() == s.casefold())
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise ValueError(f"регионов с названием «{s}» в справочнике больше одного: "
                         f"{', '.join(hits)} — уточните id")
    raise ValueError(f"региона «{s}» нет: ни такого id, ни такого названия "
                     f"(регионов в справочнике {len(names)})")


def showcase_scope(db: str = "redcat", lack=None, region=None, ids=None,
                   always_scan: bool = False, low=None) -> dict:
    """Какие ЖК оставляют фильтры витрины: «чего нет», «мало» и регион.

    Это единственное место, где решается состав выборки под фильтрами, — из
    него считают и карточки на экране, и выгрузку CSV. Два разных описания тех
    же фильтров обязательно разошлись бы, и человек качал бы не то, что выбрал.

    • `ids`, если задан, сужается вместе со всем остальным: «только выбранное»
      и чипы складываются («из выделенных — те, где нет цен»), а не перекрывают
      друг друга.
    • `ids=None` на выходе означает «ограничивать нечем» — ровно то, что ждёт
      `stand_data.fetch`. Пустой список — это «под фильтры не попал никто», и
      выборка честно пустая.
    • `always_scan` — пройти по базе и без фильтров: счётчики чипов и список
      регионов нужны витрине на каждом запросе страницы.

    Фильтры витрины описывают только жилые комплексы; на другую таблицу их
    навешивать нечем, и вызывающий обязан это проверить сам.
    """
    lack = parse_lack(lack)
    low = parse_low(low)
    need_scan = bool(lack or low) or region not in (None, "") or always_scan
    scan = lack_scan(db) if need_scan else None
    keep_ids = list(ids) if ids is not None else None
    if lack:                                     # отмеченные флаги складываются через «и»
        wanted = set(lack)
        keep = {i for i, flags in scan["flags"].items() if wanted <= set(flags)}
        keep_ids = (sorted(keep) if keep_ids is None
                    else [i for i in keep_ids if str(i) in keep])
    if low:
        wanted = set(low)
        keep = {i for i, flags in scan["low"].items() if wanted <= set(flags)}
        keep_ids = (sorted(keep) if keep_ids is None
                    else [i for i in keep_ids if str(i) in keep])
    region_id = ""
    # Подписи регионов нужны и для списка в ответе, и для подписи выбранного.
    names = _region_names(db) if scan else {}
    if region not in (None, ""):
        region_id = resolve_region(region, scan, names)
        keep = {i for i, rid in scan["region_of"].items() if rid == region_id}
        keep_ids = (sorted(keep) if keep_ids is None
                    else [i for i in keep_ids if str(i) in keep])
    can_region = bool(scan and scan.get("region_field"))
    return {"ids": keep_ids, "lack": lack, "low": low, "scan": scan, "names": names,
            "region": region_id,
            "region_name": region_label(region_id, names) if region_id else "",
            "regions": region_list(scan, names) if can_region else [],
            "region_note": "" if can_region else (
                "фильтр по региону недоступен: в собранной базе нет поля "
                "`region_id`" if scan else "")}


def catalog(db: str = "redcat", q: str = None, filters=(), sort: str = None,
            order: str = "asc", offset: int = 0, limit: int = CARD_PAGE,
            ids=None, lack=None, region=None, low=None) -> dict:
    """Страница карточек ЖК в стиле каталога.

    `ids` — чтобы открыть ровно выбранные комплексы (режим «выбранное»),
    `lack` — фильтры «чего нет», `low` — «мало данных» (`renders,lots,price`),
    `region` — id или название региона, остальное — параметры `/api/rows`.
    """
    limit = max(1, min(int(limit or CARD_PAGE), MAX_CARDS))
    offset = max(0, int(offset or 0))
    table = "housing_complexes"
    filters, sort_note = sort_filters(sort, filters)
    # Скан по всем ЖК нужен и ради счётчиков чипов, и ради самого фильтра —
    # и флагов «чего нет», и региона. Одиночная карточка (`ids` без фильтров)
    # обходится без него: она и так знает, какой ЖК показать.
    scope = showcase_scope(db, lack=lack, low=low, region=region, ids=ids,
                           always_scan=ids is None)
    lack, low, ids = scope["lack"], scope["low"], scope["ids"]
    scan = scope["scan"]
    page = stand_data.fetch(db, table, q=q, filters=filters, ids=ids,
                            sort=sort or "name", order=order or "asc",
                            offset=offset, limit=limit)
    keys = [r.get(page["id_field"]) for r in page["rows"]]
    # Источник — до правок и по id из сборки: иначе правка `id` отвязала бы
    # карточку от её строки отчёта.
    source_cols = stand_sources.virtual_fields(db, table)
    if source_cols:
        stand_sources.attach(db, table, page["rows"], page["id_field"])
        source_map = stand_sources.entries_many(db, table, keys)
    else:
        source_map = {}
    with stand_overlay.connect() as conn:
        studio = stand_overlay.studio_overlay(table, keys)
        local = stand_overlay.local_overlay(conn, table, keys)
        stand_overlay.apply_overlay(page["rows"], page["id_field"],
                                    ("studio", studio), ("stand", local))
        lots = lots_by_complex(keys, overlay_conn=conn)
    cards = [card(r, lots.get(str(k), []), source_map.get(str(k), []))
             for r, k in zip(page["rows"], keys)]
    return {"table": table, "db": db, "id_field": page["id_field"],
            "cards": cards, "total": page["total"], "offset": offset,
            "limit": limit, "sort_note": sort_note,
            "lack": lack, "low": low,
            "lack_flags": lack_flags_public(scan) if scan else [],
            "low_flags": low_flags_public(scan) if scan else [],
            "lack_scan_note": scan["note"] if scan else "",
            "region": scope["region"],
            "region_name": scope["region_name"],
            "regions": scope["regions"],
            "region_note": scope["region_note"],
            "source_layer": bool(source_cols),
            "note": "цены по типам считаются по таблице apartments; "
                    "ноль в цене — это «по запросу», в «от … ₽» не входит"}


# ──────────────────────────────────────────────────────────────
#  ПОДЪЕЗДЫ И КВАРТИРЫ ВНУТРИ НИХ
# ──────────────────────────────────────────────────────────────
def _entrance_sort(name: str):
    """«секция 2» раньше «секции 10»: числа в названии сравниваем числами."""
    digits = [int(n) for n in re.findall(r"\d+", str(name or ""))]
    return (0, digits[0] if digits else 10 ** 6, str(name or ""))


def _number_sort(value):
    """Номер квартиры тоже сравниваем по-человечески: 7, 104, 106, а не 104, 106, 7."""
    s = str(value if value is not None else "").strip()
    head = re.match(r"^(\d+)", s)
    return (0, int(head.group(1)), s) if head else (1, 0, s)


def entrances(db: str = "redcat", record_id=None,
              per_entrance: int = APARTMENTS_PER_ENTRANCE) -> dict:
    """Подъезды ЖК, внутри каждого — квартиры этого подъезда."""
    hc_db = stand_data.child_table_db("housing_complexes")
    complex_row = stand_data.find_one(hc_db, "housing_complexes", record_id)
    if complex_row is None:
        raise ValueError(f"ЖК «{record_id}» в собранной базе нет")
    lots = lots_by_complex([record_id]).get(str(record_id), [])
    groups: dict = {}
    for lot in lots:
        key = str(lot.get("entrance_id") if lot.get("entrance_id") is not None
                  else (lot.get("entrance_number") or ""))
        g = groups.setdefault(key, {
            "entrance_id": lot.get("entrance_id"),
            "name": str(lot.get("entrance_number") or "без подъезда"),
            "apartments": [], "count": 0, "min": None})
        g["count"] += 1
        price = _price_number(lot.get("price"))
        if price is not None and (g["min"] is None or price < g["min"]):
            g["min"] = price
        g["apartments"].append(lot)
    out = []
    per_entrance = max(1, min(int(per_entrance or APARTMENTS_PER_ENTRANCE), 200))
    for g in sorted(groups.values(), key=lambda x: _entrance_sort(x["name"])):
        shown = sorted(g["apartments"],
                       key=lambda a: (_number_sort(a.get("number")),
                                      a.get("floor") or 0))[:per_entrance]
        out.append({"entrance_id": g["entrance_id"], "name": g["name"],
                    "total": g["count"],
                    "min_price_formatted": money(g["min"]),
                    "apartments": [
                        {"id": a.get("id"), "number": a.get("number"),
                         "type": (a.get("type") or a.get("object_type") or ""),
                         "floor": a.get("floor"), "total_area": a.get("total_area"),
                         "price": a.get("price"),
                         "price_formatted": money(a.get("price")),
                         "delivery_date": a.get("delivery_date"),
                         "_edit_source": a.get("_edit_source") or {}}
                        for a in shown],
                    "truncated": g["count"] > len(shown)})
    return {"db": hc_db, "table": "housing_complexes", "id": record_id,
            "name": complex_row.get("name") or "",
            "entrances": out[:MAX_ENTRANCES], "entrances_total": len(out),
            "lots_total": len(lots)}
