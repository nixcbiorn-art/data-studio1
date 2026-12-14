"""Панели экрана рисуются, а не падают: проверка вызовом, а не чтением текста.

Зачем это после `node --check`
-----------------------------
`test_lab_page_js.py` доказывает, что скрипт страницы разбирается. Разобраться —
не значит отрисоваться: тернарное условие, перенесённое внутри `${…}` шаблона,
синтаксически честно, а в браузере даёт `TypeError: "—" is not a function`, и
человек видит вместо таблицы только жёлтое «⚠». Проверка стоит одного вызова
панели на живом ответе сервера: функция вызвана, строка получена, имена полей
в ней на месте.

Панели отделены от загрузки экрана: скрипт обрезается перед стартом
(`show(currentTab());`), остальное выполняется в песочнице Node с подставным
DOM — панели лишь собирают строку HTML и в DOM не лезут.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

LAB = Path(__file__).resolve().parents[1] / "redcat" / "web" / "static" / "lab.html"
SCRIPT = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                    re.IGNORECASE | re.DOTALL)
BOOT = "show(currentTab());"

if shutil.which("node") is None:
    pytest.skip("нет Node в PATH", allow_module_level=True)


SCALE = {"ok": True, "table": "housing_complexes", "db": "redcat",
         "rows": 430, "fields_n": 50, "numeric_n": 12, "ids_n": 2,
         "splits": 3, "edges": 0, "took_ms": 199,
         "sql": "SELECT 1", "pass2_sql": "SELECT 2",
         "notes": ["за основу принята медиана", "дата — не число"],
         "fields": [
             {"field": "min_price_apartments", "type": "TEXT", "real": 358,
              "values": 358, "min": 314925.0, "max": 6.5e8, "median": 1.8e7,
              "below": 3, "above": 16, "share_below": 0.008,
              "share_above": 0.045, "numeric": True, "verdict": "split",
              "label": "две популяции"},
             {"field": "sales_start", "type": "TEXT", "real": 430,
              "values": 430, "min": 0.0, "max": 1.0, "median": 0.0,
              "below": None, "above": None, "share_below": None,
              "share_above": None, "numeric": True, "verdict": "undef",
              "label": "медиана ноль"},
             {"field": "id", "type": "INTEGER", "real": 430, "values": 430,
              "min": None, "max": None, "median": None, "below": None,
              "above": None, "share_below": None, "share_above": None,
              "numeric": False, "verdict": "not_measure",
              "label": "идентификатор, не величина"}]}

UNIQUE = {"ok": True, "table": "housing_complexes", "db": "redcat", "rows": 430,
          "fields_n": 50, "shown": 2, "took_ms": 168, "sql": "SELECT 1",
          "counts": {"key": 1, "no_repeat": 0, "few": 1, "dead": 0},
          "notes": ["считана вся таблица"],
          "fields": [
              {"field": "uuid", "type": "TEXT", "rows": 430, "empty": 0,
               "stub": 0, "real": 430, "distinct": 430, "share": 1.0,
               "no_repeats": True, "kind": "key", "label": "годится в ключ"},
              {"field": "city", "type": "TEXT", "rows": 430, "empty": 12,
               "stub": 3, "real": 415, "distinct": 9, "share": 0.0217,
               "no_repeats": False, "kind": "few",
               "label": "мало вариантов"}]}

FORMATS = {"ok": True, "table": "housing_complexes", "field": "price",
           "db": "redcat", "rows": 430, "rows_in": 358, "values_n": 358,
           "took_ms": 7, "sql": "SELECT 1", "dominant": "int",
           "mixed_dates": True, "mixed_numbers": False,
           "date_forms": ["дата через дефисы", "дата через точки"],
           "number_forms": [], "notes": ["в поле несколько форм даты"],
           "formats": [
               {"format": "int", "label": "целое число", "values": 300,
                "rows": 300, "examples": ["101365000", "10300680"],
                "share": 0.84, "family": "число", "examples_more": 298},
               {"format": "date_dmy", "label": "дата через точки", "values": 58,
                "rows": 58, "examples": ["30.12.2026"], "share": 0.16,
                "family": "дата", "examples_more": 0}]}

HOLES = {"ok": True, "table": "housing_complexes", "db": "redcat", "rows": 430,
         "fields_n": 50, "shown": 2, "took_ms": 8000, "sql": "SELECT 1",
         "counts": {"never": 1, "stub": 0, "thin": 1, "full": 48},
         "notes": ["посчитана вся таблица"],
         "fields": [
             {"field": "apartment_type_data", "type": "TEXT", "rows": 430,
              "empty": 430, "stub": 0, "real": 0, "percent": 0.0,
              "kind": "never"},
             {"field": "name", "type": "TEXT", "rows": 430, "empty": 4,
              "stub": 2, "real": 424, "percent": 98.6, "kind": "full"}]}

DUPS = {"ok": True, "table": "apartments", "db": "redcat", "keys": ["uuid"],
        "rows": 71806, "skipped_blank": 5, "dupe_groups": 1, "dupe_rows": 3,
        "extra_rows": 2, "shown": 1, "has_id": True, "took_ms": 500,
        "sql": "SELECT 1", "notes": ["сравнение по TRIM"],
        "groups": [{"count": 3, "key": {"uuid": {"value": "u-1"}},
                    "ids": [10, 11, 12]}]}

PROFILE = {"ok": True, "table": "housing_complexes", "field": "price",
           "db": "redcat", "rows": 430, "took_ms": 40, "sql": "SELECT 1",
           "distinct": 358, "singletons": 300, "shown": 2, "others": 356,
           "fill": {"empty": 72, "stub": 0, "real": 358, "percent": 83.3,
                    "kind": "full"},
           "top": [{"value": "101365000", "count": 1, "share": 0.0027},
                   {"value": "10300680", "count": 1, "share": 0.0027}],
           "numeric": {"n": 358, "min": 314925.0, "max": 6.5e8,
                       "mean": 3.9e7, "median": 1.8e7, "p25": 9.5e6,
                       "p75": 2.8e7, "iqr": 1.9e7},
           "stats": {"rows": 430, "n": 358, "blanks": 72, "text_junk": 0,
                     "placeholders": 0, "min": 314925.0, "max": 6.5e8,
                     "mean": 3.9e7, "median": 1.8e7, "p25": 9.5e6,
                     "p75": 2.8e7, "iqr": 1.9e7},
           "notes": ["чисел в поле: 358"]}

# набор проверок и их метки — те же десять, что считает движок: панель обязана
# уметь показать любую из них, а не только те, что попались в примере
_KINDS = [("edge_spaces", "пробел или перенос по краям"),
          ("double_space", "два пробела подряд внутри"),
          ("nbsp", "неразрывный пробел"),
          ("newline", "перенос строки"),
          ("tab", "табуляция"),
          ("html_tag", "HTML-тег"),
          ("entity", "сущность вида &nbsp;"),
          ("zero_width", "невидимый символ"),
          ("repeat_punct", "повтор знака препинания"),
          ("mixed_script", "латиница и кириллица слитно")]
_LABELS = {"empty": "нет настоящих значений", "dirty": "есть замечания",
           "clean": "чисто"}


def _hygiene_field(name, real, dirty, found=None):
    """Поле в точной форме ответа `text_hygiene`: десять проверок, пустые — нули."""
    defects = []
    for key, label in _KINDS:
        rows, example = (found or {}).get(key, (0, None))
        defects.append({"defect": key, "label": label, "rows": rows,
                        "share": round(rows * 100.0 / real, 1) if real else 0.0,
                        "example": example})
    verdict = "empty" if real == 0 else "dirty" if dirty else "clean"
    return {"field": name, "type": "TEXT", "real": real, "dirty_rows": dirty,
            "share": round(dirty * 100.0 / real, 1) if real else 0.0,
            "verdict": verdict, "label": _LABELS[verdict], "defects": defects}


# написания взяты из живого ответа по housing_complexes: «ОOO» с латинскими «O»
# и «МИRА» с латинской «R» — то, что глазами читается как нормальное название
HYGIENE = {"ok": True, "table": "housing_complexes", "db": "redcat",
           "rows": 430, "fields_n": 4, "skipped_fields": 0, "numeric_n": 16,
           "clean_n": 0, "dirty_n": 3, "took_ms": 700, "sql": "SELECT 1",
           "notes": ["посчитана вся таблица, а не выборка",
                     "числовых полей не касались: 16"],
           "totals": {"double_space": 5, "mixed_script": 2},
           "fields": [
               _hygiene_field("address", 390, 3, {
                   "double_space": (3, "Ленинский городской округ,"
                                       "  ул. Фруктовые Сады")}),
               _hygiene_field("developer_name", 430, 2, {
                   "double_space": (1, "«Специализированный застройщик"
                                       " «Кантри  Клаб»"),
                   "mixed_script": (1, "ОOO «СЗ “Гродненская 18”»")}),
               _hygiene_field("name", 430, 2, {
                   "double_space": (1, "Stone  Ходынка 4"),
                   "mixed_script": (1, "МИRА")}),
               _hygiene_field("apartment_type_data", 0, 0)]}

# цифры взяты из живого прохода по housing_complexes: по застройщику 130 групп,
# и в 64 из них название комплекса не одно — тот самый веер, который ловит блок
def _dep(name, verdict, label, violating, with_value, blank, widest,
         examples=None):
    return {"field": name, "type": "TEXT", "verdict": verdict, "label": label,
            "violating": violating, "groups_with_value": with_value,
            "groups_blank": blank, "max_values": widest,
            "examples": examples or []}


DEPS = {"ok": True, "table": "housing_complexes", "db": "redcat",
        "field": "developer_name", "rows": 430, "rows_in": 430, "groups": 130,
        "targets_n": 3, "skipped_targets": 17, "took_ms": 96,
        "unique_key": False, "caveat": False, "sql": "SELECT 1",
        "counts": {"holds": 0, "broken": 2, "empty": 1},
        "notes": ["посчитана вся таблица одним групповым проходом: строк: 430,"
                  " групп: 130",
                  "полей в таблице больше, чем переписано: ещё 17 обрезаны"
                  " по пределу"],
        "targets": [
            _dep("name", "broken",
                 "нарушено: в 64 группах больше одного значения", 64, 130, 0,
                 42, [{"key": "ГК Самолет", "n": 42,
                       "values": "Большое Юрлово | Химки Парк | Литературный"
                                 " Квартал"},
                      {"key": "ГК ФСК/ДСК", "n": 25,
                       "values": "Симоновский вал | Дубровицы клаб"}]),
            _dep("deadline", "broken",
                 "нарушено: в 60 группах больше одного значения", 60, 127, 3,
                 21),
            _dep("apartment_type_data", "empty", "нет настоящих значений",
                 0, 0, 130, 0)]}

# ответ по уникальному ключу: «зависит» стоит на всех полях и ничего не
# доказывает — экран обязан сказать об этом словами, а не молча рапортовать
DEPS_UNIQUE = {"ok": True, "table": "housing_complexes", "db": "redcat",
               "field": "id", "rows": 430, "rows_in": 430, "groups": 430,
               "targets_n": 1, "skipped_targets": 19, "took_ms": 132,
               "unique_key": True, "caveat": False, "sql": "SELECT 1",
               "counts": {"holds": 1, "broken": 0, "empty": 0},
               "notes": ["ключ уникален: групп столько же, сколько строк"
                         " с значением"],
               "targets": [_dep("name", "holds",
                                "зависит: одно написание на группу", 0, 430,
                                0, 1)]}

# форма ответа `snapshot_pair`: два заморозка, счёт по полям, а не по строкам
def _snap(snap_id, name, captured, rows):
    return {"id": snap_id, "name": name, "kind": "table",
            "source": "housing_complexes", "db": "redcat", "key_field": "id",
            "captured_at": captured, "rows": rows, "capped": 0}


def _pair_field(name, changed, share, examples=(), more=0):
    return {"field": name, "changed": changed, "share": share,
            "examples": [{"key": k, "old": o, "new": n}
                         for k, o, n in examples], "examples_more": more}


PAIR = {"ok": True, "key_field": "id", "took_ms": 41, "sql": "SELECT data",
        "a": _snap(7, "ЖК до правки", "2026-10-17T09:00:00", 430),
        "b": _snap(8, "ЖК после правки", "2026-10-18T09:00:00", 430),
        "keys_a": 430, "keys_b": 430, "common": 428, "only_a": 2, "only_b": 2,
        "changed_keys": 61, "unchanged": 367, "fields_n": 3, "skipped_fields": 44,
        "key_sample": 100, "dup_a": 0, "dup_b": 0, "no_key_a": 0, "no_key_b": 0,
        "fields": [
            _pair_field("price", 61, 14.25,
                        [("1203", "101365000", "103006800"),
                         ("1477", None, "9800000")], 59),
            _pair_field("deadline", 12, 2.8,
                        [("88", "3 кв. 2027", "4 кв. 2027")], 11),
            _pair_field("status", 0, 0.0)],
        "fields_only_a": ["old_link"], "fields_only_b": ["yandex_rating"],
        "only_a_keys": ["4101", "4102"], "only_b_keys": ["4210", "4211"],
        "notes": ["написания сравниваются строками: 100 и 100.0 — разные",
                  "полей пересчитано 3, ещё 44 пропущены по пределу"]}

# цифры взяты из живого прохода по housing_complexes: 42 комплекса «ГК Самолет»,
# из них 21 стоят дороже двадцати миллионов — ровно тот ответ, что даёт лестница
SEG_MEASURE = {"ok": True, "id": 1, "name": "самолет дороже двадцати",
               "table": "housing_complexes", "db": "redcat", "match": "AND",
               "describe": "developer_name равно «ГК Самолет» и"
                           " min_price_apartments больше «20000000»",
               "conditions": 2, "sample_limit": 20, "rows": 430, "matched": 21,
               "share": 4.9, "took_ms": 90,
               "sql": "SELECT COUNT(*) FROM \"housing_complexes\" WHERE"
                      " \"developer_name\" = ? AND"
                      " CAST(\"min_price_apartments\" AS REAL) > ?",
               "params": ["ГК Самолет", 20000000.0],
               "columns": ["id", "name", "developer_name"],
               "samples": [{"id": 12, "name": "Большое Юрлово",
                            "developer_name": "ГК Самолет"},
                           {"id": 40, "name": "Химки Парк",
                            "developer_name": "ГК Самолет"}],
               "samples_truncated": True,
               "ladder": [{"n": 1, "text": "developer_name равно «ГК Самолет»",
                           "matched": 42, "drop": 388, "cuts": False},
                          {"n": 2, "text": "min_price_apartments больше"
                                            " «20000000»", "matched": 21,
                           "drop": 21, "cuts": False}],
               "notes": ["считана вся таблица: строк 430",
                         "числовые сравнения считаются числами, а не"
                         " строками"]}

SEG_OVERLAP = {"ok": True, "table": "housing_complexes", "db": "redcat",
               "rows": 430, "a_n": 42, "b_n": 121, "both": 21, "only_a": 21,
               "only_b": 100, "union": 142, "neither": 288, "jaccard": 14.8,
               "took_ms": 120,
               "a": {"name": "самолет", "describe": "developer_name равно"
                                                    " «ГК Самолет»"},
               "b": {"name": "дорогое", "describe": "min_price_apartments"
                                                   " больше «20000000»"},
               "columns": ["id", "name"],
               "samples": [{"id": 12, "name": "Большое Юрлово"},
                           {"id": 40, "name": "Химки Парк"}],
               "samples_truncated": True,
               "notes": ["в пересечении 21 строка: доля от объединения —"
                         " 14,8%"]}

PANELS = {
    "depsPanel": (DEPS, ("ключ: developer_name",
                         "нарушено: в 64 группах больше одного значения",
                         "ГК Самолет» — 42 значения",
                         "Большое Юрлово",
                         "ещё 17 обрезаны")),
    "pairPanel": (PAIR, ("было: ЖК до правки · 2026-10-17 09:00",
                         "стало: ЖК после правки · 2026-10-18 09:00",
                         "ключ: id",
                         "сдвинулось строк: 61",
                         "общих: 428",
                         "полей пересчитано: 3",
                         "101365000",
                         "103006800",
                         "пусто",
                         "… ещё 59",
                         "появились во втором: yandex_rating",
                         "только в первом снимке: old_link",
                         "4101")),
    "scalePanel": (SCALE, ("min_price_apartments", "две популяции",
                           "идентификатор")),
    "uniquePanel": (UNIQUE, ("uuid", "годится в ключ", "мало вариантов")),
    "formatsPanel": (FORMATS, ("целое число", "дата через точки")),
    "holesPanel": (HOLES, ("apartment_type_data", "98")),
    "dupPanel": (DUPS, ("u-1", "ключ: uuid")),
    "profilePanel": (PROFILE, ("101365000",)),
    "hygienePanel": (HYGIENE, ("ОOO «СЗ “Гродненская 18”»",
                               "латиница и кириллица слитно: 2",
                               "два пробела подряд внутри: 5",
                               "с замечаниями: 3",
                               "Ленинский городской округ")),
    "segMeasurePanel": (SEG_MEASURE, ("сегмент: самолет дороже двадцати",
                                      "developer_name равно «ГК Самолет»",
                                      "попало: 21", "доля таблицы: 4,9%",
                                      "отрезано",
                                      "Большое Юрлово",
                                      "показаны 2 строки из 21",
                                      "числовые сравнения")),
    "segOverlapPanel": (SEG_OVERLAP, ("первый: самолет", "второй: дорогое",
                                      "в обоих: 21", "только в первом: 21",
                                      "ни в одном: 288",
                                      "от объединения: 14,8%",
                                      "условия первого: developer_name",
                                      "примеры строк из пересечения")),
}

NODE = """
const fs = require('fs');
const vm = require('vm');
const el = () => ({style: {}, dataset: {}, classList: {add() {}, remove() {},
  toggle() {}, contains() { return false; }}, innerHTML: '', textContent: '',
  value: '', checked: false, children: [], appendChild() {}, remove() {},
  setAttribute() {}, getAttribute() { return null; }, addEventListener() {},
  removeEventListener() {}, click() {}, focus() {}, blur() {},
  querySelector() { return null; }, querySelectorAll() { return []; },
  closest() { return null; }, insertAdjacentHTML() {}, scrollIntoView() {}});
const document = {getElementById: el, querySelector: el,
  querySelectorAll: () => [], addEventListener() {}, createElement: el,
  createDocumentFragment: el, body: el(), documentElement: el(),
  head: el(), title: '', cookie: ''};
const store = {getItem: () => null, setItem() {}, removeItem() {}, clear() {}};
const sandbox = {console, document, window: {addEventListener() {},
  location: {hash: '', pathname: '/', search: ''}, localStorage: store,
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  fetch: () => Promise.resolve({}), confirm: () => false, alert() {}},
  localStorage: store, location: {hash: '', pathname: '/', search: ''},
  setTimeout, clearTimeout, setInterval: () => 0, clearInterval() {},
  fetch: () => Promise.resolve({}), navigator: {userAgent: 'node'},
  encodeURIComponent, decodeURIComponent, JSON, Math, Date, RegExp,
  Intl, Blob: function () {}, URL: function () {}, URLSearchParams,
  requestAnimationFrame: () => 0};
sandbox.globalThis = sandbox;
sandbox.self = sandbox;
const source = fs.readFileSync(process.argv[2], 'utf8');
const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
vm.createContext(sandbox);
try {
  vm.runInContext(source, sandbox, {filename: 'lab.js'});
} catch (e) {
  console.log(JSON.stringify({fatal: String(e && e.message || e)}));
  process.exit(0);
}
const out = {};
for (const [name, payload] of cases) {
  try {
    sandbox.__payload = payload;
    out[name] = String(vm.runInContext(name + '(__payload)', sandbox,
                                       {filename: 'panel.js'}));
  } catch (e) {
    out[name] = {error: String((e && e.message) || e)};
  }
}
console.log(JSON.stringify(out));
"""


def _panels_source():
    """Скрипт экрана без загрузки: панели — чистые функции, им хватает ответа."""
    body = LAB.read_text(encoding="utf-8")
    source = max((s for s in SCRIPT.findall(body) if s.strip()), key=len)
    cut = source.rindex(BOOT)
    assert cut > 0, "не найден старт экрана — обрезать скрипт негде"
    return source[:cut]


def _render(js, tmp: Path, panels=None):
    panels = panels or PANELS
    script = tmp / "lab_body.js"
    script.write_text(js, encoding="utf-8")
    cases = tmp / "cases.json"
    cases.write_text(json.dumps([[name, payload]
                                 for name, (payload, _) in panels.items()]),
                     encoding="utf-8")
    runner = tmp / "run.js"
    runner.write_text(NODE, encoding="utf-8")
    done = subprocess.run(["node", str(runner), str(script), str(cases)],
                          capture_output=True, text=True, timeout=120,
                          encoding="utf-8", errors="replace")
    assert done.returncode == 0, (done.stderr or done.stdout)[:1500]
    got = json.loads(done.stdout.strip().splitlines()[-1])
    assert "fatal" not in got, f"скрипт страницы не исполняется: {got['fatal']}"
    return got


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    return _render(_panels_source(), tmp_path_factory.mktemp("panels"))


def test_every_panel_returns_html(rendered):
    """Панель вызвана на настоящем ответе: ни одна не кончилась исключением."""
    for name in PANELS:
        value = rendered[name]
        assert isinstance(value, str), f"{name}: {value}"
        assert len(value) > 100, f"{name} вернула пустой огрызок"


@pytest.mark.parametrize("name", sorted(PANELS))
def test_the_panel_shows_what_the_answer_says(name, rendered):
    """Имена полей и вердикты из ответа дошли до строки, а не потерялись в шаблоне."""
    html = rendered[name]
    for needle in PANELS[name][1]:
        assert needle in html, f"{name}: в разметке нет «{needle}»"


def test_a_panel_that_cannot_count_says_why(tmp_path):
    """Ответ без посчитанного рисуется с объяснением, а не пустым местом.

    У «🧼 Гигиены» три таких случая: таблицы нет, в таблице нет ни одной
    строки, и таблица вся из чисел. Экран обязан показать причину — иначе
    человек думает, что кнопка не нажалась.
    """
    broken = {"ok": False, "table": "numbers_only", "rows": 0, "fields": [],
              "fields_n": 0, "skipped_fields": 0, "numeric_n": 7,
              "clean_n": 0, "dirty_n": 0, "totals": {}, "sql": "", "notes": [],
              "reason": "в таблице нет ни одного текстового поля: искать мусор"
                        " в написании негде", "reason_kind": "no_text"}
    got = _render(_panels_source(), tmp_path, {"hygienePanel": (broken, ())})
    html = got["hygienePanel"]
    assert "нет ни одного текстового поля" in html
    assert "numbers_only" in html, "имя таблицы пропало даже при отказе"
    assert "fieldlink" not in html, "на отказе нечего показывать по полю"


def test_the_unique_key_is_named_on_screen(tmp_path):
    """По уникальному ключу «зависит» выходит на всех полях — экран не молчит.

    Живой замер: `housing_complexes` по `id` — 430 групп на 430 строк, 17 полей
    с вердиктом «зависит», 0 нарушено. Таблица выглядит как полный порядок,
    хотя проверено в ней ровно ничего: группа — одна строка.
    """
    got = _render(_panels_source(), tmp_path, {"depsPanel": (DEPS_UNIQUE, ())})
    html = got["depsPanel"]
    assert "ключ уникален" in html, "тривиальный ответ не назван тривиальным"
    assert "Проверка интересна на повторяющемся ключе" in html
    assert "нарушено: 0" in html


def test_the_deps_refusal_shows_the_reason(tmp_path):
    """Отказ по зависимостям тоже рисуется: причина и имя поля на месте."""
    broken = {"ok": False, "table": "apartments", "db": "redcat",
              "field": "city", "rows": 0, "rows_in": 0, "groups": 0,
              "targets_n": 0, "skipped_targets": 0, "unique_key": False,
              "caveat": False, "counts": {"holds": 0, "broken": 0, "empty": 0},
              "targets": [], "sql": "", "notes": [],
              "reason": "поля «city» в таблице «apartments» нет: зависимость"
                        " считается по настоящему полю",
              "reason_kind": "no_field"}
    got = _render(_panels_source(), tmp_path, {"depsPanel": (broken, ())})
    html = got["depsPanel"]
    assert "поля «city» в таблице «apartments» нет" in html
    assert "ключ: city" in html, "имя поля пропало даже при отказе"
    assert "fieldlink" not in html, "на отказе нечего показывать по полю"


def test_a_still_pair_is_said_still(tmp_path):
    """Два одинаковых заморозка — не пустой экран: «сдвинулось строк: 0» словами.

    Живой случай: между снимками сбор не запускался. Таблица полей есть, а
    изменений в ней ноль — без отдельной строки это читается как «кнопка не
    нажалась», тогда как это честный ответ.
    """
    still = dict(PAIR, changed_keys=0, unchanged=PAIR["common"],
                 fields=[_pair_field(f["field"], 0, 0.0) for f in PAIR["fields"]],
                 only_a=0, only_b=0, only_a_keys=[], only_b_keys=[])
    html = _render(_panels_source(), tmp_path, {"pairPanel": (still, ())})[
        "pairPanel"]
    assert "сдвинулось строк: 0" in html
    assert "ни одно пересчитанное" in html
    assert "пропало строк" not in html, "нулевые приходы показывать нечего"


def test_the_pair_refusal_shows_why(tmp_path):
    """Отказ по паре рисуется на месте: причина и пустые подписи снимков."""
    broken = {"ok": False, "reason_kind": "no_snapshot",
              "reason": "снимка с id=42 в базе лаборатории нет: сначала снимите",
              "a": {}, "b": {}, "key_field": None, "keys_a": 0, "keys_b": 0,
              "common": 0, "only_a": 0, "only_b": 0, "changed_keys": 0,
              "unchanged": 0, "fields_n": 0, "skipped_fields": 0, "fields": [],
              "fields_only_a": [], "fields_only_b": [], "only_a_keys": [],
              "only_b_keys": [], "sql": "", "notes": [], "key_sample": 100,
              "dup_a": 0, "dup_b": 0, "no_key_a": 0, "no_key_b": 0}
    html = _render(_panels_source(), tmp_path, {"pairPanel": (broken, ())})[
        "pairPanel"]
    assert "снимка с id=42" in html
    assert "было: ?" in html, "отказ должен выглядеть как отказ, а не как снимок"
    assert "<tbody>" not in html, "на отказе таблицы полей быть не должно"


def test_the_condition_that_cut_everything_is_named(tmp_path):
    """Условие, отрезавшее до нуля, названо на экране, а не спрятано в цифру.

    Ради этого лестница и считается: человек хочет знать, какое из условий
    опустошило сегмент. Живой случай — «Самолет» и «договорная» ценой: по
    числовому сравнению не остаётся ни одной строки.
    """
    empty = dict(SEG_MEASURE, matched=0, share=0.0, samples=[],
                 samples_truncated=False,
                 ladder=[{"n": 1, "text": "developer_name равно «ГК Самолет»",
                          "matched": 42, "drop": 388, "cuts": False},
                         {"n": 2, "text": "price равно «договорная»",
                          "matched": 0, "drop": 42, "cuts": True}])
    html = _render(_panels_source(), tmp_path,
                   {"segMeasurePanel": (empty, ())})["segMeasurePanel"]
    assert "до нуля" in html, "условие, убившее сегмент, не названо"
    assert "попало: 0" in html
    assert "примеры попавших строк" not in html, "пустому сегменту нечего" \
        " показывать в примерах"


def test_the_or_segment_says_the_ladder_does_not_apply(tmp_path):
    """При связке «или» лестница не считается: экран говорит это словами."""
    ors = dict(SEG_MEASURE, match="OR", ladder=[], conditions=2)
    html = _render(_panels_source(), tmp_path,
                   {"segMeasurePanel": (ors, ())})["segMeasurePanel"]
    assert "только при связке «и»" in html


def test_the_segment_refusal_shows_why(tmp_path):
    """Отказ по сегменту рисуется на месте: причина, имя и таблицы полей нет."""
    broken = {"ok": False, "reason_kind": "broken", "id": 3,
              "name": "после пересборки", "table": None, "db": None,
              "match": "AND", "describe": "", "conditions": 2, "rows": 0,
              "matched": 0, "share": None, "ladder": [], "samples": [],
              "columns": [], "params": [], "sql": "", "notes": [],
              "reason": "таблицы «offers» в базе «redcat» нет: сегмент сохранён"
                        " по схеме, которой больше нет"}
    html = _render(_panels_source(), tmp_path,
                   {"segMeasurePanel": (broken, ())})["segMeasurePanel"]
    assert "таблицы «offers» в базе «redcat» нет" in html
    assert "сегмент: после пересборки" in html, "имя сегмента теряется на отказе"
    assert "<tbody>" not in html, "на отказе примеров быть не должно"
    assert "доля таблицы" not in html, "доля без строк — выдуманное число"


def test_the_check_itself_can_fail(tmp_path):
    """Проверка не декорация: та же поломка, из-за которой она написана, ловится.

    Тернарное условие, разорванное на две строки внутри `${…}`, `node --check`
    пропускает — оно синтаксически честно. Здесь его ловит вызов панели, и
    именно так, как это случилось в браузере.
    """
    good = '`<td class="num">${cnt(f.below)}</td>`'
    broken = ('`<td class="num">${f.below === null || f.below === undefined ? "—"`\n'
              '    + ` : nf(f.below, 0)}</td>`')
    js = _panels_source()
    assert good in js, "якорь сборки строки уехал — проверка стала декорацией"
    got = _render(js.replace(good, broken, 1), tmp_path)
    assert not isinstance(got["scalePanel"], str), \
        "разорванное условие не упало: панель проверяется не тем, чем надо"
