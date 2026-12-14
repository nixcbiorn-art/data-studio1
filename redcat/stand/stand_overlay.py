"""stand_overlay — слой массовых правок стенда и его перенос в студию.

Почему пакет, а не «просто UPDATE»
---------------------------------
Массовая правка по определению опасна: одна опечатка в правиле уезжает на
тысячи строк. Поэтому здесь три предохранителя:

  • **предпросмотр до записи** — `preview()` возвращает список «было → стало»
    и число затронутых строк, и только после него вызывается `apply()`;
  • **пакет** — все строки одного изменения лежат в одной записи `batches`,
    и откатывается она целиком, одной кнопкой (`revert`);
  • **перенос только по нажатию** — в общий слой правок студии (`studio.db`)
    пакет уезжает исключительно явным вызовом `push()`, в совместимом с
    студией формате (`source` = имя таблицы, `record_id` = значение её id-
    столбца), тем же `set_edits_bulk`, которым пользуется сама студия.

Стенд при этом видит и правки, уже сделанные в студии: они накладываются
первым слоем, поверх — свои.
"""
from __future__ import annotations

import contextlib
import html
import json
import logging
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from redcat.core import paths
from redcat.data import studio_store
from redcat.stand import stand_data

STAND_DB = paths.STAND_DB

# Как стенду виделся слой студии при последнем чтении. Это не «состояние
# гонки», а подсказка интерфейсу: правок студийного слоя может не быть видно,
# потому что чужую базу мы открываем строго на чтение.
_studio_state = {"state": "не проверялось", "detail": ""}


def _set_studio_state(state: str, detail: str = "") -> None:
    _studio_state["state"] = state
    _studio_state["detail"] = detail

# Потолок пачки: 5 000 строк за раз. Больше — это уже не «проверить
# предпросмотр», а скользящий по глазам обрывок вывода.
MAX_BATCH = 5000

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    db TEXT NOT NULL,
    source TEXT NOT NULL,
    field TEXT NOT NULL,
    rule TEXT NOT NULL,
    params TEXT NOT NULL DEFAULT '{}',
    selection TEXT NOT NULL DEFAULT '',
    n INTEGER NOT NULL DEFAULT 0,
    author TEXT NOT NULL DEFAULT 'stand',
    note TEXT NOT NULL DEFAULT '',
    pushed_ts TEXT,
    reverted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_batches_src ON batches(db, source, ts);

CREATE TABLE IF NOT EXISTS sedits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch INTEGER NOT NULL REFERENCES batches(id),
    source TEXT NOT NULL,
    record_id TEXT NOT NULL,
    field TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    ts TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_sedits_key ON sedits(source, record_id, field, active);
CREATE INDEX IF NOT EXISTS idx_sedits_batch ON sedits(batch, active);

-- Загруженные файлы. Свои таблицы нарочно, а не поверх собранных: сборщик
-- пересоздаёт их при каждом запуске, а загруженный человеком список должен
-- переживать любой сбор.
CREATE TABLE IF NOT EXISTS imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL,
    cols TEXT NOT NULL DEFAULT '[]',
    n_rows INTEGER NOT NULL DEFAULT 0,
    n_bad INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS import_rows (
    import_id INTEGER NOT NULL REFERENCES imports(id),
    pos INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (import_id, pos)
);
"""


# ──────────────────────────────────────────────────────────────
#  ХРАНИЛИЩЕ
# ──────────────────────────────────────────────────────────────
@contextlib.contextmanager
def connect(path=None):
    """Открывает (и при необходимости создаёт) stand.db."""
    p = str(path or STAND_DB)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _to_text(value) -> str:
    """Значение ячейки как текст. Целые float приходят из базы как 4.0 —
    в правку должно уходить «4», иначе каждое второе поле «изменится» само
    собой только из-за формата."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _retype(original, text: str):
    """Обратно к типу колонки — как это делает студия при наложении правок."""
    if isinstance(original, (int, float)) and not isinstance(original, bool):
        try:
            f = float(text)
            return int(f) if f.is_integer() and isinstance(original, int) else f
        except (TypeError, ValueError):
            return text
    return text


# ──────────────────────────────────────────────────────────────
#  ПРАВИЛА МАССОВЫХ ПРАВОК
# ──────────────────────────────────────────────────────────────
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\f\v]+")
_NL_RE = re.compile(r"\n{3,}")
# Пробелы (любой ширины, кроме перевода строки) вокруг перевода строки.
_NL_SPACE_RE = re.compile(r"[^\S\n]*\n[^\S\n]*")
# Неразрывные и «тонкие» пробелы: в HTML их отдают &nbsp; и компании,
# копипастящие описания из карточек. Обычный regex их не считает пробелом.
_NBSP_RE = re.compile("[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000\ufeff]")

RULES = {
    "set": {
        "label": "Задать значение",
        "hint": "Перезаписывает поле выбранным значением.",
        "params": [{"name": "value", "label": "Новое значение", "default": ""}],
    },
    "fill_empty": {
        "label": "Заполнить пустые",
        "hint": "Работает только там, где поле пустое — остальное не трогает.",
        "params": [{"name": "value", "label": "Чем заполнять", "default": ""}],
    },
    "clear": {"label": "Очистить поле", "hint": "Ставит пустое значение.",
              "params": []},
    "replace": {
        "label": "Найти и заменить",
        "hint": "Подстрока меняется в любом месте значения.",
        "params": [{"name": "find", "label": "Найти", "default": ""},
                   {"name": "value", "label": "Заменить на", "default": ""},
                   {"name": "ignore_case", "label": "Без учёта регистра",
                    "type": "bool", "default": True}],
    },
    "trim": {
        "label": "Прибрать пробелы",
        "hint": "Срезает края, схлопывает повторяющиеся пробелы и пустые строки.",
        "params": [],
    },
    "strip_tags": {
        "label": "Убрать HTML-разметку",
        "hint": "Для полей с описанием: теги → перевод строки, сущности (&nbsp;) → символы.",
        "params": [],
    },
    "case": {
        "label": "Регистр",
        "hint": "К каждому слову с большой / весь верх / весь низ.",
        "params": [{"name": "mode", "label": "Режим", "type": "select",
                    "choices": ["title", "upper", "lower"], "default": "title"}],
    },
    "wrap": {
        "label": "Добавить до и/или после",
        "hint": "Например, «ЖК » перед названием.",
        "params": [{"name": "prefix", "label": "Спереди", "default": ""},
                   {"name": "suffix", "label": "Сзади", "default": ""}],
    },
    "map": {
        "label": "По справочнику из файла",
        "hint": "Двухколоночный файл «старое;новое»: значения слева заменяются правыми.",
        "params": [{"name": "table", "label": "Справочник (старое → новое)",
                    "type": "map", "default": {}},
                   {"name": "ignore_case", "label": "Без учёта регистра",
                    "type": "bool", "default": True}],
    },
}


def _rule_trim(text: str, params: dict) -> str:
    """Приводит текст к аккуратному виду.

    Порядок важен: сначала убираем пробелы вокруг переводов строк (их оставил
    хотя бы тот же `strip_tags`), затем схлопываем идущие подряд пробелы, и
    только потом — пустые строки. Иначе «прибрать пробелы» оставляло бы
    висящий пробел в конце строки, и человек правил бы файл второй раз.
    """
    out = _NL_SPACE_RE.sub("\n", text.replace("\r", "\n"))
    out = _SPACE_RE.sub(" ", out).strip()
    return _NL_RE.sub("\n\n", out).strip()


def _rule_strip_tags(text: str, params: dict) -> str:
    out = html.unescape(_TAG_RE.sub("\n", text))
    # &nbsp; и тонкие пробелы — не \x20: regex выше их не видит, а в описаниях
    # ЖК их полно. Заменяем на обычный пробел и причесываем как обычно.
    out = _NBSP_RE.sub(" ", out)
    return _rule_trim(out, params)


def _rule_case(text: str, params: dict) -> str:
    mode = (params.get("mode") or "title").lower()
    if mode == "upper":
        return text.upper()
    if mode == "lower":
        return text.lower()
    # title: каждое слово с большой, но аббревиатуры из заглавных («ГК», «МЦД-4»)
    # не режем в «Гк» — их оставляем как есть.
    return " ".join(w if (w.isupper() and len(w) > 1) else w.capitalize()
                    for w in text.split(" "))


def apply_rule(rule: str, old_value, params: dict | None = None):
    """Новое значение строки по правилу. None — правило ничего не меняет.

    Возвращает None и когда результат совпал со старым: такие строки не
    должны попадать ни в предпросмотр, ни в пакет, иначе «изменено 5000
    строк» врёт про реальность.
    """
    params = params or {}
    text = _to_text(old_value)
    if rule == "set":
        new = _to_text(params.get("value", ""))
    elif rule == "fill_empty":
        new = _to_text(params.get("value", "")) if text.strip() == "" else None
    elif rule == "clear":
        new = ""
    elif rule == "replace":
        find = _to_text(params.get("find"))
        if find == "":
            new = None
        else:
            repl = _to_text(params.get("value"))
            if params.get("ignore_case", True):
                new = re.sub(re.escape(find), repl.replace("\\", "\\\\"),
                             text, flags=re.IGNORECASE)
            else:
                new = text.replace(find, repl)
    elif rule == "trim":
        new = _rule_trim(text, params)
    elif rule == "strip_tags":
        new = _rule_strip_tags(text, params)
    elif rule == "case":
        new = _rule_case(text, params)
    elif rule == "wrap":
        new = _to_text(params.get("prefix")) + text + _to_text(params.get("suffix"))
    elif rule == "map":
        table = params.get("table") or {}
        key = text.casefold() if params.get("ignore_case", True) else text
        lookup = {(k.casefold() if params.get("ignore_case", True) else k): v
                  for k, v in table.items()}
        new = _to_text(lookup[key]) if key in lookup else None
    else:
        raise ValueError(f"неизвестное правило «{rule}»")
    if new is None or new == text:
        return None
    return new


# ──────────────────────────────────────────────────────────────
#  НАЛОЖЕНИЕ СЛОЁВ
# ──────────────────────────────────────────────────────────────
def studio_overlay(source: str, record_ids) -> dict:
    """Правки, сделанные в студии (читаем тот же слой, что и она).

    Файл `studio.db` принадлежит приложению-студии, и стенд не имеет права его
    трогать: соединение открывается строго `mode=ro`. Из-за этого стенд не может
    ни создать отсутствующую базу, ни сделать чекпоинт её WAL — то есть байты
    чужого файла остаются байтами чужого файла. Если такое чтение невозможно
    (например, база в WAL и требует восстановления), слой просто не показываем
    и честно говорим об этом в `/api/overview`, а не открываем базу на запись.
    """
    path = Path(paths.STUDIO_DB)
    if not path.exists():
        _set_studio_state("empty", "базы студии ещё нет — её правки не показываем")
        return {}
    try:
        out = studio_store.overlay_for(path, source, record_ids, ro=True)
    except sqlite3.Error as e:
        _set_studio_state("blocked",
                          f"базу студии читаем только на чтение, слой недоступен: {e}")
        logging.debug("stand: слой студии недоступен: %s", e)
        return {}
    _set_studio_state("ok", "")
    return out


def studio_state() -> dict:
    """Как стенду виделся слой студии при последнем чтении."""
    return dict(_studio_state)


def studio_probe() -> dict:
    """Проверяет, можно ли читать базу студии на чтение, и отвечает почему нет.

    Делает это специально до первой страницы данных: если слой недоступен,
    пользователю нужно объяснение, а не молча пропавшие чужие правки.
    """
    path = Path(paths.STUDIO_DB)
    if not path.exists():
        _set_studio_state("empty", "базы студии ещё нет — её правки не показываем")
        return dict(_studio_state)
    try:
        with contextlib.closing(studio_store.connect(path, ro=True)) as conn:
            conn.execute("SELECT 1 FROM edits LIMIT 1").fetchone()
    except sqlite3.Error as e:
        _set_studio_state("blocked", f"базу студии не удалось прочитать: {e}")
        return dict(_studio_state)
    _set_studio_state("ok", "")
    return dict(_studio_state)


def local_overlay(conn, source: str, record_ids) -> dict:
    """Активные правки самого стенда: {record_id: {field: value}}."""
    ids = [str(r) for r in record_ids if r is not None]
    if not ids:
        return {}
    out: dict = {}
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        marks = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT record_id, field, new_value FROM sedits WHERE active=1 "
            f"AND source=? AND record_id IN ({marks}) ORDER BY ts, id",
            [source] + chunk)
        for r in rows:
            out.setdefault(r["record_id"], {})[r["field"]] = r["new_value"]
    return out


def apply_overlay(rows, id_field: str, *layers) -> list:
    """Накладывает слои правок (ранний — слабее, поздний — сильнее).

    Строка получает `_original` (что было в собранной базе), `_edited` (список
    полей) и `_edit_source` — откуда приехала правка: studio / stand. Без этого
    контент-менеджер не отличит своё изменение от чужого.

    Порядок важен: `_original` снимается ДО записи, иначе при двух слоях (студия
    + стенд) в «было» уезжало бы уже переписанное значение и предпросмотр
    правки показывал бы сам себя. Тип колонки тоже сверяем с настоящим
    оригиналом, а не с тем, что записал предыдущий слой.
    """
    for row in rows:
        rid = str(row.get(id_field))
        touched: list = []
        for _name, layer in layers:
            for field in (layer.get(rid) or {}):
                if field not in touched:
                    touched.append(field)
        if not touched:
            continue
        original = {f: row.get(f) for f in touched}
        origin: dict = {}
        for name, layer in layers:
            patch = layer.get(rid)
            if not patch:
                continue
            for field, value in patch.items():
                row[field] = _retype(original.get(field), value)
                origin[field] = name
        row["_original"] = original
        row["_edited"] = sorted(touched)
        row["_edit_source"] = origin
    return rows


# ──────────────────────────────────────────────────────────────
#  ПРЕДПРОСМОТР → ПАКЕТ → ОТКАТ → ПЕРЕНОС
# ──────────────────────────────────────────────────────────────
def _selection(db: str, table: str, ids=None, q=None, filters=None,
               sort=None, order="asc"):
    """Все строки выборки (с учётом наложенных слоёв) — до MAX_BATCH + 1.

    Слоя два: правки студии и правки самого стенда. Оба нужны, потому что
    человек работает с тем, что видит: если вторая массовая правка считалась бы
    от «сырого» значения, она молча отменила бы эффект первой — в списке
    осталось бы «ЖК   На Некрасова  » вместо «ЖК На Некрасова».
    """
    collected, offset = [], 0
    with connect() as c:
        while True:
            page = stand_data.fetch(db, table, q=q, filters=filters or (), ids=ids,
                                    sort=sort, order=order, offset=offset,
                                    limit=stand_data.MAX_PAGE)
            rows = page["rows"]
            if not collected:
                collected_meta = page
            ids_page = [r.get(page["id_field"]) for r in rows]
            layers = [("studio", studio_overlay(table, ids_page)),
                      ("stand", local_overlay(c, table, ids_page))]
            apply_overlay(rows, page["id_field"], *layers)
            collected += rows
            offset += len(rows)
            if offset >= page["total"] or len(collected) > MAX_BATCH or not rows:
                break
    return collected, collected_meta


def preview(db: str, table: str, field: str, rule: str, params=None,
            ids=None, q=None, filters=None, sort=None, order="asc") -> dict:
    """Что изменится, если применить правило к выборке. Ничего не пишет."""
    params = params or {}
    cols = stand_data.columns(db, table)
    known = {c["name"] for c in cols}
    if field not in known:
        raise stand_data.UnknownTable(f"поля «{field}» нет в таблице «{table}»")
    if rule not in RULES:
        raise ValueError(f"неизвестное правило «{rule}»")
    id_field = stand_data.id_field(cols)
    name_field = stand_data.name_field(cols, id_field)
    rows, _meta = _selection(db, table, ids=ids, q=q, filters=filters,
                             sort=sort, order=order)
    changes, unchanged, overflow = [], 0, 0
    for row in rows:
        old = row.get(field)
        new = apply_rule(rule, old, params)
        if new is None:
            unchanged += 1
            continue
        if len(changes) < MAX_BATCH:
            changes.append({"record_id": str(row.get(id_field)),
                            "name": _to_text(row.get(name_field)),
                            "old": _to_text(old), "new": new})
        else:
            overflow += 1
    return {"db": db, "table": table, "field": field, "rule": rule,
            "params": params, "changes": changes, "changed": len(changes),
            "unchanged": unchanged, "overflow": overflow,
            "scanned": len(rows), "limit": MAX_BATCH,
            "too_big": bool(overflow) or len(rows) > MAX_BATCH}


def apply(db: str, table: str, field: str, rule: str, params=None,
          ids=None, q=None, filters=None, sort=None, order="asc",
          author: str = "stand", note: str = "", conn=None) -> dict:
    """Применяет правило к выборке и записывает всё одним пакетом."""
    result = preview(db, table, field, rule, params=params, ids=ids, q=q,
                     filters=filters, sort=sort, order=order)
    if result["too_big"]:
        raise ValueError(
            f"слишком большая пачка: в выборке больше {MAX_BATCH} строк "
            f"(просканировано {result['scanned']}), потолок — {MAX_BATCH}. "
            f"Сузьте выборку фильтром или ищите по названию.")
    if not result["changes"]:
        return {"batch": None, "n": 0, **{k: result[k] for k in
                                          ("unchanged", "scanned")}}
    ts = _now()
    selection = json.dumps({"ids": list(ids) if ids else None, "q": q,
                            "filters": list(filters or ())}, ensure_ascii=False)
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        cur = c.execute(
            "INSERT INTO batches (ts, db, source, field, rule, params, selection,"
            " n, author, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (ts, db, table, field, rule, json.dumps(params or {}, ensure_ascii=False,
                                                    default=str),
             selection, len(result["changes"]), author or "stand", note or ""))
        batch = cur.lastrowid
        c.executemany(
            "UPDATE sedits SET active = 0 WHERE source=? AND record_id=? "
            "AND field=? AND active=1",
            [(table, ch["record_id"], field) for ch in result["changes"]])
        c.executemany(
            "INSERT INTO sedits (batch, source, record_id, field, old_value,"
            " new_value, ts, active) VALUES (?,?,?,?,?,?,?,1)",
            [(batch, table, ch["record_id"], field, ch["old"], ch["new"], ts)
             for ch in result["changes"]])
        c.commit()
    return {"batch": batch, "n": len(result["changes"]), "ts": ts,
            "unchanged": result["unchanged"], "scanned": result["scanned"]}


def batches(conn=None, db: str = None, table: str = None, limit: int = 50) -> list:
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        where, params = ["1=1"], []
        if db:
            where.append("db = ?"); params.append(db)
        if table:
            where.append("source = ?"); params.append(table)
        rows = c.execute(
            f"SELECT * FROM batches WHERE {' AND '.join(where)} "
            f"ORDER BY id DESC LIMIT ?", params + [max(1, min(int(limit), 500))])
        return [dict(r) for r in rows]


def batch_changes(conn, batch_id: int, limit: int = 200) -> list:
    rows = conn.execute(
        "SELECT record_id, field, old_value, new_value, active FROM sedits "
        "WHERE batch=? ORDER BY id LIMIT ?", (int(batch_id), limit))
    return [dict(r) for r in rows]


def revert(batch_id: int) -> dict:
    """Гасит пакет целиком: правки становятся неактивными, строки возвращаются
    к тому, что лежит в собранной базе (и к слою студии)."""
    with connect() as c:
        row = c.execute("SELECT * FROM batches WHERE id=?", (int(batch_id),)).fetchone()
        if row is None:
            raise ValueError(f"пакета {batch_id} нет")
        if row["pushed_ts"]:
            raise ValueError("пакет уже перенесён в студию — откатывать его "
                             "нужно там, иначе правки разъедутся")
        n = c.execute("UPDATE sedits SET active=0 WHERE batch=?",
                      (int(batch_id),)).rowcount
        c.execute("UPDATE batches SET reverted=1 WHERE id=?", (int(batch_id),))
    return {"batch": int(batch_id), "reverted": n}


def push(batch_id: int, author: str = "stand") -> dict:
    """Явный перенос пакета в общий слой правок студии.

    Пишем тем же `set_edits_bulk`, которым пользуется сама студия, — формат
    (`source` = таблица, `record_id` = значение id-столбца) и правило
    «прошлая правка того же поля гасится» остаются совместимыми. Стенд после
    переноса помечает пакет: повторный push того же пакета не плодит дублей.
    """
    with connect() as c:
        row = c.execute("SELECT * FROM batches WHERE id=?", (int(batch_id),)).fetchone()
        if row is None:
            raise ValueError(f"пакета {batch_id} нет")
        if row["pushed_ts"]:
            return {"batch": int(batch_id), "pushed": 0,
                    "reason": "пакет уже перенесён"}
        pairs = [(r["record_id"], r["old_value"], r["new_value"]) for r in c.execute(
            "SELECT record_id, old_value, new_value FROM sedits "
            "WHERE batch=? AND active=1 ORDER BY id", (int(batch_id),))]
        if not pairs:
            return {"batch": int(batch_id), "pushed": 0,
                    "reason": "в пакете нет активных правок"}
        note = f"стенд, пакет #{batch_id}: {row['rule']} → {row['field']}"
        studio_db = Path(paths.STUDIO_DB)
        if not studio_db.exists():
            # «В студию» — единственное место, где стенд создаёт файл студии:
            # до нажатия кнопки мы его даже не открываем. Схема — та же, что
            # у самой студии, чтобы приложение увидело обычный слой правок.
            studio_store.init(studio_db)
        n = studio_store.set_edits_bulk(studio_db, row["source"],
                                        row["field"], pairs,
                                        author=author or "stand", note=note)
        c.execute("UPDATE batches SET pushed_ts=? WHERE id=?", (_now(), int(batch_id)))
    logging.info("stand: пакет #%s перенесён в студию (%s правок)", batch_id, n)
    return {"batch": int(batch_id), "pushed": n}


def stats(conn=None) -> dict:
    own = conn is None
    ctx = connect() if own else contextlib.nullcontext(conn)
    with ctx as c:
        return {
            "batches": c.execute("SELECT COUNT(*) FROM batches").fetchone()[0],
            "edits": c.execute("SELECT COUNT(*) FROM sedits WHERE active=1").fetchone()[0],
            "pushed": c.execute(
                "SELECT COUNT(*) FROM batches WHERE pushed_ts IS NOT NULL").fetchone()[0],
        }
