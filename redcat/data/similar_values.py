"""Похожие написания одного значения: «ООО Ромашка» и «ромашка ООО».

Зачем ещё один модуль, если группировка уже считает «сколько каких значений»
-----------------------------------------------------------------------------
Считает — и потому врет на живых текстах. Выгрузка застройщика приходит в трёх
написаниях, группировка показывает три строки, а человек делает вывод про трёх
застройщиков. Исправлять базу нельзя (её пересоздаёт следующий сбор), словарь
подсказывает написание, но не находит, *где* искать.

Здесь ответ на вопрос «какие значения, судя по всему, одно и то же». Он делится
на два сорта, и это различие важнее самой группировки:

* `exact` — написания совпали после нормализации (регистр, `ё`/`е`, знаки
  препинания, порядок слов). Это не догадка: `ул.` и `улица` — разные слова, а
  `Ромашка ООО` и `ООО Ромашка` — одно и то же;
* `similar` — написания различаются по буквам и склеены по мере похожести; группа
  помнит `ratio`, а порог выбирает человек.
* `chained` — частный случай `similar`: написания сошлись через общее звено, и
  самое слабое звено группы похоже меньше порога. Без отдельного флага цифра
  рядом с порогом читается как обман движка, а не как следствие склейки по парам.

Чего тут сознательно нет
------------------------
* Правки базы: блок показывает кандидатов на объединение, а не объединяет.
* Полный перебор пар. На десяти тысячах написаний это 50 миллионов сравнений,
  поэтому значения сверяются только внутри блока по первым буквам нормализованной
  строки — и ответ говорит об этом вслух, а не продаёт 100% охват.
* Магического порога: 0.84 — стартовое значение, а не истина; тесты проверяют,
  что при другом пороге ответ другой.
"""

from __future__ import annotations

import difflib
import re
import sqlite3

from redcat.data import analytics_kit
from redcat.data.do_core import DataError, _columns, _is_placeholder, connect_ro

DEFAULT_THRESHOLD = 0.84
MAX_GROUPS = 60
DISTINCT_LIMIT = 5000
BLOCK_PREFIX = 3

# Оставляем буквы и цифры: дефисы, кавычки и точки в названиях — оформление,
# а не смысл («ООО "Ромашка"» и «ООО Ромашка» — одно название).
_KEEP = re.compile(r"[^0-9a-zа-я]+", re.UNICODE)
_SPLIT = re.compile(r"\s+")


def normalize(value) -> str:
    """Нормализованное написание: то, по чему решают про «одно и то же»."""
    text = str(value if value is not None else "").lower().replace("ё", "е")
    text = _KEEP.sub(" ", text)
    tokens = sorted(t for t in _SPLIT.split(text) if t)
    return " ".join(tokens)


def ratio(a: str, b: str) -> float:
    """Мера похожести двух нормализованных написаний."""
    return difflib.SequenceMatcher(None, a, b).ratio()


def distinct_sql(table: str, field: str, where: str = "",
                 limit: int = DISTINCT_LIMIT) -> str:
    """Тот самый запрос, которым посчитаны написания."""
    col = analytics_kit._q(field)
    base = f" {where}" if where else ""
    return ("SELECT CAST(" + col + " AS TEXT) AS value, COUNT(*) AS rows"
            f" FROM {analytics_kit._q(table)}{base}"
            f" GROUP BY CAST({col} AS TEXT) ORDER BY rows DESC, value"
            f" LIMIT {int(limit)}")


def _totals_sql(table: str, field: str, where: str) -> str:
    col = analytics_kit._q(field)
    base = f" {where}" if where else ""
    blank = f"({col} IS NULL OR TRIM(CAST({col} AS TEXT)) = '')"
    return ("SELECT COUNT(*) AS rows,"
            f" SUM(CASE WHEN {blank} THEN 1 ELSE 0 END) AS blanks,"
            f" SUM(CASE WHEN NOT ({blank})"
            f"      AND IS_PLACEHOLDER(CAST({col} AS TEXT)) = 1"
            "     THEN 1 ELSE 0 END) AS placeholders"
            f" FROM {analytics_kit._q(table)}{base}")


class _Clusters:
    """Кучки написаний, склеенные по совпадению нормализованной формы.

    Раздельно держать «кто с кем склеился» и «какие написания в кучке» нужно
    затем, чтобы вид группы (`exact` / `similar`) считался по факту: кучка из
    одной нормализованной формы — это разные написания одного слова, а не
    догадка похожести.
    """

    def __init__(self):
        self.parent = {}

    def add(self, key: str) -> None:
        self.parent.setdefault(key, key)

    def find(self, key: str) -> str:
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def scan(db_path, table: str, field: str, threshold: float = DEFAULT_THRESHOLD,
         limit: int = MAX_GROUPS, filters=None, match: str = "AND",
         distinct_limit: int = DISTINCT_LIMIT) -> dict:
    """Собрать написания одного поля в кучки «похоже, это одно и то же».

    Порог `threshold` (0…1) выбирает человек: при 0.8 «ул. Мира 5» сойдётся с
    «улица Мира 5», при 0.9 — нет. Ответ всегда говорит, сколько написаний
    вообще было, сколько уместилось под лимит и что сравнивались только
    написания с одинаковым началом.
    """
    out = {"ok": False, "table": table, "field": field,
           "threshold": float(threshold), "groups": [], "totals": {},
           "notes": [], "partial": False, "sql": "",
           "reason": None, "reason_kind": None}
    if not field:
        raise ValueError("Нужно выбрать поле, написания которого ищут")
    if not (0.0 < float(threshold) <= 1.0):
        raise ValueError("Порог похожести должен быть между 0 и 1")
    shown = max(1, min(MAX_GROUPS, int(limit or MAX_GROUPS)))
    cap = max(2, int(distinct_limit or DISTINCT_LIMIT))
    try:
        conn = connect_ro(db_path)
    except (sqlite3.Error, DataError, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if table not in names:
            out["reason"] = f"В базе нет таблицы «{table}»"
            out["reason_kind"] = "broken"
            return out
        known = {c["name"] for c in _columns(conn, table)}
        if field not in known:
            out["reason"] = f"В таблице нет поля «{field}»"
            out["reason_kind"] = "broken"
            return out
        where = analytics_kit.inline_where(conn, table, filters or [], match)
        totals = conn.execute(_totals_sql(table, field, where)).fetchone()
        rows_all = int(totals["rows"] or 0)
        blanks = int(totals["blanks"] or 0)
        placeholders = int(totals["placeholders"] or 0)
        sql = distinct_sql(table, field, where, cap)
        raw = [(r["value"], int(r["rows"])) for r in conn.execute(sql)]
    except (sqlite3.Error, DataError, ValueError, OSError) as e:
        out["reason"] = analytics_kit.human_reason(
            getattr(e, "message", None) or str(e))
        out["reason_kind"] = "broken"
        return out
    finally:
        conn.close()

    out["totals"] = {"rows": rows_all, "blank": blanks,
                     "placeholders": placeholders}
    if rows_all == 0:
        out["reason"] = (f"в таблице «{table}» нет ни одной строки"
                         + (f" под фильтр {where}" if where else ""))
        out["reason_kind"] = "empty"
        return out
    if rows_all - blanks - placeholders == 0:
        out["reason"] = (f"в поле «{field}» не осталось ни одного значения:"
                         f" {blanks} пустых и {placeholders} заглушек")
        out["reason_kind"] = "empty"
        return out

    out["sql"] = distinct_sql(table, field, where, cap)
    out["partial"] = len(raw) >= cap
    out["totals"]["distinct"] = len(raw)

    buckets: dict = {}
    skipped = 0
    for value, count in raw:
        key = normalize(value)
        if not key or _is_placeholder(value):
            skipped += 1
            continue
        buckets.setdefault(key, []).append({"value": value, "rows": count})
    out["totals"]["compared"] = len(buckets)
    out["totals"]["dropped"] = skipped

    clusters = _Clusters()
    for key in buckets:
        clusters.add(key)
    blocks: dict = {}
    for key in sorted(buckets):
        blocks.setdefault(key[:BLOCK_PREFIX], []).append(key)
    checked = 0
    for members in blocks.values():
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                checked += 1
                score = ratio(a, b)
                if score >= float(threshold):
                    clusters.union(a, b)
    out["totals"]["pairs"] = checked

    grouped: dict = {}
    for key in buckets:
        root = clusters.find(key)
        grouped.setdefault(root, []).append(key)

    scored = []
    for keys in grouped.values():
        variants = []
        for key in sorted(keys):
            variants.extend(buckets[key])
        if len(keys) < 2 and len(variants) < 2:
            continue
        rows = sum(v["rows"] for v in variants)
        kind = "exact" if len(keys) == 1 else "similar"
        members = sorted(keys)
        weakest = min((ratio(a, b) for i, a in enumerate(members)
                       for b in members[i + 1:]), default=1.0)
        # Склеивание идёт по парам, поэтому группа из трёх написаний может
        # сойтись через общее звено, хотя её крайние написания похожи меньше
        # порога. Без этого флага цифра `ratio` рядом с порогом выглядит
        # противоречием, а не тем, чем является: самым слабым звеном цепочки.
        scored.append({
            "key": " / ".join(sorted(keys)), "kind": kind,
            "ratio": round(1.0 if kind == "exact" else weakest, 3),
            "chained": kind == "similar" and weakest < float(threshold),
            "rows": rows, "variants_n": len(variants), "keys_n": len(keys),
            "variants": sorted(variants, key=lambda v: (-v["rows"], v["value"])),
        })
    scored.sort(key=lambda g: (-g["rows"], -g["variants_n"], g["key"]))
    out["candidates_total"] = len(scored)
    out["groups"] = scored[:shown]
    # Порядок «существительное: число» держит текст грамотным при любом
    # значении: «31 пар» читается как ошибка, а «пар: 31» — нет.
    out["notes"] = [
        f"сравнивались только написания с одинаковыми первыми {BLOCK_PREFIX}"
        f" символами нормализованной формы (пар: {checked}, написаний:"
        f" {len(buckets)}); похожие друг другу написания с разным началом"
        f" в этот ответ не попали",
    ]
    glued = sum(1 for g in scored if g["chained"])
    if glued:
        out["notes"].append(f"групп, склеенных по цепочке: {glued} — такие"
                            " написания сошлись через общее написание, а"
                            " показывает группа самое слабое звено, то есть"
                            " похожесть меньше выбранного порога")
    if skipped:
        out["notes"].append(f"отброшено как пустое или заглушка: {skipped} —"
                            " это не написания и не кандидаты")
    if out["partial"]:
        out["notes"].append(f"написаний учтено только {cap} самых частых:"
                            f" дальше список обрезан, и часть пар не посчитана")
    if len(scored) > shown:
        out["notes"].append(f"групп показано: {shown} из {len(scored)}")
    if not scored:
        out["notes"].append("похожих написаний не нашлось: каждое значение"
                            " написано одним способом или не сошлось по порогу")
    out["ok"] = True
    return out
