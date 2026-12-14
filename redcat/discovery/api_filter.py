"""api_filter — фильтрация и скоринг кандидатов по логике приложения.

Почему фильтрация нужна вообще: автоматический сбор с сайта даёт десятки
URL, из них полезны два-три. Остальное — метрика, телеметрия, статика,
авторизационные ручки и «служебка», которая формально тоже JSON со
списками. Студия живёт сравнением цен и площадей, поэтому вердикт «принять»
выносит только однородность формы записей (все объекты делят один набор полей,
а не меню рядом со справочником), наличие РАСПОЗНАННЫХ семантическим словарём
core-полей (заполненных, а не просто присутствующих в схеме) и достаточный
объём выборки.

Каждое отклонённое решение сопровождается причиной по-русски — причины это
часть продукта: пользователь видит, ПОЧЕМУ эндпоинт не стал источником, и
может поправить allow-list, а не гадать.

Модуль не ходит в сеть сам: ответ кандидата передаётся снаружи в виде
структуры data = {"status", "content_type", "bytes", "json", "text"}
(ее формирует site_scan._Budget из public_get или подставляет тест).
"""
from __future__ import annotations

import json
import math
import re
from urllib.parse import urlsplit

from redcat.data import field_semantics as fs
from redcat.sources import registry as src
from redcat.sources import spec_autogen, spec_validator


# ──────────────────────────────────────────────────────────────
#  СМЫСЛОВЫЕ КОНСТАНТЫ
# ──────────────────────────────────────────────────────────────
# Категории, ради которых Студия и собирает фиды. Без них запись — справочник.
CORE_CATEGORIES = frozenset({
    "price", "price_per_unit", "area", "rooms", "complex", "developer",
    "floors_total", "floors", "building", "deadline", "date", "status",
    "decoration",
})

# Порог скора для «accept». Обоснование: id+name есть почти у любого JSON-списка
# и дают ~195 пунктов (100 + 95 при полной заполненности) — это «фоновый шум»
# любой таблицы. Чтобы перевалить за 250, кандидату нужно хотя бы одно
# заполненное core-поле (price = +90) плюс объём записей; чистые словари и
# служебные ручки остаются ниже, живой фид квартир с ценой, площадью, комнат,
# ЖК и сроками считается на 600-900.
ACCEPT_THRESHOLD = 250.0

# Минимум записей: на 1-2 записях словарь field_semantics не проголосует,
# а derived-формулы не верифицируются — принимать такой фид вслепую нельзя.
MIN_RECORDS = 3

PAGINATION_BONUS = 15.0     # detect_pagination подтвердил сдвиг страниц
PENALTY_THIN_CORE = 25.0    # какое-то core-поле заполнено < чем наполовину
PENALTY_CRITICAL = 40.0     # validate_on_sample вернул критические замечания

# Штраф за редкое core-поле платим только когда его нечем заменить:
# THICK_CORE_FILL — заполненность, при которой категория считается закрытой,
# MIN_THICK_CORE — сколько таких закрытых категорий делают источник живым.
# У паркингов/кладовок срок сдачи или отделка отсутствуют в 98 % записей — это
# признак отсутствует, а не данные потеряны; при price+area+complex фид годится.
THICK_CORE_FILL = 0.8
MIN_THICK_CORE = 2

# Однородность записей — главный признак «это выдача API, а не свалка».
# У настоящей выдачи все записи делят один набор полей (у части полей может не
# быть — опциональный признак), поэтому берём долю записей, совместимых с
# самым частым набором. Служебные payload'ы фреймворков (__NUXT_DATA__,
# __NEXT_DATA__) дают 2000+ «записей»: меню, станции метро, {label,value} —
# там общий набор лишь у половины, и никакой парсер по такому не работает.
MIN_HOMOGENEITY = 0.6
_SAMPLE_SHAPES = 200          # сколько записей смотрим на однородность

# Точный набор полей — слишком строгая мерка для живых фидов: у Яндекс-
# realty-feed десятки необязательных полей (балкон, отделка, кадастр,
# виртуальный тур), и у каждой квартиры свой набор, а выдача при этом одна.
# Поэтому если строгая мера не прошла, смотрим общее ЯДРО: поля, заполненные
# у половины записей, должны покрывать большинство ячеек выборки, а каждая
# запись — большинство ядра. У свалки меню/справочников ядро либо одно поле
# (name), либо не покрывает данные — мягкая мера её не спасает.
_SOFT_CORE_FILL = 0.5         # поле в ядре, если заполнено у половины записей
_SOFT_MIN_CORE = 3            # одно-два общих поля ядром не считаем
_SOFT_CORE_DOMINANCE = 0.6    # ядро покрывает большинство ячеек выборки
_SOFT_RECORD_COVER = 0.6      # запись «в форме», если заполняет 60 % ядра

# Служебные блоки страницы, из которых часто «получается список».
_RE_PAGE_PAYLOAD = re.compile(
    r"(__NUXT_DATA__|__NUXT__|__NEXT_DATA__|window\.__INITIAL_STATE__)", re.I)

# Статика/медиа по расширению пути. .html НЕ отвергаем безусловно:
# страница может нести __NEXT_DATA__/JSON-LD, это проверяется по содержимому.
_STATIC_EXT = frozenset({
    ".js", ".mjs", ".css", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
    ".ico", ".woff", ".woff2", ".ttf", ".eot", ".otf", ".map", ".mp4", ".webm",
    ".avi", ".mov", ".pdf", ".zip", ".gz", ".rar",
})

# Телеметрия/антибот/служебные ручки. Они даже выглядят как API, но данных
# о недвижимости там нет никогда.
_RE_TELEMETRY = re.compile(
    r"(mc\.yandex|metrika|google-analytics|googletagmanager|/beacon|/collect"
    r"|/track|/event|/log(\?|$|/)|/metrics|/health|/ping|/version"
    r"|/telemetry|sentry|/captcha|/qrator|/status(\?|$))", re.I)

# Auth/личный контекст: туда просят cookie/логин, а Студия работает только
# публичными GET'ами — такой источник обречён на пустой сбор.
_RE_AUTH = re.compile(
    r"(/login|/auth|/token|/session|/me(\?|$|/)|/profile|/signin)", re.I)

# Антибот-челлендж в ТЕЛЕ ответа при 200: сайт вежливо отдал страницу
# проверки, а не данные.
_RE_CHALLENGE = re.compile(
    r"(cf-chl|challenge-platform|just a moment|__qrator|qrator|hcaptcha"
    r"|recaptcha|доступ ограничен|access denied|activate javascript)", re.I)


def _path_ext(url: str) -> str:
    path = (urlsplit(url).path or "").lower()
    m = re.search(r"([a-z0-9]{2,5})$", path)
    return ("." + m.group(1)) if m else ""


def same_site(url: str, site_host: str, allowed_hosts=()) -> bool:
    """Свой ли хост: www-префикс не в счёт.

    Поддомены своего домена — свои: API живёт на api.site.ru, картинки на
    cdn.site.ru, и запрос туда остаётся запросом к тому же сайту. Обратное не
    верно (site.ru при скане api.site.ru — уже другой хост). allowed_hosts
    по-прежнему ловит API на совсем другом домене.
    """
    host = (urlsplit(url).hostname or "").lower()
    site = (site_host or "").lower()
    if site.startswith("www."):
        site = site[4:]
    if host.startswith("www."):
        host = host[4:]
    if host and site:
        if host == site:
            return True
        # site обязан быть доменом (не «ru»): host.endswith(".ru") иначе
        # сделал бы своим весь TLD.
        if "." in site and host.endswith("." + site):
            return True
    for a in allowed_hosts or ():
        a = str(a).lower().strip()
        if a and (host == a or host.endswith("." + a)):
            return True
    return False


def precheck_reasons(url: str, *, host_ok: bool, robots_blocked: bool) -> list:
    """Отсев ДО всякого запроса — дешевле и вежливее, чем лупить GET'ом."""
    reasons: list = []
    if not host_ok:
        reasons.append("чужой хост: вне same-site и не в allow-list — "
                       "туда не ходим")
    if robots_blocked:
        reasons.append("robots.txt запрещает этот путь (Disallow) — "
                       "уважаем волю сайта")
    ext = _path_ext(url)
    if ext in _STATIC_EXT:
        reasons.append(f"статика/медиа ({ext}) — это файл, а не данные")
    if _RE_TELEMETRY.search(url):
        reasons.append("аналитика/телеметрия/служебная ручка — "
                       "данных недвижимости там нет")
    if _RE_AUTH.search(url):
        reasons.append("auth/личный контекст — требуется логин, "
                       "а мы работаем только публичными GET")
    return reasons


# ──────────────────────────────────────────────────────────────
#  ИЗВЛЕЧЕНИЕ ЗАПИСЕЙ
# ──────────────────────────────────────────────────────────────
def extract_records(content, raw, url: str):
    """(список dict-записей, черновик спека) или ([], черновик) при провале.

    Черновик берём из suggest_spec — тот же движок, что и у ручного пробника,
    чтобы причины отказа и будущий спек говорили на одном языке.
    """
    draft = src.suggest_spec(
        url, content if isinstance(content, (dict, list)) else raw)
    records: list = []
    if isinstance(content, (dict, list)):
        records = spec_autogen._records_of(
            content, tuple(draft.get("data_path") or ()))
    elif raw is not None:
        spec_obj, _ = spec_validator.to_spec(draft)
        if spec_obj is not None:
            try:
                parsed = src.parse_payload(raw, spec_obj)
                items = parsed.get("items") or []
                records = items if isinstance(items, list) else []
            except Exception:  # noqa: BLE001 — не разобралось = не фид
                records = []
    return [r for r in records if isinstance(r, dict)], draft


def fill_rates(flats: list, cats: dict):
    """(base-скор, core-категории, минимальная заполненность core, сытые core).

    Ценность категории меряет ЛУЧШЕЕ её поле: фид может нести и price, и
    price_per_sqm, и price_rub — складывать их подряд нельзя, иначе скор
    растёт от ширины схемы, а не от ценности данных. Без этой меры любой
    wide-справочник из 40 колонок переваливал за порог сам.

    «Сытая» категория — та, где хотя бы одно поле заполнено в THICK_CORE_FILL
    и больше строк. Нужна для того, чтобы один редкий необязательный признак
    (срок сдачи у паркингов, отделка у кладовок) не перечёркивал живой фид:
    категория закрыта другим полем — данных достаточно.
    """
    n = max(len(flats), 1)
    best: dict = {}
    for field, cat in cats.items():
        filled = sum(1 for x in flats
                     if x.get(field) not in (None, "", "null")) / n
        if filled > best.get(cat, -1.0):
            best[cat] = filled
    base = sum(fs.priority_of(c) * f for c, f in best.items())
    core_found = sorted(c for c in best if c in CORE_CATEGORIES)
    core_min = min((best[c] for c in core_found), default=None)
    core_thick = sum(1 for c in core_found if best[c] >= THICK_CORE_FILL)
    return base, core_found, core_min, core_thick


def _framework_payload_hint(data, raw) -> bool:
    """Откуда взялся список: из API или из служебного блока страницы."""
    text = (data or {}).get("text") or ""
    if text and _RE_PAGE_PAYLOAD.search(text):
        return True
    if raw:
        try:
            head = bytes(raw).decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001 — не разберётся = не подтвердим
            return False
        return bool(_RE_PAGE_PAYLOAD.search(head))
    return False


def _spread(items: list, limit: int) -> list:
    """Равномерная выборка, а не «первые N»: в payload'е страницы блоки
    разных сущностей идут подряд, и головной отрезок показал бы однородность
    там, где её нет."""
    n = len(items)
    if n <= limit:
        return list(items)
    step = n / float(limit)
    return [items[int(i * step)] for i in range(limit)]


def shape_homogeneity(flats: list) -> float:
    """Доля записей, совместимых с общей формой выдачи (0..1).

    Строгая мера: набор полей доминирующей формы лежит в записи либо запись
    лежит в нём — у части квартир нет паркинга, у части есть, это одна выдача.
    Если строгая не прошла (в живых фидах необязательные поля дают у каждой
    записи свой точный набор), берём мягкую: долю записей, заполняющих
    большинство общего ядра полей. Ядро обязано быть не из одного поля и
    покрывать большинство ячеек — иначе это свалка разных сущностей.
    """
    if not flats:
        return 0.0
    keysets = [frozenset(f.keys()) for f in flats[:_SAMPLE_SHAPES]]
    counts: dict = {}
    for ks in keysets:
        counts[ks] = counts.get(ks, 0) + 1
    if not counts:
        return 0.0
    dominant = max(counts, key=lambda k: (counts[k], -len(k)))
    n = len(keysets)
    same = sum(1 for ks in keysets if dominant <= ks or ks <= dominant)
    exact = same / n
    if exact >= MIN_HOMOGENEITY:
        return exact

    field_fill: dict = {}
    for ks in keysets:
        for field in ks:
            field_fill[field] = field_fill.get(field, 0) + 1
    core = {f for f, filled in field_fill.items()
            if filled >= n * _SOFT_CORE_FILL}
    slots = sum(field_fill.values())
    core_dominance = (sum(field_fill[f] for f in core) / slots) if slots else 0.0
    if len(core) < _SOFT_MIN_CORE or core_dominance < _SOFT_CORE_DOMINANCE:
        return exact
    covered = sum(1 for ks in keysets
                  if len(core & ks) >= _SOFT_RECORD_COVER * len(core))
    return max(exact, covered / n)


# ──────────────────────────────────────────────────────────────
#  ОСМОТР КАНДИДАТА
# ──────────────────────────────────────────────────────────────
def inspect_candidate(cand: dict, data, *, host_ok: bool = True,
                      robots_blocked: bool = False) -> dict:
    """Вердикт по одному кандидату.

    cand — {"url", "source", опционально "content"/"raw" с уже готовым телом};
    data   — ответ из budget.probe(...) или None (не запрашивался).
    Возвращает готовую запись для вывода + служебный _ctx для finalize.
    """
    url = cand["url"]
    entry = {
        "url": url,
        "source": cand.get("source", ""),
        "status": (data or {}).get("status", 0),
        "content_type": (data or {}).get("content_type", ""),
        "records": 0, "categories": [], "core": [], "homogeneity": 0.0,
        "score": 0.0, "verdict": "reject", "reasons": [],
    }

    reasons = precheck_reasons(url, host_ok=host_ok,
                               robots_blocked=robots_blocked)
    if reasons:
        entry["reasons"] = reasons
        return entry

    # Ключ "content" ставит site_scan._Collector для кандидатов, чьё тело уже
    # на руках (embedded JSON главной, снимок XHR из браузера): им не нужен
    # probe, и «бюджет исчерпан» к ним неприменим.
    if "content" not in cand and data is None:
        entry["reasons"] = ["бюджет сканирования исчерпан — "
                            "эндпоинт не проверялся"]
        return entry
    # Кандидат уже содержит тело (embedded JSON, снимок XHR из браузера) —
    # запрос не делался, считаем ответ условно успешным.
    if data is None:
        data = {"status": 200, "content_type": "text/html", "bytes": b"",
                "json": None, "text": ""}
        entry["status"] = 200

    # Что вообще у нас на руках: JSON, XML/HTML или мусор.
    if "content" in cand:
        content = cand["content"]
        raw = cand.get("raw")
        if raw is None and not isinstance(content, (bytes, bytearray)):
            raw = json.dumps(content, ensure_ascii=False).encode("utf-8")
    elif isinstance(data.get("json"), (dict, list)):
        content, raw = data["json"], data["bytes"]
    else:
        text = data.get("text") or ""
        if text.strip().startswith("<"):
            content, raw = None, data["bytes"]      # XML-фид или HTML-страница
        else:
            entry["reasons"] = ["пустой или нечитаемый ответ — "
                                "ни JSON, ни XML, ни HTML с данными"]
            return entry

    status = data.get("status", 200)
    if status in (403, 429, 503) and _RE_CHALLENGE.search(
            (data.get("text") or "")[:4000]):
        entry["reasons"] = [f"антибот-челлендж вместо данных (HTTP {status})"]
        return entry
    if status >= 400:
        entry["reasons"] = [f"эндпоинт ответил HTTP {status}"]
        return entry
    if content is None and raw is not None and _RE_CHALLENGE.search(
            bytes(raw)[:4000].decode("utf-8", errors="replace")):
        # 200 OK, но внутри страница «включите JavaScript»
        entry["reasons"] = ["антибот-челлендж вместо данных (200 OK, "
                            "в теле — страница проверки)"]
        return entry

    records, draft = extract_records(content, raw, url)
    if not records:
        entry["reasons"] = [
            "из ответа не извлекается список dict-записей: это одиночный "
            "объект, отладочный вывод или HTML-страница без встроенных данных"]
        return entry
    # Сколько записей реально увидели — даже если откажем: «0 записей» при
    # найденной выдаче читается как «сканер ничего не нашёл» и прячет причину.
    entry["records"] = len(records)

    flats = [src.flatten_record(r) for r in _spread(records, _SAMPLE_SHAPES)]
    homo = shape_homogeneity(flats)
    entry["homogeneity"] = round(homo * 100)
    if homo < MIN_HOMOGENEITY:
        where = ("в служебном payload страницы (Nuxt/Next)"
                 if _framework_payload_hint(data, raw) else "в этом списке")
        entry["reasons"] = [
            f"записи разноформенные: общий набор полей лишь у "
            f"{int(homo * 100)} % из {len(records)} — {where} лежит меню, "
            f"справочники и метки, а не выдача API; парсеру нужна однородная "
            f"коллекция одних объектов"]
        return entry
    flats = flats[:50]
    cats = spec_autogen.categories_of(flats)
    if not any(r.get(draft.get("id_field") or "id") is not None for r in records) \
            and "name" not in cats and not cats:
        entry["reasons"] = ["в записях нет ни идентификатора, ни названия, "
                            "ни единого знакомого поля — сопоставлять нечем"]
        return entry

    base, core, core_min, core_thick = fill_rates(flats, cats)
    score = base + 10.0 * math.log10(max(len(records), 1))

    # Редкое core-поле — беда только тогда, когда его нечем заменить: если две
    # и более core-категорий закрыты полями с нормальной заполненностью, это
    # необязательный признак (срок сдачи у паркинга), а не пустой источник.
    if core_min is not None and core_min < 0.5 and core_thick < MIN_THICK_CORE:
        score -= PENALTY_THIN_CORE
        entry["reasons"].append(
            f"ключевые поля заполнены лишь в {int(core_min * 100)} % записей "
            f"— штраф {PENALTY_THIN_CORE:.0f}")
    elif core_min is not None and core_min < 0.5:
        entry["reasons"].append(
            f"признак заполнен лишь в {int(core_min * 100)} % строк, но "
            f"ключевые категории закрыты другими полями — не считаем источник "
            f"пустым")

    # Критические замечания валидатора ловим на черновике — offline, без сети.
    validation = None
    try:
        validation = spec_validator.validate_on_sample(draft, raw, max_items=30)
        critical = [w for w in validation.get("warnings", [])
                    if w.get("level") == "critical"]
        if critical:
            score -= PENALTY_CRITICAL
            entry["reasons"].append(
                "валидация образца: " + "; ".join(
                    w.get("message", "") for w in critical[:2]) +
                f" — штраф {PENALTY_CRITICAL:.0f}")
    except Exception:  # noqa: BLE001 — валидатор не должен ронять разбор
        critical = []

    entry.update({
        "records": len(records),
        "categories": sorted(set(cats.values())),
        "core": core,
        "score": round(score, 1),
    })

    if not core:
        entry["reasons"].append("ни одной core-категории (цена/площадь/ЖК/"
                                "сроки...) — источник Студии бесполезен")
    if len(records) < MIN_RECORDS:
        entry["reasons"].append(
            f"записей меньше {MIN_RECORDS} — на таком образце поля "
            f"не проверить")
    if score < ACCEPT_THRESHOLD:
        entry["reasons"].append(
            f"скор {entry['score']} ниже порога {ACCEPT_THRESHOLD:.0f} "
            f"(порог отсекает словари id+name)")

    if core and len(records) >= MIN_RECORDS and score >= ACCEPT_THRESHOLD:
        entry["verdict"] = "accept"
        entry["reasons"].append(
            f"распознаны ключевые поля: {', '.join(core)}; записей: "
            f"{len(records)}; совместимых по форме: {int(homo * 100)} %")

    # служебное для finalize (удаляется до возврата наружу)
    entry["_ctx"] = {"content": content, "raw": raw, "draft": draft,
                     "data_path": tuple(draft.get("data_path") or ()),
                     "first_flat": flats[0] if flats else {},
                     "validation": validation}
    return entry


# ──────────────────────────────────────────────────────────────
#  ДЕДУПЛЕКАЦИЯ СЕМЕЙСТВ
# ──────────────────────────────────────────────────────────────
def family_key(entry: dict):
    """Одинаковый путь + одинаковый отпечаток полей + тот же data_path
    — это одна и та же выдача в разной «форме» (?page=1 / ?page=2 / &format=).
    """
    ctx = entry.get("_ctx") or {}
    path = urlsplit(entry["url"]).path
    fields = frozenset((ctx.get("first_flat") or {}).keys())
    return (path, fields, ctx.get("data_path", ()))


def dedupe(entries: list):
    """(победители по скору, проигравшие дубли). Порядок победителей — score desc."""
    ordered = sorted(entries, key=lambda e: -e["score"])
    seen: dict = {}
    winners: list = []
    dups: list = []
    for e in ordered:
        key = family_key(e)
        if key in seen:
            loser = dict(e)
            loser["verdict"] = "reject"
            loser["reasons"] = list(loser.get("reasons", [])) + [
                f"дубль формы ответа: тот же набор полей уже принят на "
                f"{seen[key]['url']} с более высоким скором"]
            dups.append(loser)
            continue
        seen[key] = e
        winners.append(e)
    return winners, dups


# ──────────────────────────────────────────────────────────────
#  ФИНАЛИЗАЦИЯ ПРИНЯТОГО: спек из spec_autogen + живая проверка пагинации
# ──────────────────────────────────────────────────────────────
def finalize(entry: dict, fetcher, key: str, title: str) -> dict:
    """Достраивает спек принятого кандидата и дописывает бонус за пагинацию.

    Для JSON оставляем исходный content (total_path/next_link угадываются
    лучше), для XML/HTML — синтетический {"data": records}: spec_autogen
    работает по словарю, а парсер фидов всё равно игнорирует data_path,
    поэтому Strategy/format/xml_record_tag возвращаем из черновика.
    """
    ctx = entry.get("_ctx") or {}
    url = entry["url"]
    draft = ctx.get("draft") or {}
    raw = ctx.get("raw")
    orig = ctx.get("content")
    # spec_autogen умеет разбирать списками только dict/list; для XML-фида
    # и HTML-страницы подставляем синтетический {"data": records}, а
    # настоящую стратегию парсинга возвращаем в спек из черновика ниже.
    is_dict_payload = isinstance(orig, (dict, list))
    content = orig if is_dict_payload else {
        "data": extract_records(None, raw, url)[0]}

    built = spec_autogen.build_spec(url, content, key=key, title=title,
                                    pagination_style="auto", fetcher=fetcher)
    spec = built["spec"]
    if not is_dict_payload:
        for field in ("parse_strategy", "format", "xml_record_tag", "parse_hint"):
            if field in draft:
                spec[field] = draft[field]
        spec["data_path"] = list(draft.get("data_path") or [])
        spec["total_path"] = list(draft.get("total_path") or [])
        spec["next_link_path"] = list(draft.get("next_link_path") or [])

    pag = (built.get("report") or {}).get("pagination") or {}
    if pag.get("paginated"):
        entry["score"] = round(entry["score"] + PAGINATION_BONUS, 1)
        entry["reasons"].append("пагинация подтверждена сравнением страниц "
                                f"(стиль {pag.get('style')})")

    try:
        validation = spec_validator.validate_on_sample(
            spec, raw if not is_dict_payload else content, max_items=30)
    except Exception:  # noqa: BLE001
        validation = ctx.get("validation")
    entry["spec"] = spec
    entry["report"] = built["report"]
    entry["validation"] = validation
    entry["key"] = spec.get("key")
    entry["title"] = spec.get("title")
    return entry


def strip_ctx(entries: list) -> list:
    """Служебный _ctx — внутренность; наружу (JSON) он не должен уезжать."""
    for e in entries:
        e.pop("_ctx", None)
    return entries
