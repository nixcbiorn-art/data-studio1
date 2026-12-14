"""printable — печатный отчёт из нескольких сохранённых запросов.

Студия уже умеет считать SELECT и сохранять запросы. Не хватало того, что
делает результат полезным для другого человека: одной страницы А4, которую
можно распечатать, сохранить в PDF или приложить к письму, без кнопок,
скриптов и «откройте Studio, там табличка».

Три правила движка:

1. Текст запроса проходит через тот же guard, что и консоль, — и при
   сохранении отчёта, и при сборке. UPDATE в отчёт не попадёт никогда.
2. Секция, которая не собралась, остаётся в документе с причиной. Отчёт,
   где молча пропал район, опаснее отчёта с красной строкой.
3. HTML самодостаточен: ни скриптов, ни шрифтов из сети. Печатается так же,
   как выглядит на экране.
"""

from __future__ import annotations

import html as _html
import json
from datetime import datetime

from redcat.data import do_sql, saved_queries, studio_store as store

MAX_SECTIONS = 12                   # больше — это уже не «отчёт на страницу»
DEFAULT_LIMIT = 200
LIMIT_MIN, LIMIT_MAX = 1, 5000


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _esc(value) -> str:
    return _html.escape("" if value is None else str(value), quote=True)


def _plural(n: int, one: str, few: str, many: str) -> str:
    """Склонение на стороне документа: «13 строк» выглядит как опечатка в данных."""
    m10, m100 = abs(int(n)) % 10, abs(int(n)) % 100
    if m10 == 1 and m100 != 11:
        return one
    if 2 <= m10 <= 4 and not 12 <= m100 <= 14:
        return few
    return many


# ── состав отчёта ───────────────────────────────────────────────────────────
def clean_blocks(blocks) -> list:
    """Проверяет состав и приводит его к каноничному виду.

    Секция бывает двух видов: ссылка на сохранённый запрос (`query_id`) или
    свободный SELECT с указанной базой. Смешивать нельзя: без `db` непонятно,
    к чему обращаться через полчаса, когда вкладка уже закрыта.
    """
    if isinstance(blocks, str):
        try:
            blocks = json.loads(blocks)
        except ValueError:
            raise ValueError("состав отчёта испорчен — это не JSON-список")
    if isinstance(blocks, dict):
        blocks = [blocks]
    if not isinstance(blocks, list) or not blocks:
        raise ValueError("в отчёте нет ни одной секции — добавьте запрос")
    if len(blocks) > MAX_SECTIONS:
        raise ValueError(f"секций больше {MAX_SECTIONS} — страницу А4 "
                         f"такой отчёт уже не печатает")
    out = []
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError("секция отчёта — объект с query_id или sql")
        title = str(block.get("title") or "").strip()
        if block.get("query_id") not in (None, ""):
            try:
                qid = int(block["query_id"])
            except (TypeError, ValueError):
                raise ValueError("query_id секции должен быть числом")
            out.append({"query_id": qid, "title": title})
            continue
        sql = str(block.get("sql") or "").strip()
        if not sql:
            raise ValueError("у секции нет ни query_id, ни текста запроса")
        reason = do_sql.sql_reject_reason(sql)
        if reason:
            raise ValueError(reason)
        out.append({"db": str(block.get("db") or "redcat").strip(),
                    "sql": sql.rstrip(";").strip(), "title": title})
    return out


# ── хранение ────────────────────────────────────────────────────────────────
def save_report(db_path, report: dict) -> dict:
    """Создаёт или перезаписывает отчёт по имени (upsert)."""
    name = str(report.get("name") or "").strip()
    if not name:
        raise ValueError("Название отчёта не может быть пустым")
    blocks = clean_blocks(report.get("blocks"))
    payload = json.dumps(blocks, ensure_ascii=False)
    with store.connect(db_path) as conn:
        row = conn.execute("SELECT id FROM print_reports WHERE name = ?",
                           (name,)).fetchone()
        if row:
            conn.execute(
                "UPDATE print_reports SET title = ?, note = ?, blocks = ?,"
                " ts = ? WHERE id = ?",
                (str(report.get("title") or "").strip(),
                 str(report.get("note") or "").strip(), payload, _now(),
                 row["id"]))
            return {"id": int(row["id"]), "name": name, "created": False,
                    "sections": len(blocks)}
        cur = conn.execute(
            "INSERT INTO print_reports (name, title, note, blocks, ts)"
            " VALUES (?,?,?,?,?)",
            (name, str(report.get("title") or "").strip(),
             str(report.get("note") or "").strip(), payload, _now()))
        return {"id": int(cur.lastrowid), "name": name, "created": True,
                "sections": len(blocks)}


def list_reports(db_path) -> list:
    with store.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, name, title, note, blocks, ts FROM print_reports"
            " ORDER BY name").fetchall()
    out = []
    for r in rows:
        item = dict(r)
        try:
            item["blocks"] = json.loads(item.get("blocks") or "[]")
        except ValueError:
            # испорченный JSON показываем как есть: чинить молча нельзя,
            # но и список из-за одной записи терять нечего
            item["blocks"] = []
            item["blocks_error"] = "состав повреждён — пересохраните отчёт"
        item["sections"] = len(item["blocks"])
        out.append(item)
    return out


def get_report(db_path, report_id) -> dict | None:
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT id, name, title, note, blocks FROM print_reports"
            " WHERE id = ?", (int(report_id),)).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["blocks"] = json.loads(item.get("blocks") or "[]")
    return item


def delete_report(db_path, report_id) -> int:
    with store.connect(db_path) as conn:
        cur = conn.execute("DELETE FROM print_reports WHERE id = ?",
                           (int(report_id),))
        return cur.rowcount


def counts(db_path) -> dict:
    try:
        with store.connect(db_path) as conn:
            n = int(conn.execute(
                "SELECT COUNT(*) FROM print_reports").fetchone()[0])
        return {"reports": n}
    except Exception as e:                                    # noqa: BLE001
        return {"error": str(e), "reason_kind": "broken"}


# ── сборка ─────────────────────────────────────────────────────────────────
def build(db_path, blocks, resolve_db, title="", note="",
          limit: int = DEFAULT_LIMIT, moment=None) -> dict:
    """Считает секции и отдаёт готовый к печати документ.

    `resolve_db(db_id)` — право вызывающего выбирать, где live-база:
    в веб-слое это `web_data.resolve_sql_db`, в тестах — tmp-файл.
    """
    clean = clean_blocks(blocks)
    limit = max(LIMIT_MIN, min(LIMIT_MAX, int(limit or DEFAULT_LIMIT)))
    sections = []
    for block in clean:
        section = {"title": block["title"], "db": block.get("db") or "",
                   "sql": "", "columns": [], "rows": [],
                   "truncated": False, "limit": limit,
                   "error": None, "error_kind": None}
        try:
            sql = block.get("sql") or ""
            if "query_id" in block:
                query = saved_queries.get(db_path, block["query_id"])
                if query is None:
                    raise ValueError(
                        f"сохранённый запрос №{block['query_id']} не найден"
                        f" — его удалили, отчёт надо пересобрать")
                sql, section["db"] = query["sql"], query["db"]
                section["title"] = section["title"] or query["name"]
                section["query_id"] = int(block["query_id"])
            section["sql"] = sql
            if not section["title"]:
                section["title"] = "секция без названия"
            path = resolve_db(section["db"])
            got = do_sql.run_sql(path, sql, limit=limit)
            section["columns"] = got["columns"]
            section["rows"] = got["rows"]
            section["truncated"] = got["truncated"]
            section["limit"] = got["limit"]
        except (ValueError, do_sql.DataError) as e:
            # сообщение уже человеческое: guard и «базы нет» пишут по-русски
            section["error"], section["error_kind"] = str(e), "broken"
        except Exception as e:                                # noqa: BLE001
            section["error"] = f"{type(e).__name__}: {e}"
            section["error_kind"] = "broken"
        sections.append(section)
    failed = [s for s in sections if s["error"]]
    return {"ok": not failed, "title": (title or "").strip()
            or "Отчёт RedCat", "note": (note or "").strip(),
            "generated_at": (moment or datetime.now())
            .isoformat(timespec="seconds"),
            "sections": sections,
            "counts": {"sections": len(sections),
                       "rows": sum(len(s["rows"]) for s in sections),
                       "failed": len(failed)}}


# ── страница ────────────────────────────────────────────────────────────────
CSS = """
@page { size: A4 portrait; margin: 14mm 12mm; }
body { font: 12.5px/1.45 -apple-system, "Segoe UI", Roboto, sans-serif;
       color: #14181f; background: #fff; margin: 20px; }
h1 { font-size: 19px; margin: 0 0 2px; }
h2 { font-size: 13.5px; margin: 0 0 6px; }
.meta { color: #5b6472; font-size: 11px; margin: 0 0 10px; }
section { break-inside: avoid; page-break-inside: avoid; margin: 0 0 16px;
          padding-bottom: 6px; border-bottom: 1px solid #e6e9ef; }
table { width: 100%; border-collapse: collapse; font-size: 11px; }
th, td { border: 1px solid #d6dae2; padding: 3px 6px; text-align: left;
         vertical-align: top; }
th { background: #f1f4f9; font-weight: 600; }
tbody tr:nth-child(even) td { background: #fafbfd; }
.num { font-variant-numeric: tabular-nums; }
.err { color: #96173a; border: 1px dashed #cf8ea1; border-radius: 6px;
       padding: 7px 9px; font-size: 11.5px; }
.sql { font-family: ui-monospace, Consolas, monospace; font-size: 10px;
       color: #5b6472; white-space: pre-wrap; margin-top: 5px; }
.hint { font-size: 10.5px; color: #5b6472; }
footer { color: #5b6472; font-size: 10.5px; margin-top: 14px; }
@media print { .noprint { display: none; } body { margin: 0; } }
"""


def _table(section) -> str:
    rows = section["rows"]
    if not rows:
        return '<div class="hint">запрос выполнен, строк нет</div>'
    cols = section["columns"] or list(rows[0].keys())
    head = "".join(f"<th>{_esc(c)}</th>" for c in cols)
    body = "".join(
        "<tr>" + "".join(f'<td class="num">{_esc(r.get(c))}</td>'
                         for c in cols) + "</tr>"
        for r in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def to_html(payload: dict) -> str:
    """Самодостраничный HTML: печать, PDF, письмо — без сервера и без JS."""
    parts = []
    for section in payload["sections"]:
        head = f'<h2>{_esc(section["title"])}</h2>'
        if section["error"]:
            body = (f'<div class="err">Секция не выполнена: '
                    f'{_esc(section["error"])}</div>')
        else:
            note = (f'{len(section["rows"])} '
                    f'{_plural(len(section["rows"]), "строка", "строки", "строк")}')
            if section["truncated"]:
                note += f' · обрезано лимитом {section["limit"]}'
            body = (f'<div class="hint">{_esc(section["db"] or "—")} · '
                    f'{note}</div>' + _table(section))
        sql = (f'<div class="sql">{_esc(section["sql"])}</div>'
               if section["sql"] else "")
        parts.append(f"<section>{head}{body}{sql}</section>")
    counts = payload["counts"]
    secs = counts["sections"]
    rows = counts["rows"]
    subtitle = (f'{_esc(payload["note"])} · ' if payload["note"] else "") + (
        f'сформирован {_esc(payload["generated_at"].replace("T", " "))} · '
        f'{secs} {_plural(secs, "секция", "секции", "секций")}, '
        f'{rows} {_plural(rows, "строка", "строки", "строк")}' +
        (f', не выполнено {counts["failed"]}' if counts["failed"] else ""))
    return ("<!doctype html>\n<html lang=\"ru\">\n<head>\n<meta charset=\"utf-8\">\n"
            f"<title>{_esc(payload['title'])}</title>\n<style>{CSS}</style>\n"
            "</head>\n<body>\n"
            f"<h1>{_esc(payload['title'])}</h1>\n"
            f'<div class="meta">{subtitle}</div>\n'
            + "\n".join(parts) +
            '\n<footer class="noprint">Печатать через Ctrl + P: поля А4'
            ' и перенос секций уже заданы стилем.</footer>\n</body>\n</html>\n')
