"""
ПРАВИЛА ОПОВЕЩЕНИЙ
==================
Студия показывала проблему только тогда, когда человек сам открывал
нужный раздел. Правила переворачивают это: «сообщите, если X». Считаем
число строк, заполненность поля, агрегат по полю, давность таблицы или
одно число из SQL-запроса — и сравниваем с порогом.

Пять видов правила
------------------
`rows`   — сколько строк в таблице (пропал сбор, уехало полтаблицы);
`filled` — заполненность поля в % (например: price стал пустым);
`value`  — min/max/sum/avg/count/distinct по полю;
`stale`  — сколько суток файл базы не менялся (воркер умер);
`sql`    — произвольный read-only запрос, одна ячейка с числом.

Честность состояний
------------------
`empty` — считать нечего: нет файла базы или нет таблицы. Это «ещё не
собрано», а не «сломалось».
`broken` — правило не может посчитать то, что должно: нет колонки, в
ячейке не число, база не открывается. Так же, как в остальной студии,
сбой не прячется под «всё хорошо» и не прикидывается пустотой: правило,
которое упало, никогда не сработает — и это надо видеть.

Вид `sql` — исключение из правила про «нет таблицы»: текст набрал человек,
и битая ссылка на таблицу здесь означает битое правило, а не пустые данные.

Границы
-------
* Хранение — только studio.db; собранные базы открываются строго mode=ro.
* SQL правила проходят той же guard-проверкой, что и выполнение в консоли
  (`do_sql.sql_reject_reason`): сохранить нельзя то, что нельзя выполнить.
* Идентификаторы таблиц и полей подставляются в запрос только через `_q()`
  — двойные кавычки с удвоением внутренних, так что «поле»;DROP» остаётся
  именем поля, а не началом новой команды.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from redcat.data import do_sql
from redcat.data.do_core import register_percentiles
from redcat.data import studio_store as store

KINDS = {
    "rows": "число строк в таблице",
    "filled": "заполненность поля, %",
    "value": "агрегат по полю",
    "stale": "сколько суток базу не обновляли",
    "sql": "одно число из SQL-запроса",
}
AGGS = ("min", "max", "sum", "avg", "count", "distinct",
        "median", "p25", "p75")
AGG_LABELS = {"min": "минимум", "max": "максимум", "sum": "сумма",
              "avg": "среднее", "count": "непустых значений",
              "distinct": "разных значений", "median": "медиана",
              "p25": "нижний квартиль (25%)",
              "p75": "верхний квартиль (75%)"}
# Медиана и квартили взяты не из воздуха: аналитика считает их уже давно, а
# правило по среднему шумит на любом выбросе. Список держится вровень со
# списком `alert_plan` — за этим стоит отдельный тест.
AGG_EXPR = {"min": "MIN", "max": "MAX", "sum": "SUM", "avg": "AVG",
            "count": "COUNT", "median": "MEDIAN", "p25": "PCT25",
            "p75": "PCT75"}
OPS = {"lt": "меньше", "lte": "не больше", "gt": "больше",
       "gte": "не меньше", "eq": "равно", "ne": "не равно"}
STATES = ("ok", "fired", "empty", "broken")

RULE_COLUMNS = ("id, name, kind, source, field, agg, op, value, unit, cron,"
                " sql, interval_minutes, channels, enabled, note, ts,"
                " last_run, last_state, last_value, last_text, fires")

_EDITABLE = ("name", "kind", "source", "field", "agg", "op", "value", "unit",
             "cron", "sql", "interval_minutes", "channels", "enabled", "note")


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _q(name: str) -> str:
    """Имя таблицы/колонки в двойных кавычках: кавычка внутри удваивается."""
    return '"' + str(name or "").replace('"', '""') + '"'


def _is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _fmt(value) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    if num == int(num):
        return str(int(num))
    return f"{num:.2f}".rstrip("0").rstrip(".")


# ── хранение правил ─────────────────────────────────────────────────────────
def validate_rule(rule: dict) -> str | None:
    """Причина, по которой правило нельзя сохранить. None — годно."""
    if not (rule.get("name") or "").strip():
        return "Название правила не может быть пустым"
    kind = (rule.get("kind") or "").strip()
    if kind not in KINDS:
        return f"Неизвестный вид правила: «{kind or '—'}». " \
               f"Бывает: {', '.join(KINDS)}"
    op = (rule.get("op") or "lt").strip()
    if op not in OPS:
        return f"Неизвестный знак сравнения: «{op}». " \
               f"Бывает: {', '.join(OPS)}"
    try:
        float(rule.get("value"))
    except (TypeError, ValueError):
        return "Порог должен быть числом"
    if kind == "sql":
        text = (rule.get("sql") or "").strip()
        if not text:
            return "Правило вида «SQL» без текста запроса"
        reason = do_sql.sql_reject_reason(text)
        if reason:
            return reason
        return None
    if not (rule.get("source") or "").strip():
        return f"Вид «{KINDS[kind]}» требует таблицу"
    if kind in ("filled", "value") and not (rule.get("field") or "").strip():
        return "Нужно указать поле"
    if kind == "value" and rule.get("agg") not in AGGS:
        return f"Неизвестная агрегатная функция: «{rule.get('agg') or '—'}»." \
               f" Бывает: {', '.join(AGGS)}"
    cron = (rule.get("cron") or "").strip()
    if cron:
        from redcat.collection import cron_spec
        reason = cron_spec.validate(cron)
        if reason:
            return f"Расписание проверки: {reason}"
    return None


def save_rule(db_path, rule: dict) -> dict:
    """Создаёт или перезаписывает правило по имени (upsert).

    Имя уникально, потому что оно же попадает в Telegram-сообщение: по нему
    человек понимает, какое именно правило заговорило.
    """
    reason = validate_rule(rule)
    if reason:
        raise ValueError(reason)
    clean = str(rule["name"]).strip()
    kind = rule["kind"]
    # Флага нет — правило живое: его сохраняют, чтобы оно работало, а
    # планировщик (`list_rules(only_enabled=True)`) спящие не видит.
    # Выключают явно: 0 / False / "false" / "off".
    off = {"0", "false", "no", "off", ""}
    flag = rule.get("enabled")
    flag = True if flag is None else flag
    payload = {
        "kind": kind,
        "source": (rule.get("source") or "").strip(),
        "field": (rule.get("field") or "").strip(),
        "agg": (rule.get("agg") or "").strip(),
        "op": (rule.get("op") or "lt").strip(),
        "value": float(rule.get("value")),
        "unit": (rule.get("unit") or "").strip(),
        "cron": " ".join((rule.get("cron") or "").split()),
        "sql": (rule.get("sql") or "").strip(),
        "interval_minutes": max(5, min(1440 * 7,
                                       int(rule.get("interval_minutes") or 60))),
        "channels": (rule.get("channels") or "stream").strip() or "stream",
        "enabled": 0 if str(flag).strip().lower() in off else 1,
        "note": (rule.get("note") or "").strip(),
    }
    with store.connect(db_path) as conn:
        row = conn.execute("SELECT id FROM alert_rules WHERE name = ?",
                           (clean,)).fetchone()
        if row:
            sets = ", ".join(f"{_q(key)} = ?" for key in payload)
            conn.execute(f"UPDATE alert_rules SET {sets} WHERE id = ?",
                         tuple(payload.values()) + (row["id"],))
            rid = int(row["id"])
            created = False
        else:
            names = ["name"] + list(payload) + ["ts"]
            marks = ", ".join("?" for _ in names)
            cur = conn.execute(
                f"INSERT INTO alert_rules ({', '.join(names)})"
                f" VALUES ({marks})",
                tuple([clean] + list(payload.values()) + [_now()]))
            rid = int(cur.lastrowid)
            created = True
        conn.commit()
    return {"id": rid, "name": clean, "created": created}


def get_rule(db_path, rule_id) -> dict | None:
    with store.connect(db_path) as conn:
        row = conn.execute(
            f"SELECT {RULE_COLUMNS} FROM alert_rules WHERE id = ?",
            (int(rule_id),)).fetchone()
        return dict(row) if row else None


def list_rules(db_path, only_enabled=False) -> list:
    sql = f"SELECT {RULE_COLUMNS} FROM alert_rules"
    if only_enabled:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY name COLLATE NOCASE"
    with store.connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql)]


def delete_rule(db_path, rule_id) -> int:
    """Уходит правило и его журнал: без записей событий висящих в пустоту."""
    with store.connect(db_path) as conn:
        conn.execute("DELETE FROM alert_events WHERE rule_id = ?",
                     (int(rule_id),))
        cur = conn.execute("DELETE FROM alert_rules WHERE id = ?",
                           (int(rule_id),))
        conn.commit()
        return cur.rowcount


def counts(db_path) -> dict:
    with store.connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END)"
            " AS on_ FROM alert_rules").fetchone()
        return {"rules": int(row["n"] or 0), "enabled": int(row["on_"] or 0)}


# ── журнал ──────────────────────────────────────────────────────────────────
def set_run(db_path, rule_id, result: dict, delivered=None) -> None:
    """Пишет итог проверки: состояние в правило и строку в журнал.

    Счётчик `fires` растёт только при настоящем срабатывании: «правило
    сработало 40 раз» и «правило 40 раз упало» — разные разговоры.
    """
    state = (result or {}).get("state") or "broken"
    if state not in STATES:
        raise ValueError(f"неизвестное состояние правила: {state}")
    value = (result or {}).get("value")
    with store.connect(db_path) as conn:
        row = conn.execute("SELECT id, fires FROM alert_rules WHERE id = ?",
                           (int(rule_id),)).fetchone()
        if row is None:
            raise ValueError("Правило не найдено")
        fires = int(row["fires"] or 0) + (1 if state == "fired" else 0)
        conn.execute(
            "UPDATE alert_rules SET last_run = ?, last_state = ?,"
            " last_value = ?, last_text = ?, fires = ? WHERE id = ?",
            (_now(), state,
             None if value is None else _fmt(value),
             (result or {}).get("text") or "", fires, int(row["id"])))
        conn.execute(
            "INSERT INTO alert_events (rule_id, ts, state, value, message,"
            " delivered) VALUES (?,?,?,?,?,?)",
            (int(rule_id), _now(), state,
             None if value is None else _fmt(value),
             (result or {}).get("text") or "", delivered or ""))
        conn.commit()


def list_events(db_path, limit: int = 200, rule_id=None,
                only_fired=False) -> list:
    sql = ("SELECT e.id, e.rule_id, e.ts, e.state, e.value, e.message,"
           " e.delivered, r.name AS rule_name, r.kind AS kind"
           " FROM alert_events e LEFT JOIN alert_rules r ON r.id = e.rule_id"
           " WHERE 1=1")
    args: list = []
    if rule_id is not None:
        sql += " AND e.rule_id = ?"
        args.append(int(rule_id))
    if only_fired:
        sql += " AND e.state = 'fired'"
    sql += " ORDER BY e.id DESC LIMIT ?"
    args.append(max(1, min(int(limit or 200), 2000)))
    with store.connect(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, args)]


# ── измерение ───────────────────────────────────────────────────────────────
def _broken(reason: str, subject: str = "") -> dict:
    return {"state": "broken", "value": None, "unit": "",
            "subject": subject, "reason": reason}


def _empty(reason: str, subject: str = "") -> dict:
    return {"state": "empty", "value": None, "unit": "",
            "subject": subject, "reason": reason}


def _open_ro(db_path, subject: str = ""):
    path = Path(str(db_path))
    if not path.exists():
        return None, _empty(f"файл базы не найден: {path.name}")
    try:
        conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        # медиана и квартили — не встроенные функции SQLite: без них правило
        # «медианная цена» превращалось бы в «no such function: MEDIAN»
        register_percentiles(conn)
    except sqlite3.Error as e:
        return None, _broken(f"база не открылась: {type(e).__name__}: {e}",
                             subject)
    return conn, None


def _classify_sql_error(error, subject: str) -> dict:
    text = str(error or "")
    low = text.lower()
    if "no such table" in low:
        return _empty(f"нет таблицы «{subject}»", subject)
    if "no such column" in low:
        return _broken(f"в таблице нет поля «{subject}» — сбор изменился?",
                       subject)
    return _broken(f"{type(error).__name__}: {text}", subject)


def measure(rule: dict, db_path, now=None) -> dict:
    """Считает величину, за которой следит правило. Никогда не бросает."""
    kind = (rule.get("kind") or "").strip()
    source = str(rule.get("source") or "").strip()
    field = str(rule.get("field") or "").strip()
    if kind == "sql":
        return _measure_sql(rule, db_path)
    if kind == "stale":
        return _measure_stale(rule, db_path, source, now=now)
    if not source:
        return _broken("правило без таблицы")
    if kind in ("filled", "value") and not field:
        return _broken("правило без поля", field)
    if kind == "value" and rule.get("agg") not in AGGS:
        return _broken(f"неизвестная агрегатная функция:"
                       f" «{rule.get('agg') or '—'}»", field)
    conn, failure = _open_ro(db_path, source)
    if conn is None:
        failure["subject"] = failure["subject"] or source
        return failure
    try:
        if kind == "rows":
            value = conn.execute(
                f"SELECT COUNT(*) FROM {_q(source)}").fetchone()[0]
            return {"state": "measured", "value": float(value), "unit": "шт",
                    "subject": f"строк в «{source}»", "reason": None}
        if kind == "filled":
            got = [r[0] for r in conn.execute(
                f"SELECT {_q(field)} FROM {_q(source)}").fetchall()]
            if not got:
                return _empty(f"таблица «{source}» пуста", field)
            filled = sum(1 for v in got if not _is_blank(v))
            return {"state": "measured",
                    "value": round(100.0 * filled / len(got), 1),
                    "unit": "%",
                    "subject": f"заполненность поля «{field}»",
                    "reason": f"{filled} непустых из {len(got)} строк"}
        col = _q(field)
        if rule["agg"] == "distinct":
            expr = f"COUNT(DISTINCT {col})"
        else:
            expr = f"{AGG_EXPR[rule['agg']]}({col})"
        raw = conn.execute(
            f"SELECT {expr} FROM {_q(source)}").fetchone()[0]
        if raw is None:
            return _empty(f"в поле «{field}» нет чисел для"
                          f" {AGG_LABELS[rule['agg']]}", field)
        return {"state": "measured", "value": float(raw),
                "unit": (rule.get("unit") or "").strip(),
                "subject": f"{AGG_LABELS[rule['agg']]} по «{field}»",
                "reason": None}
    except sqlite3.Error as e:
        return _classify_sql_error(e, field or source)
    except (TypeError, ValueError) as e:
        return _broken(f"в поле не число: {e}", field)
    finally:
        conn.close()


def _measure_stale(rule: dict, db_path, source: str, now=None) -> dict:
    path = Path(str(db_path))
    subject = f"давность «{source or path.name}»"
    if not path.exists():
        return _empty(f"файл базы не найден: {path.name}", subject)
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime)
    except OSError as e:
        return _broken(f"не удалось прочитать время файла: {e}", subject)
    moment = now or datetime.now()
    days = max(0.0, (moment - mtime).total_seconds() / 86400.0)
    return {"state": "measured", "value": round(days, 2), "unit": "суток",
            "subject": subject,
            "reason": f"файл изменён {mtime.isoformat(timespec='minutes')}"
                      f" — считаем по нему, отдельного времени строки нет"}


def _measure_sql(rule: dict, db_path) -> dict:
    text = (rule.get("sql") or "").strip()
    subject = "число из запроса"
    if not text:
        return _broken("правило без SQL-текста", subject)
    reason = do_sql.sql_reject_reason(text)
    if reason:
        return _broken(reason, subject)
    conn, failure = _open_ro(db_path, subject)
    if conn is None:
        return failure
    try:
        cur = conn.execute(text)
        row = cur.fetchone()
    except sqlite3.Error as e:
        # Для правила вида «SQL» битая таблица — это битое правило: текст
        # набрал человек, и молчать «данных нет» значит спрятать опечатку.
        return _broken(f"запрос не выполнился: {type(e).__name__}: {e}",
                       subject)
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    if row is None:
        return _empty("запрос не вернул ни строки", subject)
    if len(row) != 1:
        return _broken(f"запрос должен возвращать одну колонку с числом,"
                       f" получено {len(row)}", subject)
    if _is_blank(row[0]):
        return _empty("в первой ячейке пусто", subject)
    try:
        value = float(row[0])
    except (TypeError, ValueError):
        return _broken(f"в первой ячейке не число: {row[0]!r}", subject)
    return {"state": "measured", "value": value,
            "unit": (rule.get("unit") or "").strip(),
            "subject": subject, "reason": None}


# ── сравнение и оценка ──────────────────────────────────────────────────────
def compare(value, op: str, threshold) -> bool:
    if op not in OPS:
        raise ValueError(f"неизвестный знак сравнения: {op}")
    try:
        left = float(value)
        right = float(threshold)
    except (TypeError, ValueError):
        return False
    if op == "lt":
        return left < right
    if op == "lte":
        return left <= right
    if op == "gt":
        return left > right
    if op == "gte":
        return left >= right
    if op == "eq":
        return left == right
    return left != right


def evaluate(rule: dict, db_path, now=None) -> dict:
    """Меряет и решает: ok | fired | empty | broken. Результат годится в set_run."""
    measured = measure(rule, db_path, now=now)
    name = (rule.get("name") or "").strip() or "правило"
    out = {"kind": rule.get("kind"), "name": name,
           "value": measured.get("value"), "unit": measured.get("unit"),
           "subject": measured.get("subject"),
           "reason": measured.get("reason"), "measured": measured}
    if measured["state"] == "empty":
        return {**out, "state": "empty", "fired": False,
                "text": f"{name}: считать нечего — {measured['reason']}"}
    if measured["state"] == "broken":
        return {**out, "state": "broken", "fired": False,
                "text": f"{name}: правило не работает — {measured['reason']}"}
    op = (rule.get("op") or "lt")
    threshold = rule.get("value")
    fired = compare(measured["value"], op, threshold)
    unit = measured.get("unit") or ""
    return {**out, "state": "fired" if fired else "ok", "fired": fired,
            "text": (f"{name}: {measured['subject']} ="
                     f" {_fmt(measured['value'])}{unit},"
                     f" порог: {OPS[op]} {_fmt(threshold)}{unit}")}


def describe_rule(rule: dict) -> str:
    """Короткая строка для списка правил: что именно под контролем."""
    kind = rule.get("kind")
    if kind == "sql":
        what = KINDS["sql"]
    elif kind == "rows":
        what = f"строк в «{rule.get('source')}»"
    elif kind == "filled":
        what = f"заполненность «{rule.get('field')}»"
    elif kind == "value":
        what = (f"{AGG_LABELS.get(rule.get('agg'), rule.get('agg'))}"
                f" по «{rule.get('field')}»")
    elif kind == "stale":
        what = f"давность «{rule.get('source')}»"
    else:
        what = KINDS.get(kind, str(kind))
    return f"{what} {OPS.get(rule.get('op'), rule.get('op'))}" \
           f" {_fmt(rule.get('value'))}{rule.get('unit') or ''}"


def editable_keys() -> tuple:
    """Поля правила, которые принимает интерфейс (для POST-маршрутов)."""
    return _EDITABLE
