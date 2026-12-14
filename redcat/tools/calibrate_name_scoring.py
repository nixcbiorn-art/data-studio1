# -*- coding: utf-8 -*-
"""Калибровка оценки имён: буквы против токенов, с таблицей «порог → принято/ложных».

Зачем: в `_pair` добавлен режим оценки по токенам (`set_scoring`), и старые пороги
0,9 / 0,85 / 0,75 для него теряют смысл — пересечение множеств слов и доля одинаковых
букв измеряют разные вещи. Поэтому режим по умолчанию остался «letter», а включать
его можно только по цифрам этого скрипта.

Эталон берётся из данных, а не из догадок:

  · 600 названий справочника латинизируются (seed 7 — тот же, что у замера P0) и
    становятся ЛЕВОЙ стороной с известным правильным ответом. Это даёт и полноту,
    и точность: принятая пара, у которой справа не известный оригинал, — ложная.
  · внешние имена из восьми источников (samolet/osnova/rbi/mr/fsk/etalon/a101/
    kortros) добавляются слева без эталона — их много, и они честно считаются
    отдельно: «принято без проверки» — не «принято верно».
  · 37 пар из `config/hc_aliases.json` — подтверждённые человеком, обязаны
    приниматься (иначе режим ломает словарь синонимов).
  · десять именованных промахов прошлого замера (MAINSTREET, ОНЕ, ЛЮЧЕ, СВЕТОЧ,
    ТИФОГРАФИЯ, СКАЙ СПУТНИК, «Гоголь парк корп. 3», «Климова 7/11» и др.) —
    выводятся списком с лучшим кандидатом по каждому режиму: их судит человек,
    скрипт только показывает, что он при этом получил бы.

Запуск (только читает базы, ничего не пишет):
    python -m redcat.tools.calibrate_name_scoring
    python -m redcat.tools.calibrate_name_scoring --sample 300 --modes letter,token
"""
from __future__ import annotations

from redcat.core import paths
import argparse
import json
import random
import sqlite3
import sys
import time

BASE = paths.ROOT
sys.path.insert(0, str(BASE))

from redcat.core import safe_stdout
safe_stdout.enable()

from redcat.sources import name_normalizer as nn

RED_DB = BASE / "reports" / "redcat_data.db"
EXT_DB = BASE / "reports" / "external_data.db"
EXT_SOURCES = (("samolet_apartments", "complex_name"), ("osnova_apartments", "project_name"),
               ("rbi_apartments", "building_name"), ("mr_objects_list", "project_name"),
               ("fsk_apartments", "complex_name"), ("etalon_apartments", "object_title"),
               ("a101_complexes", "name"), ("kortros_complexes", "name"))
THRESHOLDS = (0.75, 0.80, 0.85, 0.90, 0.95)

# Промахи прошлого замера: как назывались снаружи (ключ поиска слева)
HARD_CASES = ("MAINSTREET", "ОНЕ", "ЛЮЧЕ", "СВЕТОЧ", "ТИФОГРАФИЯ", "СКАЙ СПУТНИК",
              "Гоголь парк корп. 3", "Климова 7/11", "ДЖОЙС", "Примский")


def _ro(path):
    return sqlite3.connect("file:/%s?mode=ro" % str(path).replace("\\", "/"), uri=True)


def read_names():
    """Справочник из redcat_data.db, внешние имена — из той базы, где лежит таблица.

    Источник внешних имён берётся из обеих баз: `samolet_apartments` и остальные
    живут в `external_data.db`, а `housing_complexes` — в `redcat_data.db`.
    Молчаливый `except` на одной базе раньше давал «внешних имён 0», и калибровка
    считалась только на латинизированных копиях, где любой порог одинаковый.
    """
    con = _ro(RED_DB)
    try:
        directory = [r[0] for r in con.execute(
            "SELECT DISTINCT name FROM housing_complexes WHERE name IS NOT NULL "
            "AND LENGTH(name) > 3")]
    finally:
        con.close()
    external, found, missed = [], set(), []
    for db in (RED_DB, EXT_DB):
        if not db.exists():
            continue
        con = _ro(db)
        try:
            tables = {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for table, column in EXT_SOURCES:
                if table not in tables:
                    continue
                try:
                    rows = con.execute('SELECT DISTINCT "%s" FROM "%s"' % (column, table))
                except sqlite3.Error:
                    continue
                external += [r[0] for r in rows if r[0]]
                found.add(table)
        finally:
            con.close()
    missed = [t for t, _ in EXT_SOURCES if t not in found]
    return directory, external, found, missed


def build_left(directory, external, sample: int, seed: int = 7):
    """Латинизированные копии + внешние имена. Возвращает (список, эталон, помеченные)."""
    rnd = random.Random(seed)
    picked = rnd.sample(directory, min(sample, len(directory)))
    truth, left = {}, []
    for name in picked:
        lat = (nn.translit(nn.normalize(name) or "") or "").replace("-", " ").strip()
        key = nn.normalize(lat)
        if not key or key == nn.normalize(name):
            continue                       # латинизация ничего не изменила — не тест
        left.append(lat)
        truth[key] = nn.normalize(name)
    labeled = set(truth)
    left += [n for n in external if nn.normalize(n)]
    return left, truth, labeled


def run_mode(mode, left, right, counts):
    """Один режим оценки: возвращает {порог: результат} и цену прогона."""
    nn.set_scoring(mode)
    nn.set_corpus(right)
    n = [0]
    orig = nn._pair

    def counted(a, b):
        n[0] += 1
        return orig(a, b)

    results = {}
    for thr in THRESHOLDS:
        nn._pair = counted
        start = time.time()
        before = n[0]
        res = nn.auto_aliases(left, right, min_score=thr, block=True)
        dt = time.time() - start
        nn._pair = orig
        ok = fp = unl = 0
        for lkey, rkey in res["aliases"].items():
            if lkey in counts:
                if rkey == counts[lkey]:
                    ok += 1
                else:
                    fp += 1
            else:
                unl += 1
        results[thr] = {"accepted": len(res["aliases"]), "true": ok, "false": fp,
                        "unlabeled": unl, "suggest": len(res["suggest"]),
                        "ambiguous": len(res["ambiguous"]), "calls": n[0] - before,
                        "seconds": dt}
    return results


def aliases_probe(directory):
    """37 подтверждённых пар: какая оценка им соответствует при каждом режиме."""
    path = BASE / "config" / "hc_aliases.json"
    with open(path, encoding="utf-8") as fh:
        pairs = json.load(fh).get("aliases") or {}
    out = {}
    for mode in ("letter", "token", "max", "mean"):
        nn.set_scoring(mode)
        for a, b in pairs.items():
            out.setdefault(mode, []).append(nn.similarity(a, b)[0])
    return pairs, out


def hard_probe(left, directory):
    """Именованные промахи: лучший кандидат справочника и оценка по каждому режиму.

    Ключ ищется по первому слову в нормализованной форме — «Гоголь парк корп. 3»
    в левой стороне живёт как «гоголь парк 3», и точное вхождение исходной строки
    его не находит.
    """
    pool = {}
    for raw in directory:
        x = nn.Name(raw)
        if x.norm:
            pool.setdefault(x.norm, x)
    index = nn.build_index(pool)
    weights = nn._bucket_weights(index)
    tri = nn._trigram_index(pool)
    probe = []
    for key in HARD_CASES:
        stem = (nn.normalize(key) or "").split(" ")[0]
        # ищем целым словом, а не подстрокой: «оне» внутри «зеленого» — не промах
        hit = next((l for l in left
                    if stem and stem in (nn.normalize(l) or "").split()), None)
        probe.append((key, hit))
    out = {}
    for mode in ("letter", "token", "max", "mean"):
        nn.set_scoring(mode)
        rows = []
        for key, raw in probe:
            if raw is None:
                rows.append((key, "— во внешних именах не найдено", 0.0, ""))
                continue
            x = nn.Name(raw)
            cands = nn.candidates(x, pool, index, weights, tri) or pool
            best, bs, br = "", 0.0, ""
            for nk, nx in cands.items():
                s, r = nn._pair(x, nx)
                if s > bs:
                    best, bs, br = nk, s, r
            rows.append((key, best, bs, br))
        out[mode] = rows
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sample", type=int, default=600, help="латинизированных копий")
    ap.add_argument("--modes", default="letter,token,max,mean")
    args = ap.parse_args(argv)

    directory, external, found, missed = read_names()
    left, truth, labeled = build_left(directory, external, args.sample)
    print("справочник %d · слева %d (с эталоном %d, без эталона %d)"
          % (len(directory), len(left), len(labeled), len(left) - len(labeled)))
    print("внешние имена: таблиц %d%s"
          % (len(found), (" · нет таких таблиц: " + ", ".join(missed)) if missed else ""))
    if not labeled:
        print("слева нечего считать — калибровка невозможна")
        return 1

    modes = [m.strip() for m in args.modes.split(",") if m.strip()]
    total = {}
    for mode in modes:
        total[mode] = run_mode(mode, left, directory, truth)
        print("\n=== режим %s ===" % mode)
        print("  порог принято  верно  ложно  без эталона  подсказок  оценок   секунд")
        for thr in THRESHOLDS:
            r = total[mode][thr]
            print("  %5.2f %7d %7d %6d %10d %12d %10s %8.1f"
                  % (thr, r["accepted"], r["true"], r["false"], r["unlabeled"],
                     r["suggest"], f"{r['calls']:,}", r["seconds"]))
    nn.set_scoring("letter")

    pairs, al = aliases_probe(directory)
    print("\n=== 37 подтверждённых пар hc_aliases.json: сколько принимается на пороге ===")
    print("  режим    " + "".join("%8.2f" % t for t in THRESHOLDS) + "   медиана оценок")
    for mode in modes:
        vals = al.get(mode) or []
        line = "  %-8s" % mode
        for thr in THRESHOLDS:
            line += "%8d" % sum(1 for v in vals if v >= thr)
        med = sorted(vals)[len(vals) // 2] if vals else 0.0
        print(line + "   %.3f" % med)

    hp = hard_probe(left, directory)
    print("\n=== именованные промахи: лучший кандидат справочника ===")
    for mode in modes:
        print("  режим %s" % mode)
        for key, best, score, why in hp.get(mode, []):
            print("    %-22s → %-30s %.3f (%s)" % (key[:22], best[:30], score, why))
    nn.set_scoring("letter")
    print("\nрежим по умолчанию остался «letter»: ничего не включено без вашего решения")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
