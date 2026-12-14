"""
Автоматическое сопоставление названий ЖК между источниками.
============================================================
Пары берутся из `cross_check` в описаниях источников (или из всех колонок с
названием при --all), сопоставляет их name_normalizer.auto_aliases: взаимный
лучший кандидат, маржа до второго, сверка по числу строк, отдельный список
неоднозначных.

Записывается только то, что проходит три проверки:
  1. нормализованные ключ и значение различны (иначе запись ничего не делает);
  2. после добавления пары canon(ключ) == canon(значение) — словарь сходится,
     как того требует tests/test_hc_aliases.py;
  3. пара не конфликтует с уже записанным алиасом.
Прочее показывается как список на ручную проверку, не как факт.

    python -m redcat.tools.match_complex_names              # отчёт, без записи
    python -m redcat.tools.match_complex_names --write      # сохранить прошедшее проверку
    python -m redcat.tools.match_complex_names --all        # искать и вне cross_check
    python -m redcat.tools.match_complex_names --min-score 0.85
"""
from __future__ import annotations

from redcat.core import paths
import argparse
import json
import sqlite3
import sys
from pathlib import Path

BASE = paths.ROOT
sys.path.insert(0, str(BASE))

from redcat.core import safe_stdout
safe_stdout.enable()

from redcat.data import dataops, field_semantics
from redcat.sources import hc_aliases
from redcat.sources import name_normalizer as nnorm
from redcat.sources import registry as src

EXT_DB = BASE / "reports" / "external_data.db"
RED_DB = BASE / "reports" / "redcat_data.db"
OUT_FILE = paths.CONFIG_DIR / "hc_aliases.json"
RED_TABLE = "housing_complexes"


def db_for(table: str) -> Path:
    try:
        names = {t["name"] for t in dataops.list_tables(EXT_DB)}
    except dataops.DataError:
        names = set()
    return EXT_DB if table in names else RED_DB


def names_with_counts(table: str, column: str):
    """Уникальные названия и сколько строк каждое занимает.

    Число строк нужно авто-сопоставлению: «Кутузовская миля» из 6 строк и та же
    из 60 — это разные ситуации, и по разнице счётчиков видно, что сливать
    нельзя (или наоборот — что это один и тот же объект).
    """
    db = db_for(table)
    # Литерал пустой строки собирается через chr(39): апострофы внутри
    # f-строки склеивались с закрывающей кавычкой, и SQL приходил обрезанным
    q = chr(39)
    sql = ('SELECT "' + column + '", COUNT(*) FROM "' + table + '"'
           ' WHERE "' + column + '" IS NOT NULL'
           ' AND TRIM("' + column + '") != ' + q + q +
           ' GROUP BY "' + column + '"')
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
            rows = conn.execute(sql).fetchall()
    except sqlite3.Error as e:
        print(f"  ⚠️ {table}.{column}: {e}")
        return {}, {}
    names = {r[0] for r in rows}
    return names, dict(rows)


def name_columns(table: str) -> list:
    """Колонки, которые словарь считает названием сущности."""
    db = db_for(table)
    try:
        cols = [c["name"] for c in dataops.columns(db, table)]
    except dataops.DataError:
        return []
    out = []
    for c in cols:
        cat = field_semantics.classify(c)
        # Колонки ФОРМЫ значения (слаг, ссылка, фото) названные похожи на
        # название ЖК, но это не два имени одного объекта — сопоставлять их
        # между источниками нельзя.
        if cat in ("slug", "url", "images", "phone", "email", "attachment"):
            continue
        if cat in ("name_field", "complex"):
            out.append(c)
    return out


def pairs_from_specs(all_names: bool = False) -> list:
    """Пары (левая таблица, колонка, правая таблица, колонка)."""
    src.load_from_dir(paths.SOURCES_DIR)
    src.load_from_dir(paths.SOURCES_EXT_DIR)
    out, seen = [], set()
    for spec in src.all_sources(include_disabled=True):
        cc = getattr(spec, "cross_check", None) or {}
        left_col, right_t, right_c = (cc.get("on_left"), cc.get("with_table"),
                                      cc.get("on_right"))
        if left_col and right_t and right_c and (spec.key, left_col) not in seen:
            seen.add((spec.key, left_col))
            out.append((spec.key, left_col, right_t, right_c))
    if all_names:
        for spec in src.all_sources(include_disabled=True):
            if spec.key == RED_TABLE:
                continue
            for col in name_columns(spec.key):
                if (spec.key, col, RED_TABLE, "name") in seen:
                    continue
                seen.add((spec.key, col, RED_TABLE, "name"))
                out.append((spec.key, col, RED_TABLE, "name"))
    return out


def load_existing() -> dict:
    if not OUT_FILE.exists():
        return {}
    try:
        return json.loads(OUT_FILE.read_text(encoding="utf-8")).get("aliases", {})
    except (OSError, json.JSONDecodeError):
        return {}


def passes_gate(k: str, v: str, merged: dict):
    """Гигиена записи: пары должны сходиться по canon и не быть тавтологией."""
    nk, nv = hc_aliases.normalize(k), hc_aliases.normalize(v)
    if not nk or not nv:
        return False, "пусто после нормализации"
    if nk == nv:
        return False, "нормализация съедает разницу"
    test = dict(merged)
    test[nk] = nv
    if nnorm.canon(k, test) != nnorm.canon(v, test):
        return False, ("не сходится: %r ≠ %r"
                       % (nnorm.canon(k, test), nnorm.canon(v, test)))
    conflict = nnorm.canon(v, merged)
    for ek, ev in merged.items():
        if nnorm.canon(ek, merged) == nnorm.canon(k, test) and ev != conflict:
            return False, "конфликт с %r" % ek
    return True, ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true",
                    help="записать прошедшие проверку пары")
    ap.add_argument("--all", action="store_true",
                    help="искать соответствия и у источников без cross_check")
    ap.add_argument("--min-score", type=float, default=0.9)
    args = ap.parse_args()

    existing = load_existing()
    pairs = pairs_from_specs(args.all)
    if not pairs:
        print("Не нашлось ни одной пары источников.")
        return 1
    print(f"Пар источников: {len(pairs)}  ·  алиасов в словаре: {len(existing)}\n")

    merged = dict(existing)
    total_auto = total_ok = total_review = total_reject = 0
    rejected, review = [], []

    for left_t, left_c, right_t, right_c in pairs:
        l_names, l_counts = names_with_counts(left_t, left_c)
        r_names, r_counts = names_with_counts(right_t, right_c)
        if not l_names or not r_names:
            print(f"  ⚠️ {left_t}.{left_c} ↔ {right_t}.{right_c}: данных нет")
            continue
        res = nnorm.auto_aliases(l_names, r_names, min_score=args.min_score,
                                 existing=merged, left_counts=l_counts,
                                 right_counts=r_counts)
        al = res["aliases"]
        exact = sum(1 for k, v in al.items() if k == v)
        print(f"{'=' * 72}")
        print(f"  {left_t}.{left_c}  ↔  {right_t}.{right_c}")
        print(f"  слева {len(l_names)} · справа {len(r_names)} · "
              f"принято авто: {len(al) - exact} · подсказок: {len(res['suggest'])} · "
              f"неоднозначных: {len(res['ambiguous'])}")
        total_auto += len(al) - exact
        for k, v in sorted(al.items()):
            if k == v:
                continue
            ok, why = passes_gate(k, v, merged)
            if ok:
                merged[k] = v
                total_ok += 1
                print(f"    + {k!r} → {v!r}")
            else:
                total_reject += 1
                rejected.append((left_t, right_t, k, v, why))
        for item in res["suggest"][:40]:
            total_review += 1
            review.append((left_t, right_t) + tuple(item[:3]))
        print()

    new = {k: v for k, v in merged.items() if k not in existing}
    print(f"{'=' * 72}")
    print(f"  принято и записываемо: {total_ok} · отклонено проверкой: {total_reject} · "
          f"на ручную проверку: {total_review}")
    for lt, rt, k, v, why in rejected[:25]:
        print(f"    ✗ {lt}→{rt}: {k!r} → {v!r} — {why}")
    if review:
        print("    кандидаты, требующие решения человеком (первые 15):")
        for lt, rt, lk, rk, score in review[:15]:
            print(f"      {float(score or 0) * 100:>3.0f}%  {lt}→{rt}: "
                  f"{str(lk)[:34]!r} → {str(rk)[:34]!r}")

    if not new:
        print("\nНовых валидных пар нет.")
        return 0
    if not args.write:
        print("\n(запустите с --write, чтобы сохранить)\n"
              f"  было: {len(existing)} · станет: {len(merged)}")
        return 0

    OUT_FILE.write_text(json.dumps({
        "_comment": "Соответствия названий ЖК между источниками. Ключ и значение"
                    " нормализованы; добавлены только пары, которые сходятся по"
                    " canon (проверяет tests/test_hc_aliases.py).",
        "aliases": merged,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n✅ Записано в {OUT_FILE.name}: +{len(new)} пар "
          f"(было {len(existing)}, стало {len(merged)}).")
    print("   Перезапустите studio.py, чтобы приложение подхватило словарь.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
