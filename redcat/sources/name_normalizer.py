"""
Единый нормализатор названий ЖК.
================================
Один источник правды для всех скриптов (webapp, hc_aliases, fill_aliases,
match_complex_names, hc_crosscheck). Уровни сравнения — от строгого к мягкому:

  normalize(raw)   строгий ключ: «ЖК «Скай Гарден», корп. 3» → «скай гарден»
  compact          то же без пробелов: «ново переделкино» = «новопеределкино»
  phon_key(raw)    фонетический ключ (кириллица → латиница + сворачивание):
                   «Скай Гарден» = «Sky Garden», «Прайм» = «Prime»
  skeleton         только согласные — слабый признак, лишь для «кандидатов»

  canon(raw, aliases)          normalize + словарь синонимов (с цепочками)
  similarity(a, b)             (оценка 0..1, причина)
  auto_aliases(left, right)    автосопоставление двух списков названий

Проверка вручную:
    python -m redcat.sources.name_normalizer "ЖК «Скай Гарден», корпус 3" "Sky Garden"
"""
from __future__ import annotations

import html
import re
import sys
import unicodedata
from difflib import SequenceMatcher

# ──────────────────────────────────────────────────────────────
#  Шаги строгой нормализации
# ──────────────────────────────────────────────────────────────
_A, _Z = r"(?<![a-zа-я0-9])", r"(?![a-zа-я0-9])"

# Слова-типы объекта. Убираем в ЛЮБОМ месте строки, а не только в начале.
# «дом», «квартал», «клубный дом» намеренно НЕ входят: это часть названий.
_TYPE_RE = re.compile(
    _A + r"(?:жилой\s+(?:комплекс|квартал|район|массив|городок|микрорайон)"
    r"|клубный\s+(?:дом|квартал|пос[её]лок)|апарт[\s-]?комплекс|коттеджный\s+пос[её]лок|residential\s+complex"
    r"|жк|жр|мкр|микрорайон|кп)" + _Z)

# «дом «Обручева 30»», «клубный дом «The Lake»» — тип перед кавычкой не часть имени,
# а «Дом на Мосфильмовской» остаётся как есть.
_QTYPE_RE = re.compile(
    r"(?:(?:клубный|жилой|многоквартирный|элитный|апарт)\s+)?"
    r"(?:дом|квартал|комплекс|пос[её]лок|район|городок|отель|резиденция|residence)"
    r"\s*[«“„\"']")

_NUM = r"\d+[а-яa-z]?(?:[-/]\d+[а-яa-z]?)*"
_UNITS_FWD = (r"корпус[аи]?|корп|кор|к|строение|стр|литер[аы]?|лит|секция|секц|"
              r"очередь|оч|этап|фаза|позиция|поз|участок|уч|блок|башня")
_UNITS_BACK = (r"очередь|очереди|этап|фаза|секция|корпус|позиция|участок|блок|"
               r"башня|строение|литер|оч|поз|стр|корп")
_ORD_SUF = r"(?:ый|ий|ой|ая|яя|ое|ее|ые|ие|ых|й|я|е)"

# «корпус 3», «к.2», «стр. 1», «литер А1», «очередь II», «№»
_UNIT_FWD_RE = re.compile(
    _A + rf"(?:{_UNITS_FWD})\.?\s*[№#]?\s*{_NUM}" + _Z)
# «2 очередь», «2-я очередь», «1 корпус»
_UNIT_BACK_RE = re.compile(
    _A + rf"\d+(?:\s*[-–—]?\s*{_ORD_SUF})?\s*[-–—]?\s*(?:{_UNITS_BACK})\.?" + _Z)

_ORD_DIGIT_RE = re.compile(_A + rf"(\d+)(?:\s*[-–—]\s*|){_ORD_SUF}" + _Z)
_ORD_LAT_RE = re.compile(_A + r"(\d+)(?:st|nd|rd|th)" + _Z)
_ORD_WORD_RE = re.compile(
    _A + r"(перв|втор|трет|четверт|пят|шест|седьм|восьм|девят|десят)"
    r"(?:ый|ий|ой|ая|яя|ое|ее|ые|ие|ье|ья|ьи)" + _Z)
_ORD_STEM = {"перв": "1", "втор": "2", "трет": "3", "четверт": "4", "пят": "5",
             "шест": "6", "седьм": "7", "восьм": "8", "девят": "9", "десят": "10"}

# римские — только заглавные и только однозначные (иначе «MIX», «CIVIC»)
_ROMAN_RE = re.compile(
    r"(?<![A-Za-zА-Яа-яЁё0-9])(VIII|VII|III|II|IV|VI|IX)(?![A-Za-zА-Яа-яЁё0-9])")
_ROMAN = {"II": "2", "III": "3", "IV": "4", "VI": "6", "VII": "7", "VIII": "8", "IX": "9"}

_BRACKETS_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]|\{[^}]*\}")
_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]+")
_LEAD_THE_RE = re.compile(r"^the\s+")

# Визуально одинаковые буквы: латиница ↔ кириллица
_LAT2CYR = dict(zip("acepxykmtbh", "асерхукмтвн"))
_CYR2LAT_HG = {v: k for k, v in _LAT2CYR.items()}


def _fix_homoglyphs(s: str) -> str:
    """«Сkай» (латинская k внутри кириллического слова) → «Скай»."""
    def fix(m: re.Match) -> str:
        w = m.group(0)
        cyr = sum("а" <= c <= "я" or c == "ё" for c in w)
        lat = sum("a" <= c <= "z" for c in w)
        if not cyr or not lat or cyr == lat:
            return w
        table = _LAT2CYR if cyr > lat else _CYR2LAT_HG
        return "".join(table.get(c, c) for c in w)
    return _WORD_RE.sub(fix, s)


def _strip_brackets(s: str) -> str:
    """Убирает (…) […] {…}; если внутри было всё название — берёт его."""
    out = _BRACKETS_RE.sub(" ", s)
    if not re.search(r"[A-Za-zА-Яа-яЁё0-9]", out):
        inner = re.findall(r"[\(\[\{]([^)\]\}]*)[\)\]\}]", s)
        return " ".join(inner) or s
    return out


def normalize(raw) -> str | None:
    """Строгий ключ названия ЖК. None, если после чистки ничего не осталось.

    «ЖК «Скай Гарден», корпус 3»   → «скай гарден»
    «Жилой комплекс Sky  Garden (Москва)» → «sky garden»
    «Первый Измайловский»          → «1 измайловский»
    «Амбер Сити, II очередь»       → «амбер сити»
    """
    if raw is None:
        return None
    s = html.unescape(str(raw))
    s = unicodedata.normalize("NFKC", s)          # nbsp, «ｓ», лигатуры
    s = _ROMAN_RE.sub(lambda m: _ROMAN[m.group(1)], s)   # до lower()!
    s = _strip_brackets(s)
    s = _fix_homoglyphs(s.lower())
    s = s.replace("ё", "е").replace("ъ", "").replace("&", " ")
    s = _QTYPE_RE.sub(" ", s)
    s = _TYPE_RE.sub(" ", s)
    s = _UNIT_BACK_RE.sub(" ", s)
    s = _UNIT_FWD_RE.sub(" ", s)
    s = _ORD_DIGIT_RE.sub(r"\1", s)
    s = _ORD_LAT_RE.sub(r"\1", s)
    s = _ORD_WORD_RE.sub(lambda m: _ORD_STEM[m.group(1)], s)
    s = re.sub(r"[^a-zа-я0-9]+", " ", s).strip()
    s = _LEAD_THE_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip() or None


def compact(raw) -> str | None:
    """normalize без пробелов: «Ново-Переделкино» = «Новопеределкино»."""
    n = normalize(raw)
    return n.replace(" ", "") if n else None


# ──────────────────────────────────────────────────────────────
#  Фонетика: кириллица → латиница → сворачивание
# ──────────────────────────────────────────────────────────────
_CYR2LAT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n",
    "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "h", "ц": "s", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "", "ы": "y",
    "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def translit(s: str) -> str:
    return s.translate(_CYR2LAT)


def _fold_latin(t: str) -> str:
    """Свёртка латиницы к «как слышится по-русски»: sky ≈ skay, prime ≈ praim."""
    t = t.replace("ch", "§")
    for a, b in (("ph", "f"), ("ck", "k"), ("kh", "h"), ("qu", "kv"),
                 ("q", "k"), ("x", "ks"), ("w", "v")):
        t = t.replace(a, b)
    t = re.sub(r"c(?=[eiy])", "s", t).replace("c", "k").replace("§", "ch")
    t = re.sub(r"(?<![aeiouy])([aiou])([^aeiouy\s0-9])e(?=\s|$)",
               lambda m: {"a": "ei", "i": "ai", "o": "ou", "u": "yu"}[m.group(1)] + m.group(2), t)
    t = t.replace("y", "i").replace("ai", "i")
    t = re.sub(r"(?<=[^aeiou\s0-9])e(?=\s|$)", "", t)     # немое e: prime → prim
    return re.sub(r"([a-z])\1+", r"\1", t)                # rotterdam → roterdam


def latin_form(raw) -> str | None:
    """Фонетическая форма со словами: «скай гарден» → «ski garden»."""
    n = normalize(raw)
    return _fold_latin(translit(n)) if n else None


def phon_key(raw) -> str | None:
    f = latin_form(raw)
    return f.replace(" ", "") if f else None


def skeleton(raw) -> str | None:
    """Только согласные и цифры. Слабый признак — только для подсказок."""
    k = phon_key(raw)
    if not k:
        return None
    return re.sub(r"([a-z])\1+", r"\1", re.sub(r"[aeiou]", "", k))


# ──────────────────────────────────────────────────────────────
#  Синонимы
# ──────────────────────────────────────────────────────────────
def canon(raw, aliases: dict | None = None) -> str | None:
    """normalize + подстановка канона. Цепочки a→b→c проходятся до конца."""
    n = normalize(raw)
    if n is None or not aliases:
        return n
    seen = {n}
    for _ in range(8):
        nxt = aliases.get(n)
        if not nxt or nxt in seen:
            break
        seen.add(nxt)
        n = nxt
    return n


# ──────────────────────────────────────────────────────────────
#  Схожесть и автосопоставление
# ──────────────────────────────────────────────────────────────
class Name:
    """Предвычисленные формы названия — чтобы не считать их в цикле N×M."""
    __slots__ = ("raw", "norm", "compact", "lat", "phon", "skel", "digits", "sorted")

    def __init__(self, raw):
        self.raw = raw
        self.norm = normalize(raw) or ""
        self.compact = self.norm.replace(" ", "")
        self.lat = _fold_latin(translit(self.norm))
        self.phon = self.lat.replace(" ", "")
        self.skel = re.sub(r"([a-z])\1+", r"\1", re.sub(r"[aeiou]", "", self.phon))
        self.digits = tuple(re.findall(r"\d+", self.norm))
        self.sorted = " ".join(sorted(self.lat.split()))


# ──────────────────────────────────────────────────────────────
#  Оценка по токенам (взвешенное пересечение слов)
# ──────────────────────────────────────────────────────────────
# `SequenceMatcher` сравнивает СТРОКИ: «Скай Спутник» против «Скай Спутники»
# теряет треть длины, а «ЛЮЧЕ» против «Лучи» — одну букву, и то и другое
# одинаково по силе, хотя слова редкие разные. Токеновая оценка сравнивает
# МНОЖЕСТВА слов, а каждое слово взвешивает его редкостью по корпусу: шумовое
# («жилой», «дома», «residence») почти ничего не даёт в знаменателе, редкое
# («Лучи») — почти всё. Слова связываются не по строгому равенству, а по
# буквенной схожести (≥ 0,7): так живы и падежи, и опечатки.
#
# Режим по умолчанию — «letter»: поведение нормализатора не меняется, пока
# калибровка (scripts/calibrate_name_scoring.py) не покажет, что токены лучше.
_TOKEN_NOISE = frozenset("""
    dom doma domov jiloj jlaja jlye residential apartment apartments complex
    residence rezidenciya klubniy klub kvartal mikrorayon mkr city park
    apartamenty zhk
""".split())

_TOKEN_MIN_RATIO = 0.7

# веса слов по корпусу; ставится set_corpus(), пока пусто — все веса по 1
_IDF: dict = {}
_SCORING_MODE = "letter"


def set_corpus(names) -> dict:
    """Посчитать веса слов по корпусу названий и включить их в оценку.

    Корпус — правая сторона сопоставления (справочник), потому что редкость
    слова меряется именно там: «Парк» в справочнике из 1 339 названий встречается
    десятки раз и потому дёшево, «Лучи» — один раз и потому дорого.
    """
    global _IDF
    import math
    df, n = {}, 0
    for raw in names:
        x = raw if isinstance(raw, Name) else Name(raw)
        toks = {t for t in _token_list(x)}
        if not toks:
            continue
        n += 1
        for t in toks:
            df[t] = df.get(t, 0) + 1
    if not n:
        _IDF = {}
        return _IDF
    out = {}
    for t, c in df.items():
        w = 1.0 + math.log((n + 1.0) / (c + 0.5))
        out[t] = 0.25 if t in _TOKEN_NOISE else max(0.25, min(w, 6.0))
    _IDF = out
    return out


def set_scoring(mode: str) -> str:
    """letter | token | max | mean — чем оценивается «похоже, но не точно»."""
    global _SCORING_MODE
    if mode not in ("letter", "token", "max", "mean"):
        raise ValueError("неизвестный режим оценки: %s" % mode)
    _SCORING_MODE = mode
    return _SCORING_MODE


def _token_list(x: "Name") -> list:
    return [t for t in x.lat.split() if len(t) >= 2]


def token_score(a: "Name", b: "Name", idf: dict | None = None) -> float:
    """Взвешенное пересечение слов, 0..1 (Дайс по множествам с весами)."""
    weights = _IDF if idf is None else idf

    def w(t: str) -> float:
        if t in _TOKEN_NOISE:
            return 0.25                 # шумовое слово почти не весит
        return weights.get(t, 1.0)

    ta, tb = _token_list(a), _token_list(b)
    if not ta or not tb:
        return 0.0
    tot = sum(w(t) for t in ta) + sum(w(t) for t in tb)
    if tot <= 0:
        return 0.0
    used, inter = set(), 0.0
    for x in ta:
        best, bi = 0.0, -1
        for i, y in enumerate(tb):
            if i in used:
                continue
            r = 1.0 if x == y else SequenceMatcher(None, x, y).ratio()
            if r > best:
                best, bi = r, i
        if bi >= 0 and best >= _TOKEN_MIN_RATIO:
            used.add(bi)
            inter += best * w(x)
    return 2.0 * inter / tot


def _pair(a: Name, b: Name) -> tuple[float, str]:
    if not a.norm or not b.norm:
        return 0.0, "empty"
    if a.norm == b.norm:
        return 1.0, "exact"
    if a.digits != b.digits:                 # «Скай 1» ≠ «Скай 2»
        return 0.0, "digits"
    if a.compact == b.compact:
        return 0.99, "compact"
    if a.phon == b.phon and len(a.phon) >= 3:
        return 0.97, "phonetic"
    ta, tb = a.lat.split(), b.lat.split()
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if (len(short) < len(long_) and long_[:len(short)] == short
            and sum(map(len, short)) >= 4):
        # Защита от опасных склеек: если «Спутник» содержится
        # в «Скай Спутник», это НЕ то же самое. Требуем, чтобы
        # разница в длине была небольшой (≤ 2 символа) — тогда
        # это, скорее всего, «ЖК» или «корпус». Иначе — отказ.
        diff_len = len(long_) - len(short)
        if diff_len <= 2:
            return 0.86, "contains"
        # Разница большая — игнорируем эту пару для auto-match.
        # Через hc_aliases.json её всё равно можно задать вручную.
        return 0.5, "contains-too-far"
    lit = max(SequenceMatcher(None, a.lat, b.lat).ratio(),
              SequenceMatcher(None, a.sorted, b.sorted).ratio())
    if _SCORING_MODE == "letter":
        score, how = lit, "fuzzy"
    else:
        tok = token_score(a, b)
        if _SCORING_MODE == "token":
            score, how = tok, "tokens"
        elif _SCORING_MODE == "mean":
            score, how = (lit + tok) / 2.0, "letter+tokens"
        else:                                    # "max"
            score, how = max(lit, tok), ("tokens" if tok > lit else "fuzzy")
    if a.skel == b.skel and len(a.skel) >= 3:
        return max(score, 0.85), "skeleton"   # только подсказка
    return score, how


def similarity(a, b) -> tuple[float, str]:
    """Схожесть двух названий: (0..1, причина)."""
    return _pair(Name(a), Name(b))


# ──────────────────────────────────────────────────────────────
#  Блокирующий индекс: кандидаты вместо полного перебора
# ──────────────────────────────────────────────────────────────
# Короткие имена («Лом», «Оне», «ДЖОЙС») теряют слишком много признаков при
# укрупнении бакетов, и их мало: для них перебор остаётся полным.
_SHORT_PHON = 8


def _trigrams(k: str) -> list:
    """Триграммы фонетической строки — ловят опечатки и вложенность.

    «хольмэйк» и «хольм» дают общие триграммы, поэтому пара доживает до
    оценки `_pair`, где решает правило вложенности, а не отбрасывается индексом.
    """
    if len(k) < 3:
        return [k] if k else []
    return [k[i:i + 3] for i in range(len(k) - 2)]


def _buckets(x: "Name") -> list:
    """Признаки имени, по которым оно попадает в бакеты кандидата.

    Собираются только те, что уже посчитаны в Name: точная форма, склеенная,
    фонетическая, скелет, слова, цифры, префикс и триграммы.
    """
    out = ["N:" + x.norm, "C:" + x.compact, "P:" + x.phon, "S:" + x.skel]
    for w in x.lat.split():
        out.append("W:" + w)
    for d in x.digits:
        out.append("D:" + d)
    if x.phon:
        out.append("p4:" + x.phon[:4])
        out.extend("T:" + t for t in set(_trigrams(x.phon)))
        # Обратный префикс: короткое имя часто начало длинного («Скай» ⊂ «Скай Гарден»)
        for n in (3, 4, 5):
            if len(x.phon) >= n:
                out.append("B%d:" % n + x.phon[:n])
    return [b for b in out if len(b) > 2]


def build_index(pool: dict) -> dict:
    """Инвертированный индекс: признак → список ключей пула."""
    idx: dict = {}
    for key, x in pool.items():
        for b in _buckets(x):
            idx.setdefault(b, [])
            lst = idx[b]
            if key not in lst:
                lst.append(key)
    return idx


# Признаки, которых самих по себе достаточно, чтобы кандидата досмотреть:
# точная/склеенная/фонетическая формы, скелет и цифры.
_STRONG_PREFIXES = ("N:", "C:", "P:", "S:", "D:")
# Сколько лучших по «редкости» кандидатов досматриваем всегда: второго видно
# быть обязано, иначе правило маржи перестанет отличать однозначную пару от
# спорной.
_KEEP_TOP = 3
# Доля общих триграмм, ниже которой схожесть `_pair` уже не может
# дать интересующего порога; и доля веса лучшего кандидата, ниже
# которой досматривать нечего. Оба подобраны измерением (см. тест).
_TRIGRAM_FLOOR = 0.22
_VOTE_FLOOR = 0.25


def _bucket_weights(index: dict) -> dict:
    """Вес бакета = 1 / число имён в нём: «прокшино» информативнее, чем «парк»."""
    return {b: 1.0 / len(lst) for b, lst in index.items() if lst}


def _trigram_index(pool: dict) -> dict:
    """Триграмма фонетической строки → имена. Нужно для гарантии полноты."""
    idx: dict = {}
    for key, x in pool.items():
        for t in set(_trigrams(x.phon)):
            idx.setdefault(t, set()).add(key)
    return idx


def candidates(x: "Name", pool: dict, index: dict, weights: dict | None = None,
               tri: dict | None = None) -> dict:
    """Подмножество пула, которое МОЖЕТ быть похоже на x.

    Полнота важнее экономии: в выборку попадают
      a) имена с сильным признаком (точная, склеенная, фонетическая форма,
         скелет, общая цифра) — они смотрятся всегда;
      b) имена, разделяющие с x не менее трети его триграмм — это нижняя граница
         схожести, ниже которой `_pair` не даёт ничего интересующего `ranked`;
      c) лучшие по редкости общих слов (на случай опечаток в середине слова);
      d) при коротком имени — весь пул.
    """
    if not x.phon or len(x.phon) <= _SHORT_PHON:
        return pool
    weights = weights or _bucket_weights(index)
    tri = tri if tri is not None else _trigram_index(pool)

    strong, votes = set(), {}
    for b in _buckets(x):
        lst = index.get(b)
        if not lst:
            continue
        w = weights.get(b, 0.0)
        if b[:2] in _STRONG_PREFIXES:
            strong.update(lst)
        for k in lst:
            votes[k] = votes.get(k, 0.0) + w
    strong.discard(x.norm)

    # (b) гарантия по общему числу триграмм
    mine = set(_trigrams(x.phon))
    # 0,22, а не треть: с третьей потерялись 118 вторых кандидатов со схожестью
    # 0,5–0,7 — их _pair считает по переставленным словам, а такие имена делят
    # меньше триграмм, чем «похожих на треть».
    need = max(2, int(len(mine) * _TRIGRAM_FLOOR))
    overlap: dict = {}
    for t in mine:
        for k in tri.get(t, ()):
            overlap[k] = overlap.get(k, 0) + 1
    keep = set(strong)
    keep.update(k for k, n in overlap.items() if n >= need and k != x.norm)

    ranked_keys = sorted(((v, k) for k, v in votes.items() if k != x.norm),
                         reverse=True)
    if ranked_keys:
        threshold = ranked_keys[0][0] * _VOTE_FLOOR
        keep.update(k for v, k in ranked_keys if v >= threshold)
        keep.update(k for v, k in ranked_keys[:_KEEP_TOP])
    keep.discard(x.norm)
    if not keep:
        return {}
    return {k: pool[k] for k in keep if k in pool}


def auto_aliases(left_names, right_names, *, min_score: float = 0.9,
                 existing: dict | None = None, margin: float = 0.05,
                 left_counts: dict | None = None, right_counts: dict | None = None,
                 count_tol: float = 0.15,
                 block: bool = True) -> dict:
    """Автосопоставление названий из двух источников.

    Возвращает {"aliases": {ключ_слева: ключ_справа},
                "suggest": [(слева, справа, score, reason)],
                "ambiguous": [(слева, [справа…])]}.

    Сильные совпадения (exact/compact/phonetic/fuzzy ≥ min_score) принимаются,
    если пара однозначна: лучший кандидат заметно лучше второго и выбор взаимный.
    Слабые (вложенность «Хольм» ⊂ «Хольм.Эйк», skeleton, fuzzy ≥ 0.75) —
    только если известны счётчики строк (left_counts/right_counts) и они
    отличаются не более чем на count_tol; пара при этом единственная с обеих
    сторон. Пара с похожим названием (≥ 0.4) и счётчиками в пределах 5% тоже
    принимается — так находятся «ВЕЙВ» ↔ «Wave»-подобные случаи.
    """
    existing = existing or {}
    L, R = {}, {}
    for n in left_names:
        x = Name(n)
        if x.norm:
            L.setdefault(x.norm, x)
    for n in right_names:
        x = Name(n)
        if x.norm:
            R.setdefault(x.norm, x)
    only_l = {k: v for k, v in L.items() if k not in R and k not in existing}
    only_r = {k: v for k, v in R.items() if k not in L}

    def cnt(counts, x: Name):
        if not counts:
            return None
        return counts.get(x.raw, counts.get(x.norm))

    def ratio(lx: Name, rx: Name) -> float | None:
        cl, cr = cnt(left_counts, lx), cnt(right_counts, rx)
        if not cl or not cr:
            return None
        return min(cl, cr) / max(cl, cr)

    l_index = build_index(only_l) if block else None
    r_index = build_index(only_r) if block else None
    l_weights = _bucket_weights(l_index) if block else None
    r_weights = _bucket_weights(r_index) if block else None
    l_tri = _trigram_index(only_l) if block else None
    r_tri = _trigram_index(only_r) if block else None

    def ranked(x: Name, pool: dict, index=None, weights=None, tri=None) -> list:
        res = []
        pool = candidates(x, pool, index, weights, tri) if index is not None else pool
        for k, y in pool.items():
            if (abs(len(x.lat) - len(y.lat)) > max(len(x.lat), len(y.lat)) * 0.5
                    and x.phon != y.phon and not y.lat.startswith(x.lat)
                    and not x.lat.startswith(y.lat)):
                continue
            s, why = _pair(x, y)
            if s >= 0.4:
                res.append((s, k, why))
        return sorted(res, reverse=True)

    fwd = {k: ranked(x, only_r, r_index, r_weights, r_tri) for k, x in only_l.items()}
    back = {k: ranked(y, only_l, l_index, l_weights, l_tri) for k, y in only_r.items()}

    def strong_ok(cands, lk_or_rk_back=False):
        s1 = cands[0][0]
        s2 = cands[1][0] if len(cands) > 1 else 0.0
        return s1 >= min_score and s1 - s2 >= margin

    out: dict[str, str] = {}
    suggest, ambiguous = [], []
    for lk, cands in fwd.items():
        if not cands:
            continue
        lx = only_l[lk]
        s1, rk, why = cands[0]
        mutual = bool(back[rk]) and back[rk][0][1] == lk and (
            len(back[rk]) < 2 or back[rk][0][0] - back[rk][1][0] >= margin)
        if strong_ok(cands) and mutual:
            out[lk] = rk
            continue
        if s1 >= min_score:                      # похожи, но неоднозначно
            ambiguous.append((lx.raw, [only_r[c[1]].raw for c in cands[:3]]))
            continue

        # слабые совпадения: подтверждаем счётчиками строк
        def near(x, pool_cands, back_side):
            res = []
            for s, k, w in pool_cands:
                other = (only_r if not back_side else only_l)[k]
                r = ratio(x, other) if not back_side else ratio(other, x)
                if r is None:
                    continue
                # Мягкие совпадения только при очень похожих счётчиках
                # и заметной схожести названий. Раньше стояло 0.4 — из-за
                # этого «Тропарево Парк» (286) и «Котельники парк» (301)
                # сливались в один ЖК, хотя это разные места в Москве.
                if ((s >= 0.85 and r >= 1 - count_tol)
                        or (s >= 0.82 and r >= 0.98)):
                    res.append((s, k, w, r))
            return res

        mine = near(lx, cands, False)
        if len(mine) == 1:
            s, k, w, r = mine[0]
            theirs = near(only_r[k], back[k], True)
            if len(theirs) == 1 and theirs[0][1] == lk:
                out[lk] = k
                continue
        if s1 >= 0.75:
            suggest.append((lx.raw, only_r[rk].raw, round(s1, 2), why))
    suggest.sort(key=lambda t: -t[2])
    return {"aliases": out, "suggest": suggest, "ambiguous": ambiguous}


# ──────────────────────────────────────────────────────────────
def explain(raw) -> dict:
    n = Name(raw)
    return {"raw": raw, "normalize": n.norm or None, "compact": n.compact or None,
            "phon_key": n.phon or None, "skeleton": n.skel or None}


if __name__ == "__main__":
    from redcat.core import safe_stdout
    safe_stdout.enable()
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(0)
    for a in args:
        print(explain(a))
    if len(args) == 2:
        print("similarity:", similarity(*args))
