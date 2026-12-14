"""stand_import — загрузка файлов на стенд и выгрузка выборки.

Почему импорт — это своя таблица, а не «влить в apartments»
-----------------------------------------------------------
Собранные базы стенд не меняет в принципе (они открыты `mode=ro`, см.
`stand_data`), да и сборщик пересоздаёт свои таблицы при каждом запуске.
Поэтому загруженный человеком файл живёт в `imports`/`import_rows`: он
переживёт любой сбор, его можно посмотреть, выгрузить обратно или удалить,
и он никогда не подмешивается в данные незаметно.

Второе назначение того же кода — `mapping_from_text()`: из двухколоночного
файла «старое;новое» собирается справочник для правила `map` в массовых
правках. Так «загрузка» и «массовые изменения» соединяются в один рабочий
цикл: выгрузили столбец, поправили в Excel, загрузили обратно как справочник.
"""
from __future__ import annotations

import base64
import csv
import io
import json
import re
import sqlite3
from datetime import datetime

from redcat.stand import stand_data, stand_overlay, stand_sources

MAX_IMPORT_ROWS = 200_000
EXPORT_LIMIT = 20_000          # потолок разового экспорта: 20 000 строк
PREVIEW_ROWS = 20

# Метка фильтра в имени файла. Оставляет только латиницу, цифры, `+` и `._-`:
# имя уходит в заголовок `Content-Disposition`, а заголовки HTTP кодируются
# latin-1 — кириллическая подпись региона уронила бы выгрузку на 500.
# `+` нужен как разделитель: несколько флагов «чего нет» без него склеивались
# в одно слово (`price`+`description` → `pricedescription`) и имя переставаало
# читаться.
_TAG_BAD = re.compile(r"[^A-Za-z0-9._\-+]+")

# Кириллические имена виртуальных колонок не переживают latin-1 в заголовке
# и вычищались бы целиком: файл с `_источник` и `_источник_url` получал имя
# `_f-url_`, будто выгрузили один непонятный столбец. Даём им ASCII-метки.
_TAG_ALIASES = {
    "_источник": "source",
    "_источник_url": "source-url",
    "_источник_тип": "source-kind",
    "_источник_хост": "source-host",
}


def _safe_tag(raw) -> str:
    raw = str(raw or "")
    if raw in _TAG_ALIASES:
        return _TAG_ALIASES[raw]
    return _TAG_BAD.sub("", raw).strip("._-")[:60]


def pick_fields(fields, names) -> list:
    """Запрошенные колонки → ровно они, в заданном порядке и без повторов.

    Пустой запрос — все колонки (так выгружали до выбора полей). Неизвестное
    имя — ошибка, а не «молча выгрузим всё»: человек отметил 3 поля, получил 62
    и поверил файлу — это ровно тот обман, который стенд обещал не допускать.
    """
    if isinstance(fields, str):
        fields = [f.strip() for f in fields.split(",") if f.strip()]
    wanted, seen, missing = [], set(), []
    for f in fields or ():
        f = str(f)
        if f in seen:
            continue
        if f not in names:
            missing.append(f)
            continue
        seen.add(f)
        wanted.append(f)
    if missing:
        raise ValueError("в таблице нет таких полей: " + ", ".join(missing) +
                         " — выберите колонки из списка")
    if fields and not wanted:
        raise ValueError("не выбрано ни одного поля выгрузки")
    return wanted or list(names)


def _fields_tag(chosen, names) -> str:
    """Метка выбранных колонок: `f-` + первые три имени + «сколько ещё».

    Полный набор колонок метки не получает — имя файла остаётся таким, как было
    до выбора полей. Длинное имя колонки здесь обрезается: в имени файла это
    подсказка «какой это файл», а не данные.
    """
    if len(chosen) >= len(names) and set(chosen) >= set(names):
        return ""
    shown = "+".join(s for s in (_safe_tag(n)[:20] for n in chosen[:3]) if s)
    rest = max(0, len(chosen) - 3)
    return "f-" + shown + (f"+{rest}more" if rest else "")


def _sniff_dialect(sample: str):
    """Чем разделён файл. Русские выгрузки из Excel — почти всегда с `;`."""
    for delim in (";", "\t", ","):
        if delim in sample:
            class _D(csv.Dialect):
                delimiter = delim
                quotechar = '"'
                doublequote = True
                skipinitialspace = False
                lineterminator = "\r\n"
                quoting = csv.QUOTE_MINIMAL
            return _D()
    return csv.excel


def decode_text(text: str):
    """Текст CSV → (колонки, строки-словари, сколько строк отброшено).

    Первая строка считается заголовком. Строки с другим числом колонок не
    роняют импорт и не теряются молча: они считаются «битыми», их число
    возвращается в отчёте.
    """
    text = text.lstrip("\ufeff")
    sample = text[:4000]
    dialect = _sniff_dialect(sample)
    reader = csv.reader(io.StringIO(text), dialect)
    rows = [r for r in reader if any(str(c).strip() for c in r)]
    if not rows:
        return [], [], 0
    cols = [str(c).strip() or f"столбец_{i + 1}"
            for i, c in enumerate(rows[0])]
    out, bad = [], 0
    for raw in rows[1:]:
        if len(raw) != len(cols):
            bad += 1
            raw = (raw + [""] * len(cols))[:len(cols)]
        out.append({cols[i]: raw[i].strip() for i in range(len(cols))})
        if len(out) >= MAX_IMPORT_ROWS:
            break
    return cols, out, bad


def decode_bytes(data: bytes, filename: str = ""):
    """Байты файла → те же (колонки, строки, битые). XLSX и обычный текст."""
    if filename.lower().endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
        return decode_xlsx(data)
    for enc in ("utf-8-sig", "cp1251", "utf-8"):
        try:
            return decode_text(data.decode(enc))
        except UnicodeDecodeError:
            continue
    return decode_text(data.decode("utf-8", errors="replace"))


def decode_xlsx(data: bytes):
    from openpyxl import load_workbook          # есть в окружении проекта
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    sheet = book.active
    rows_iter = sheet.iter_rows(values_only=True)
    header = next(rows_iter, None) or ()
    cols = [str(c).strip() or f"столбец_{i + 1}"
            for i, c in enumerate(header)]
    out, bad = [], 0
    for raw in rows_iter:
        if raw is None or not any(str(v).strip() for v in raw if v is not None):
            continue
        if len(raw) != len(cols):
            bad += 1
            raw = (tuple(raw) + ("",) * len(cols))[:len(cols)]
        out.append({cols[i]: ("" if raw[i] is None else str(raw[i]).strip())
                    for i in range(len(cols))})
        if len(out) >= MAX_IMPORT_ROWS:
            break
    book.close()
    return cols, out, bad


def decode_base64(filename: str, data_b64: str):
    return decode_bytes(base64.b64decode(data_b64), filename)


# ──────────────────────────────────────────────────────────────
#  ХРАНИЛИЩЕ ИМПОРТОВ
# ──────────────────────────────────────────────────────────────
def store(conn: sqlite3.Connection, name: str, filename: str, cols, rows,
          note: str = "", bad: int = 0) -> dict:
    """Кладёт разбор файла в стенд. `bad` — строки с другим числом колонок:
    их не выбрасываем молча, количество видно и в списке загрузок."""
    ts = datetime.now().isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO imports (name, filename, note, ts, cols, n_rows, n_bad)"
        " VALUES (?,?,?,?,?,?,?)",
        (name or (filename or "импорт"), filename or "", note or "", ts,
         json.dumps(cols, ensure_ascii=False), len(rows), int(bad or 0)))
    imp_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO import_rows (import_id, pos, payload) VALUES (?,?,?)",
        [(imp_id, i, json.dumps(r, ensure_ascii=False)) for i, r in enumerate(rows)])
    conn.commit()
    return {"id": imp_id, "name": name, "rows": len(rows), "cols": cols,
            "bad": int(bad or 0), "ts": ts}


def listing(conn: sqlite3.Connection) -> list:
    rows = conn.execute(
        "SELECT id, name, filename, note, ts, cols, n_rows, n_bad FROM imports "
        "ORDER BY id DESC LIMIT 200")
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["cols"] = json.loads(d.get("cols") or "[]")
        except ValueError:
            d["cols"] = []
        out.append(d)
    return out


def rows_of(conn: sqlite3.Connection, import_id: int, offset: int = 0,
            limit: int = 100) -> dict:
    limit = max(1, min(int(limit or 100), stand_data.MAX_PAGE))
    head = conn.execute("SELECT * FROM imports WHERE id=?", (int(import_id),)).fetchone()
    if head is None:
        raise ValueError(f"импорта {import_id} нет")
    total = conn.execute(
        "SELECT COUNT(*) FROM import_rows WHERE import_id=?",
        (int(import_id),)).fetchone()[0]
    rows = []
    for r in conn.execute(
            "SELECT pos, payload FROM import_rows WHERE import_id=? "
            "ORDER BY pos LIMIT ? OFFSET ?", (int(import_id), limit, max(0, offset))):
        try:
            rows.append(json.loads(r["payload"]))
        except ValueError:
            rows.append({})
    return {"import": dict(head), "total": total, "rows": rows,
            "offset": offset, "limit": limit}


def drop(conn: sqlite3.Connection, import_id: int) -> dict:
    conn.execute("DELETE FROM import_rows WHERE import_id=?", (int(import_id),))
    n = conn.execute("DELETE FROM imports WHERE id=?", (int(import_id),)).rowcount
    conn.commit()
    return {"dropped": int(n > 0), "id": int(import_id)}


def mapping_from_text(text: str) -> tuple:
    """Двухколоночный файл → справочник {старое: новое} для правила `map`.

    Заголовки, если они похожи на заголовки («старое», «новое», «name»…),
    отбрасываются: иначе первая пара правок молча изуродует первое значение.
    Пустые правые колонки не попадают в справочник — «заменить на пустоту»
    это другое правило (`clear`), и по файлу его угадывать нельзя.
    """
    cols, rows, bad = decode_text(text)
    if not rows:
        return {}, 0
    pairs = []
    for r in rows:
        values = [v for v in r.values()]
        if len(values) < 2:
            bad += 1
            continue
        old, new = str(values[0]).strip(), str(values[1]).strip()
        pairs.append((old, new))
    header_words = {"старое", "старое значение", "old", "новое", "новое значение",
                    "new", "name", "название", "наименование", "значение", "замена"}
    if pairs and pairs[0][0].strip().casefold() in header_words:
        pairs = pairs[1:]
    mapping, skipped = {}, 0
    for old, new in pairs:
        if not old:
            skipped += 1
            continue
        if new == "":
            skipped += 1
            continue
        mapping[old] = new
    return mapping, skipped


# ──────────────────────────────────────────────────────────────
#  ВЫГРУЗКА
# ──────────────────────────────────────────────────────────────
def export_csv(db: str, table: str, fields=None, ids=None, q=None,
               filters=None, sort=None, order="asc", limit: int = EXPORT_LIMIT,
               with_meta: bool = True, tag: str = "") -> tuple:
    """Текущее состояние выборки с наложенными правками → (имя файла, текст).

    `fields` — выбранные колонки (см. `pick_fields`): без них уходят все колонки
    таблицы, с ними — ровно отмеченные, в заданном порядке. К колонкам ЖК
    добавляются виртуальные поля источника (`stand_sources`): без них «откуда
    данные» пришлось бы искать глазами в другой таблице после выгрузки.

    `ids` — уже посчитанный список идентификаторов под фильтрами (см.
    `stand_catalog.showcase_scope`); пустой список даёт файл с одной шапкой, а
    не «всю таблицу» — молча выгрузить всё вместо выбранного было бы обманом.

    `tag` — по каким фильтрам выгрузили; попадает в имя файла, чтобы два файла
    из одного вечера («вся база» и «Крым без цен») не лежали в загрузках
    под одним именем. Метка выбранных колонок добавляется к ней сама.

    BOM и `\\r\\n` — чтобы файл открывался в русском Excel без танцев: без BOM
    Excel читает UTF-8 как cp1251 и показывает кракозябры.
    """
    cols = stand_data.columns(db, table)
    source_cols = stand_sources.virtual_fields(db, table)
    names = [c["name"] for c in cols] + [c["name"] for c in source_cols]
    chosen = pick_fields(fields, names)
    id_field = stand_data.id_field(cols)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    head = chosen + (["_изменено", "_было"] if with_meta else [])
    writer.writerow(head)
    written = 0
    offset = 0
    while written < max(1, int(limit)):
        page = stand_data.fetch(db, table, q=q, filters=filters or (), ids=ids,
                                sort=sort, order=order, offset=offset,
                                limit=min(stand_data.MAX_PAGE, limit - written))
        rows = page["rows"]
        if not rows:
            break
        # До правок: связь с отчётом держится на id из сборки.
        if source_cols:
            stand_sources.attach(db, table, rows, id_field)
        ids_page = [r.get(id_field) for r in rows]
        layers = [("studio", stand_overlay.studio_overlay(table, ids_page)),
                  ("stand", _local_layer(table, ids_page))]
        stand_overlay.apply_overlay(rows, id_field, *layers)
        for row in rows:
            values = [row.get(f) for f in chosen]
            line = ["" if v is None else v for v in values]
            if with_meta:
                edited = row.get("_edited") or []
                line.append(";".join(edited))
                line.append(json.dumps({f: (row.get("_original") or {}).get(f)
                                        for f in edited}, ensure_ascii=False)
                            if edited else "")
            writer.writerow(line)
            written += 1
        offset += len(rows)
        if offset >= page["total"]:
            break
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    parts = [_safe_tag(tag), _fields_tag(chosen, names)]
    safe = "_".join(p for p in parts if p)
    return f"{table}{'_' + safe if safe else ''}_{stamp}.csv", "﻿" + buf.getvalue()


def _local_layer(table: str, ids) -> dict:
    with stand_overlay.connect() as c:
        return stand_overlay.local_overlay(c, table, ids)
