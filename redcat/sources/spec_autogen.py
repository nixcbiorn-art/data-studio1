"""spec_autogen — достраивает авто-спеку до рабочей.

reg_suggest.suggest_spec угадывает пути и поля по ОДНОМУ образцу ответа.
Для «отдал ссылку — получил источник» этого мало: угаданный стиль
пагинации может не совпасть с реальным (тогда сбор молча соберёт одну и ту
же страницу N раз), derived-колонки из field_semantics.suggest_derived
предлагаются вслепую (формула может не считаться — ровно дефект
fsk/price_per_sqm из ревью), а id_field, выбранный по имени, может
оказаться не уникальным и дедуп съест половину сбора.

Модуль добавляет три вещи, которые нельзя вывести из одного ответа:

  1. Эмпирическую проверку пагинации — просим страницу 2 разными стилями
     параметров и сравниваем записи.
  2. Верификацию подсказанных словарём derived-колонок реальным счётом на
     образце + предложение consistency_checks (самосогласованность
     «цена за м² ≈ цена / площадь»).
  3. Контроль качества: уникальность id_field, заполненность required,
     соотношение total и размера страницы (узкое окно → нужен split).

В сеть модуль сам не ходит: fetcher передаётся извне (web_http_util.public_get
или браузерный fetcher). Во-первых, так он тестируется офлайн на фиктивных
страницах; во-вторых, второй сетевой слой появился бы мимо api_guard.
"""
from __future__ import annotations

import re

from redcat.data.do_formula import DataError, eval_formula
from redcat.sources.reg_normalize import dig, flatten_record
from redcat.sources.reg_suggest import PAGINATION_STYLES, suggest_spec

# Стили, перебираемые эмпирически. «plain» сюда НЕ входит: без параметров
# страницы второй запрос буквально равен первому, и вывод «пагинации нет»
# был бы ложным (на FSK именно так автодетект и врал).
CANDIDATE_STYLES = ("jsonapi", "simple", "offset", "page_only")

_EXTRA_STYLES = {
    "page_only": {"page_size_param": "", "page_number_param": "page"},
}

# Категории, без которых источник Студии бесполезен: мы сравниваем цены и
# площади. Словарь расширяется пользователем, поэтому порог смысловой,
# а не жёсткий список имён.
_CORE_CATEGORIES = ("price", "price_per_unit", "area", "rooms", "complex",
                    "developer", "floors_total", "deadline", "building")

_PROBE_PAGE_SIZE = 5          # маленький размер: быстрее и вежливее к чужому API
_MAX_RECORDS_FOR_FIELDS = 50  # больше не нужно: типы полей стабилизируются на 50


# ──────────────────────────────────────────────────────────────
#  ВСПОМОГАТЕЛЬНОЕ
# ──────────────────────────────────────────────────────────────
def _with_params(url: str, params: dict) -> str:
    """Перезаписывает query-параметры URL; `{плейсхолдеры}` не трогаем."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
    for key, value in (params or {}).items():
        if value in ("", None):
            pairs = [(k, v) for k, v in pairs if k != key]
            continue
        if any(k == key for k, _ in pairs):
            pairs = [(k, str(value)) if k == key else (k, v) for k, v in pairs]
        else:
            pairs.append((key, str(value)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(pairs), parts.fragment))


def _records_of(content, data_path) -> list:
    recs = dig(content, list(data_path)) if content is not None else None
    if isinstance(recs, dict):
        for v in recs.values():          # data-объект со вложенным списком
            if isinstance(v, list):
                recs = v
                break
    return recs if isinstance(recs, list) else []


def _records_from(content, spec: dict) -> list:
    """Записи из ответа так же, как их увидит боевой сбор.

    Для JSON это dig по data_path. Для XML/HTML-образца (bytes, str) угадать
    путь невозможно — фид живёт в дереве тегов, и `data_path` там пустой.
    Поэтому такие ответы прогоняем через тот же reg_parsers.parse_payload,
    который использует сам сборщик: xml_record_tag, parse_strategy и
    preprocess применяются честно, и автогенератор видит ровно то, что
    увидит источник. Иначе (дефект kortros) автогенератор говорил
    «записи не извлекаются» на полностью рабочем фиде.
    """
    if isinstance(content, (dict, list)):
        recs = _records_of(content, tuple(spec.get("data_path") or ()))
        if recs:
            return recs
    from redcat.sources import registry as src           # локально: без цикла импортов
    from redcat.sources import spec_validator
    spec_obj, _err = spec_validator.to_spec({**spec, "key": spec.get("key") or "probe"})
    if spec_obj is None:
        return []
    try:
        res = src.parse_payload(content, spec_obj)
    except Exception:  # noqa: BLE001 — автогенератор не падает из-за парсера
        return []
    items = res.get("items") if isinstance(res, dict) else None
    return items if isinstance(items, list) else []


def _page_fingerprint(recs: list, id_field: str) -> list:
    """Отпечаток страницы: id записей, а при их отсутствии — срез содержимого."""
    out = []
    for r in recs[:20]:
        if isinstance(r, dict):
            v = r.get(id_field) if id_field else None
            out.append(str(v) if v is not None else str(sorted(r.items()))[:120])
        else:
            out.append(str(r)[:80])
    return out


def _call_fetcher(fetcher, url: str):
    """fetcher -> (content, status). Принимает и dict-результат, и «голый» JSON."""
    res = fetcher(url)
    if isinstance(res, dict) and "content" in res:
        return res.get("content"), res.get("status")
    return res, None


# ──────────────────────────────────────────────────────────────
#  1. ЭМПИРИЧЕСКИЙ АВТОДЕТЕКТ ПАГИНАЦИИ
# ──────────────────────────────────────────────────────────────
def _page_values(style: str, psp: str, pnp: str, size: int) -> tuple:
    """Пары параметров «страница 1» и «страница 2» для стиля.

    Для offset вторая страница = смещение на размер страницы, для остальных
    = номер 2. Пустой pnp означает, что параметра номера нет — тогда сравнивать
    нечего и стиль не проверяется.
    """
    p1 = {k: v for k, v in ((psp, size), (pnp, 0 if style == "offset" else 1)) if k}
    p2 = dict(p1)
    if pnp:
        p2[pnp] = size if style == "offset" else 2
    return p1, p2


def detect_pagination(fetcher, url: str, spec: dict, notes: list,
                      base_window: int = 0, total_hint: int = None) -> dict:
    """Подбирает стиль пагинации сравнением страниц, а не по названию параметра.

    Стиль подходит, если страница 2 отдаёт ДРУГОЙ набор и размер страницы
    подчинился запросу. Если хоть один стиль вернул записи, но вторая страница
    не отличается — источник однократный: лучше собрать целиком один раз, чем
    крутить циклом одну и ту же страницу. Если записей не вернул ни один стиль
    — честный ответ «не проверено» (paginated=None), а не выдуманное «нет
    пагинации».

    Размер пробы начинается с _PROBE_PAGE_SIZE, но у части API есть минимальный
    page size (FSK на size=5 отдаёт пустой items) — если с маленькой пробой
    записей нет, повторяем тем размером, который эндпоинт сам показал в
    образце (base_window).

    total_hint — число записей, которое эндпоинт заявляет в total_path. Нужно,
    чтобы отличить «пагинации нет» от «пагинация есть, но стиль не угадан».
    """
    id_field = spec.get("id_field") or "id"
    base_url = re.sub(r"\{[^}]+\}", "", url)

    sizes = [_PROBE_PAGE_SIZE]
    bigger = min(max(base_window, 1), 50) if base_window else 0
    if bigger > _PROBE_PAGE_SIZE:
        sizes.append(bigger)

    checked = []
    for style in CANDIDATE_STYLES:
        cfg = PAGINATION_STYLES.get(style) or _EXTRA_STYLES.get(style) or {}
        psp, pnp = cfg.get("page_size_param"), cfg.get("page_number_param")
        if not pnp:
            continue
        for size in sizes:
            p1, p2 = _page_values(style, psp, pnp, size)
            try:
                c1, _ = _call_fetcher(fetcher, _with_params(base_url, p1))
                c2, _ = _call_fetcher(fetcher, _with_params(base_url, p2))
            except Exception as e:  # noqa: BLE001 — стиль не проверен, идём дальше
                notes.append({"kind": "pagination", "level": "info",
                              "text": f"стиль {style}: проба не удалась "
                                      f"({type(e).__name__})"})
                break
            r1 = _records_from(c1, spec)
            if not r1:
                continue                       # нет записей — пробуем больший размер
            r2 = _records_from(c2, spec)
            fp1 = _page_fingerprint(r1, id_field)
            fp2 = _page_fingerprint(r2, id_field)
            exact_size = abs(len(r1) - size) <= 1
            checked.append({
                "style": style, "size": size,
                "shifted": bool(fp2) and fp1 != fp2,
                "obeyed": exact_size, "exact_size": exact_size,
                "window": len(r1),
                "score": (2 if (bool(fp2) and fp1 != fp2) else 0) + (1 if exact_size else 0),
                "params": cfg})
            break

    if not checked:
        notes.append({"kind": "pagination", "level": "warn",
                      "text": "пагинацию проверить не удалось: ни одна проба "
                              "стиля не вернула записей — оставь стиль вручную "
                              "и проверь сбор на малом лимите"})
        return {"paginated": None, "checked": []}

    # Порядок CANDIDATE_STYLES — приоритет: при равных доказательствах берём
    # jsonapi (дефолт проекта), затем simple, offset, page_only.
    best = max(checked, key=lambda c: (c["score"], c["exact_size"],
                                       -CANDIDATE_STYLES.index(c["style"])))
    if not best["shifted"]:
        wide = isinstance(total_hint, int) and total_hint > best["window"] * 2
        if wide:
            # «Пагинации нет» при заявленных N >> страницы почти всегда значит
            # «стиль не угадан», а не «эндпоинт одноразовый». Объявлять
            # источник одноразовым опасно: сбор честно возьмёт одну страницу
            # и отчитается успехом, а аналитика лишится 99 % рынка.
            notes.append({"kind": "pagination", "level": "error",
                          "text": f"ни один стиль не сдвинул страницу, но "
                                  f"эндпоинт заявляет {total_hint} записей при "
                                  f"странице {best['window']}: пагинация почти "
                                  f"точно есть, просто её параметры называются "
                                  f"иначе. Стиль предложен {best['style']} — "
                                  f"задайте page_size_param/page_number_param "
                                  f"вручную (см. Network во вкладке браузера)"})
            return {"paginated": None, "checked": checked, "style": best["style"],
                    "suspicious": True}
        notes.append({"kind": "pagination", "level": "ok",
                      "text": f"пагинации нет: стиль «{best['style']}» отдаёт "
                              f"тот же набор на второй странице (размер {best['size']}) — "
                              f"источник собирается целиком"})
        return {"paginated": False, "checked": checked, "style": best["style"],
                "window": best["window"]}

    notes.append({"kind": "pagination", "level": "ok",
                  "text": f"рабочий стиль: {best['style']} "
                          f"(размер — «{best['params'].get('page_size_param') or '—'}», "
                          f"номер — «{best['params'].get('page_number_param') or '—'}»), "
                          f"страница 2 отличается от страницы 1"})
    return {"paginated": True, "checked": checked, "style": best["style"],
            "params": best["params"], "window": best["window"]}


# Имена полей, которые ОБЫЧНО означают «всего записей где-то есть».
# «size»/«per_page» сюда не входят сознательно: это размер окна, а не объём.
_TOTAL_KEY_WORDS = ("total", "totals", "totalcount", "totalelements", "totalitems",
                    "totalfound", "totalhits", "found", "foundcount", "records",
                    "recordcount", "results", "resultcount", "hits", "count",
                    "objectscount", "itemscount", "nb", "numresults")


# Ключи-кандидаты на «объём выборки». Слово «total» само по себе не значит
# «записей»: total_price — сумма денег, floors_total — этажей в доме. Такие
# поля отсекаются по подсказке ниже, а в списки записей вообще не заходим.
_TOTAL_EXCLUDE_HINTS = ("price", "cost", "amount", "sum", "value", "rub", "usd",
                        "eur", "area", "rooms", "room", "floor", "percent",
                        "rate", "year", "quarter", "month", "day", "sqm", "m2",
                        "lat", "lng", "lon", "phone", "id")


def _totals_in(obj, out: list, depth: int = 0):
    """Собирает правдоподобные «сколько всего записей» — [(значение, имя)]."""
    if depth > 6:
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            norm = re.sub(r"[^0-9a-zа-я]", "", str(key).lower())
            if not norm or any(h in norm for h in _TOTAL_EXCLUDE_HINTS):
                continue
            if any(word in norm for word in _TOTAL_KEY_WORDS):
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    out.append((value, str(key)))
                elif isinstance(value, str) and value.isdigit() and len(value) < 12:
                    out.append((int(value), str(key)))
            _totals_in(value, out, depth + 1)
    elif isinstance(obj, list):
        # Список dict-ов — это сами записи: «count» внутри квартиры к объёму
        # выборки отношения не имеет. Спускаемся только во вложенные списки.
        for value in obj[:3]:
            if isinstance(value, list):
                _totals_in(value, out, depth + 1)


def read_total(content, spec):
    """Заявленное общее число записей — по всем подходящим полям, не по одному.

    Полагаться только на spec.total_path нельзя: reg_suggest берёт ПЕРВОЕ
    попавшееся поле со «total/count», и в реальных ответах там оказывается
    счётчик текущей страницы (meta.count=25 вместо meta.total=4371). А из
    этого числа следует главный вердикт — «источник одноразовый» или «нужен
    split», — поэтому берём наибольшее из правдоподобных.
    """
    if isinstance(content, (dict, list)):
        cands: list = []
        _totals_in(content, cands)
        path = list(spec.get("total_path") or ())
        if path:
            v = dig(content, path)
            if isinstance(v, int) and not isinstance(v, bool):
                cands.append((v, ".".join(path)))
        if cands:
            return max(cands, key=lambda c: c[0])[0]
    return None


def flag_narrow_window(total, window, spec, notes: list, paginated=None) -> bool:
    """total сильно больше страницы → сбора в один заход не хватит.

    Три разных сигнала, и раньше они сваливались в одну тревогу:

      • пагинация подтверждена — это НЕ потеря данных, просто страниц много.
        Остаток риска — только если у API есть потолок offset/страниц;
      • пагинации нет (источник одноразовый) и total больше окна — сбор
        молча недосчитает рынок, это level=warn и нужен split_param;
      • страниц слишком много (>500) — даже рабочий пагинатор упрётся в
        max_pages, split_param желателен и здесь.
    """
    if not isinstance(total, int) or not window or total <= window:
        return False
    pages = -(-total // window)
    if spec.get("split_param"):
        return False
    if paginated is True:
        if pages <= 500:
            notes.append({"kind": "pagination", "level": "info",
                          "text": f"эндпоинт заявляет {total} записей, страница "
                                  f"{window} → примерно {pages} страниц. Split не "
                                  f"нужен, но проверь, нет ли у чужого API "
                                  f"потолка смещения или числа страниц"})
            return False
        notes.append({"kind": "pagination", "level": "warn",
                      "text": f"{total} записей при странице {window} — это "
                              f"{pages} страниц: сбор упрётся в max_pages. "
                              f"Добавь split_param (по ЖК/городу/дате), чтобы "
                              f"идти сегментами, а не одной длинной лентой"})
        return True
    notes.append({"kind": "pagination", "level": "warn",
                  "text": f"окно пагинации узкое: эндпоинт заявляет {total} "
                          f"записей, а страница отдаёт {window}, и ни один стиль "
                          f"пагинацию не сдвинул — без split_param (фильтр по "
                          f"ЖК/региону/дате) сбор возьмёт только первые "
                          f"{window}"})
    return True


# ──────────────────────────────────────────────────────────────
#  2. VERIFIED-DERIVED И САМОСОГЛАСОВАННОСТЬ
# ──────────────────────────────────────────────────────────────
def categories_of(flats: list) -> dict:
    """{поле → категория} по семантическому словарю (порог уверенности 0.5)."""
    try:
        from redcat.data import field_semantics as fs
    except Exception:  # noqa: BLE001 — словарь опционален
        return {}
    out: dict = {}
    for flat in flats[:_MAX_RECORDS_FOR_FIELDS]:
        for field, value in flat.items():
            if field in out:
                continue
            cat, conf, _src = fs.classify_full(field, value)
            if cat and conf >= 0.5:
                out[field] = cat
    return out


def _sanitize_formula(formula: str, fields) -> str:
    """Переписывает имена колонок в формуле так, как их увидит сборщик.

    do_formula.eval_formula делает из ключа строки re.sub(r"\\W", "_", key), а
    в самой формуле понимает только \\w-имена и точки («price.value»). Значит
    подсказанная словарём формула «floor / floors-total» — это для движка
    вычитание, а «sales-agent.category» вообще не имя. Яндекс-формат фидов
    (Kortros и компания) живёт на дефисах, и без этой подстановки такой
    источник терял ВСЕ вычисляемые колонки — проверено вживую.
    """
    out = formula or ""
    for field in sorted({f for f in fields if f}, key=len, reverse=True):
        pat = rf"(?<![\w.]){re.escape(field)}(?![\w.])"
        if re.search(pat, out):
            out = re.sub(pat, re.sub(r"\W", "_", field), out)
    return out


def verify_derived(proposed: dict, flats: list, notes: list) -> dict:
    """Оставляет только те derived-колонки, которые реально считаются.

    field_semantics.suggest_derived сопоставляет категории с полями и не
    проверяет арифметику: если в источнике price лежит «от 5 млн», а площадь — в
    другом блоке, формула формальна и колонка будет пустой во всех строках.
    Прогоняем её eval_formula на образце и требуем, чтобы число появлялось
    минимум в трети строк.
    """
    fields = {k for flat in flats[:20] for k in flat}
    keep: dict = {}
    for name, raw_formula in (proposed or {}).items():
        formula = _sanitize_formula(raw_formula, fields)
        good = tried = 0
        for flat in flats[:20]:
            row = {re.sub(r"\W", "_", k): v for k, v in flat.items()}
            try:
                value = eval_formula(formula, row)
            except DataError as e:
                notes.append({"kind": "derived", "level": "info",
                              "text": f"{name}: формула «{formula}» не прошла "
                                      f"стража формул ({e})"})
                break
            except Exception:  # noqa: BLE001
                break
            tried += 1
            if isinstance(value, (int, float)) and value == value and value > 0:
                good += 1
        else:
            if tried and good / tried >= 0.3:
                keep[name] = formula
                notes.append({"kind": "derived", "level": "ok",
                              "text": f"вычисляемая колонка {name} = "
                                      f"«{formula}» считает в "
                                      f"{int(100 * good / tried)} % строк"})
                continue
            notes.append({"kind": "derived", "level": "info",
                          "text": f"{name}: «{formula}» даёт число лишь в "
                                  f"{int(100 * good / max(tried, 1))} % строк — "
                                  f"колонку не предлагаем"})
    return keep


def suggest_consistency_checks(cats: dict, derived: dict, spec: dict,
                               notes: list) -> list:
    """consistency_checks: поле «цена за м²» должно ≈ цена / площадь.

    Аномалии ищут расхождения именно так (redcat.quality.anomalies), и если
    источник отдаёт и цену, и площадь, и свою цену за м² — сравнение
    бесплатно ловит перепутанные поля и валюту не в тех единицах.
    """
    field_of: dict = {}
    for field, cat in cats.items():
        field_of.setdefault(cat, field)
    price, area = field_of.get("price"), field_of.get("area")
    per_unit = next((n for n in (derived or {})
                     if "price" in n and any(u in n for u in ("sqm", "m2", "unit"))),
                    field_of.get("price_per_unit"))
    if not (price and area and per_unit and per_unit != price):
        return []
    checks = [{"field": per_unit, "ratio": [price, area], "tolerance": 0.15}]
    notes.append({"kind": "checks", "level": "ok",
                  "text": f"проверка самосогласованности: {per_unit} ≈ "
                          f"{price} / {area} с допуском 15 %"})
    return checks


# ──────────────────────────────────────────────────────────────
#  3. КАЧЕСТВО ПОЛЕЙ
# ──────────────────────────────────────────────────────────────
def _dig(row, path: str):
    """Значение поля `path` в записи: плоский ключ, вложенный путь или список.

    Нужен потому, что поле в спеке ищут в двух разных представлениях одной
    записи: автогенератор угадывает `id_field` по РАЗВЕРНУТОМУ dict-у
    (`flatten_record` даёт ключ «object.id» строкой), а `verify_id_field`
    проверяет его на ИСХОДНОЙ вложенной записи, где «object.id» — это
    `row["object"]["id"]`. Без приведения 26 фидов profitbase получали
    «поле «object.id» пустое в образце» при полностью рабочем пути: на сборке
    тот же ключ берётся из уже нормализованной строки и находится.
    """
    if not isinstance(row, dict) or not path:
        return None
    if path in row:
        return row[path]
    cur = row
    for part in str(path).split("."):
        while isinstance(cur, list):
            cur = next((x for x in cur if isinstance(x, dict)), None)
            if cur is None:
                return None
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def verify_id_field(records: list, spec: dict, notes: list) -> bool:
    """id_field обязан быть уникальным — иначе дедуп съедает дубликаты сбора."""
    candidate = spec.get("id_field") or "id"
    ids = [str(_dig(r, candidate)) for r in records if isinstance(r, dict)
           and _dig(r, candidate) not in (None, "")]
    if not ids:
        notes.append({"kind": "id_field", "level": "error",
                      "text": f"поле «{candidate}» пустое в образце: записи "
                              f"нельзя ни сопоставить между запусками, ни "
                              f"отдедуплицировать"})
        return False
    unique = len(set(ids)) == len(ids)
    if unique:
        notes.append({"kind": "id_field", "level": "ok",
                      "text": f"«{candidate}» уникален в образце ({len(ids)} записей)"})
    else:
        notes.append({"kind": "id_field", "level": "error",
                      "text": f"«{candidate}» НЕ уникален: "
                              f"{len(ids) - len(set(ids))} повторов из {len(ids)}. "
                              f"Выберите id_field вручную (подойдёт составной "
                              f"внешний ключ), иначе часть записей потеряется"})
    return unique


def suggest_required(cats: dict, flats: list, notes: list, limit: int = 8) -> list:
    """Core-поля, заполненные почти во всех записях образца, — в required.

    Две ловушки, из-за которых наивный отбор превращает spec в мусор
    (дефект FSK: required = areaLiving, complex.city, complex.client,
    complex.img…):

      • вложенные display-поля (`complex.city`, `complex.img`) класс
        field_semantics узнаёт по КОРНЕВОМУ слову, поэтому «city» внутри ЖК
        выглядит как категория complex, а картинка — как данные. В required
        им не место: это не атрибуты записи, а части связанного объекта;
      • в одну категорию попадают пять синонимов (price, price_rub,
        bargain_terms_price…). Обязательным достаточно одного самого короткого
        — иначе проверка «заполнены все» валится на самом декларативном.
    """
    if not flats:
        return []
    threshold = max(1, int(0.9 * len(flats)))

    def filled(field: str) -> bool:
        return sum(1 for x in flats
                   if x.get(field) not in (None, "", "null")) >= threshold

    best_by_cat: dict = {}
    for field, cat in cats.items():
        if cat not in _CORE_CATEGORIES or "." in field or not filled(field):
            continue
        prev = best_by_cat.get(cat)
        if prev is None or len(field) < len(prev):
            best_by_cat[cat] = field
    out = sorted(best_by_cat.values())[:limit]
    if out:
        notes.append({"kind": "required", "level": "ok",
                      "text": "обязательные поля (заполнены почти везде): "
                              + ", ".join(out)})
    return out


# ──────────────────────────────────────────────────────────────
#  ГЛАВНАЯ ТОЧКА
# ──────────────────────────────────────────────────────────────
def _name_like_key(flats: list) -> str:
    """Первое поле-название, которое РЕАЛЬНО есть в записях."""
    for rec in flats[:30]:
        if not isinstance(rec, dict):
            continue
        for key, value in rec.items():
            if value in (None, "", [], {}):
                continue
            last = str(key).lower().rsplit(".", 1)[-1].replace("-", "_")
            if last in ("name", "title", "caption", "headline", "subject",
                        "complex_name", "offer_name") or last.endswith(("_name",
                                                                        "_title")):
                return str(key)
    return ""


def _fill_missing_field_guesses(spec: dict, flats: list,
                               notes: list = None) -> None:
    """Дозаполняет поля spec по РЕАЛЬНО извлечённым записям.

    Нужно для XML/HTML-фидов: reg_suggest.suggest_spec для байтового образца
    возвращает спеку ещё до блока угадывания полей (он работает со списком
    dict-ов, которого у него нет). В результате xml-источник получал
    id_field="id" при том, что в фиде есть <offer id="…">, и пустой
    numeric_fields — аналитика по такому источнику не строится. Здесь записи
    уже извлечены настоящим парсером, поэтому словарь полей имеет смысл.

    Только пропущенные ключи: угаданное reg_suggest не перезаписываем.

    Проверяет, что угаданное поле-id/имя есть в образце. Словарь
    `field_semantics.suggest_spec_fields` на случай «никакой id-подобный столбец
    не распознан» отдаёт литеру «id» — и 36 из 178 фидов получали спек с пустым
    идентификатором (`<flat flat_id="…">`, `<offer internal-id="…">`), то есть
    спек без дедупликации при рабочей выгрузке. Такое угаданное поле меняется на
    настоящее из записей; если настоящего нет — остаётся пустым, чтобы человек
    в hub вписал сам, а не получил уверенно неправильное «id».
    """
    need = [k for k in ("id_field", "name_field", "numeric_fields",
                        "group_fields", "track_fields", "positive_fields")
            if not spec.get(k)]
    if not need:
        return
    try:
        from redcat.data import field_semantics as fs
        guessed = fs.suggest_spec_fields(flats)
    except Exception:  # noqa: BLE001 — без словаря живём на том, что есть
        return
    for key in need:
        value = guessed.get(key)
        if not value:
            continue
        # id в роли названия — не название. Словарь так делал, когда среди
        # колонок не находилось ни одного name/title; колонка «name» затем
        # показывала номер записи. Пробуем найти настоящее имя по записям,
        # иначе оставляем роль пустой.
        if key == "name_field" and value == spec.get("id_field"):
            alt = _name_like_key(flats)
            if alt == spec.get("id_field"):
                alt = ""
            if notes is not None:
                notes.append({
                    "kind": "fields", "level": "info" if alt else "warn",
                    "text": ("словарь предложил id в роли названия — взято "
                             "«%s» из самих записей" % alt if alt else
                             "словарь предложил id в роли названия — поле "
                             "названия не найдено, оставлено пустым"),
                })
            if not alt:
                continue
            value = alt
        if key in ("id_field", "name_field") and not _field_present(flats, value):
            if key == "id_field":
                alt = _unique_identifier(flats) or _identifier_key(flats)
            else:
                alt = _name_like_key(flats)
            alt = alt if alt and _field_present(flats, alt) else ""
            if key == "name_field" and alt == spec.get("id_field"):
                alt = ""
            if notes is not None:
                notes.append({
                    "kind": "id_field" if key == "id_field" else "fields",
                    "level": "info" if alt else "warn",
                    "text": ("поле «%s» (%s) угадано вслепую — в образце его нет, "
                             "взято «%s» из самих записей" % (value, key, alt)
                             if alt else
                             "поле «%s» (%s) угадано вслепую — в образце нет ни "
                             "такого, ни похожего; оставлено пустым, заполните "
                             "вручную" % (value, key))})
            if not alt:
                continue
            value = alt
        elif key == "id_field" and not _unique_in(flats, value):
            # Идентификатор обязан быть уникальным, иначе дедуп сбора схлопнет
            # строки: profitbase отдаёт `<offer>` квартирой, а словарь полей
            # выбирает вложенный «object.id» — один и тот же номер комплекса на
            # 58 из 59 записей. Такое поле меняется на уникальное из записей;
            # если уникального нет, оставляем как есть — `verify_id_field`
            # напечатает про дубли, и спек уйдёт человеку, а не молча соберётся
            # криво.
            alt = _unique_identifier(flats, value)
            if notes is not None:
                notes.append({
                    "kind": "id_field", "level": "info" if alt else "warn",
                    "text": ("поле «%s» не уникально в образце — взят «%s»: по "
                             "нему записи сопоставимы между запусками"
                             % (value, alt) if alt else
                             "поле «%s» не уникально в образце и заменить нечем: "
                             "дедуп по нему потеряет строки, выберите ключ "
                             "вручную (подойдёт составной)" % value)})
            if alt:
                value = alt
        spec[key] = value


def _field_present(records: list, name: str) -> bool:
    """Есть ли в первых записях непустое значение поля `name`.

    Ищет через `_dig`: поле находится и как ключ развёрнутой записи, и как путь
    по вложенной (`object.id` в исходном dict-е).
    """
    if not name:
        return False
    return any(isinstance(r, dict) and _dig(r, name) not in (None, "")
               for r in records[:30])


def _identifier_keys(records: list) -> list:
    """Поля-идентификаторы в записях по порядку появления: `id`, `internal-id`,
    `*_id`, `что-угодно.id`.

    Имя смотрит ПОСЛЕДНИЙ сегмент пути, потому что у автогенератора записи
    бывают в двух видах: исходный вложенный dict (`{"object": {"id": …}}` — здесь
    ключ верхнего уровня «object» идентификатором не выглядит) и развёрнутый
    `flatten_record` (`{"object.id": …}` — здесь идентификатор и есть весь ключ).
    """
    out: list = []
    for rec in records[:30]:
        if not isinstance(rec, dict):
            continue
        for key, value in rec.items():
            name = str(key)
            if name in out or value in (None, "", [], {}):
                continue
            norm = name.lower().rsplit(".", 1)[-1].replace("-", "_")
            if norm in ("id", "uid", "uuid", "key", "internal_id", "external_id",
                        "object_id", "complex_id") or norm.endswith("_id"):
                out.append(name)
    return out


def _identifier_key(records: list) -> str:
    """Первое поле-идентификатор в записях (пусто, если такого нет).

    Нужен потому, что в момент правки тега `spec["id_field"]` ещё пуст: поля
    reg_suggest для байтового фида не угадывает, их дозаполняет
    `_fill_missing_field_guesses` уже ПОСЛЕ выбора записей. Стопор «не уводить
    с рабочей записи на запись без id», привязанный к `spec["id_field"]`, поэтому
    не срабатывал ни разу — сравнивать надо сами записи.
    """
    keys = _identifier_keys(records)
    return keys[0] if keys else ""


def _unique_in(records: list, name: str, limit: int = 400) -> bool:
    """Уникально ли поле в выборке записей (пустые значения не считаются)."""
    vals = []
    for rec in records[:limit]:
        if not isinstance(rec, dict):
            continue
        value = _dig(rec, name)
        if value not in (None, ""):
            vals.append(str(value))
    return bool(vals) and len(set(vals)) == len(vals)


def _unique_identifier(flats: list, avoid: str = "") -> str:
    """Идентификатор из записей, unique в образце: сначала верхнеуровневые.

    Точка в имени — вложенный путь, то есть обычно НЕ ключ строки фида, а поле
    связанного объекта (номер комплекса у каждой квартиры). Такой идентификатор
    дедуп собирает в одну строку, поэтому кандидаты проверяются на уникальность,
    а не берутся по имени.
    """
    cands = [k for k in _identifier_keys(flats)
             if k != avoid and _field_present(flats, k)]
    cands.sort(key=lambda k: ("." in k, len(k), k))
    for key in cands:
        if _unique_in(flats, key):
            return key
    return ""


# ──────────────────────────────────────────────────────────────
#  УРОВЕНЬ ЗАПИСИ: КОМПЛЕКС-ОБЁРТКА vs НАСТОЯЩИЙ ЖК
# ──────────────────────────────────────────────────────────────
# Фиды domclick/termodom отдают <complex> с вложенным <flats><flat>.
# `_detect_xml_record_tag` видит в корне повторяющийся <complex> и честно
# считает его записью; id и name у него заполнены, поэтому прежний стопор
# «у рабочей записи есть id» оставлял спек на уровне ЖК: одна строка на
# комплекс вместо сотен лотов. Отличить обёртку от настоящего ЖК можно по
# СОБСТВЕННЫМ полям: у обёртки нет ни цены, ни площади (они лежат только
# внутри <flat>), у настоящего ЖК цена/площадь есть на его уровне.
_CONTAINER_RECORD_TAGS = frozenset({"complex", "complexes"})


def _has_descendant_tag(raw: bytes, parent: str, child: str) -> bool:
    """Есть ли тег `child` внутри тега `parent` (имена без namespace)."""
    parent = parent.lower().rsplit(":", 1)[-1]
    child = child.lower().rsplit(":", 1)[-1]
    stack = []
    inside = 0
    for kind, name, _end, self_closed in _xml_events(raw):
        tag = name.lower().rsplit(":", 1)[-1]
        if kind == "open":
            if inside and tag == child:
                return True
            stack.append(tag)
            if tag == parent:
                inside += 1
            if self_closed:
                stack.pop()
                if tag == parent:
                    inside -= 1
        else:
            if stack and stack[-1] == tag:
                stack.pop()
            if tag == parent and inside:
                inside -= 1
    return False


def _own_market_categories(records: list) -> set:
    """Категории рынка по собственным скалярным полям записей.

    Вложенные dict/list не разворачиваются: цена квартиры внутри <complex>
    не делает комплекс квартирой. Без этого признак «у контейнера есть цена»
    срабатывал бы на любом фиде с квартирами внутри.
    """
    own = []
    for rec in records[:50]:
        if not isinstance(rec, dict):
            continue
        own.append({k: v for k, v in rec.items()
                    if not isinstance(v, (dict, list))})
    return {c for c in categories_of(own).values() if c in _CORE_CATEGORIES}


def _offer_level_below(raw: bytes, spec: dict, guess: str,
                       current: list, notes: list):
    """Спуститься с <complex> на <flat>/<building>, если это обёртка.

    Возвращает trial-спеку с дочерним тегом записи или None, если понижать
    уровень небезопасно: у самого <complex> есть своя цена или площадь,
    либо ни один дочерний тег не даёт двух полей предложения и id.
    """
    if guess.lower() not in _CONTAINER_RECORD_TAGS:
        return None
    parent_core = _own_market_categories(current)
    if {"price", "area"} & parent_core:
        return None
    # Есть два структурно одинаковых фида: настоящий ЖК с квартирами внутри
    # (kutuzov: <complex><flats><flat>) и обёртка domclick/termodom. Отличает
    # их слой <building>: в обёртке квартиры лежат не прямо в комплексе, а в
    # buildings.building.flats.flat. Без этого слоя уровень не трогаем —
    # иначе «богатство» лота уводит с рабочей записи ЖК.
    if not _has_descendant_tag(raw, guess, "building"):
        return None
    best = None
    for name, _root, rich in _record_like(raw):
        if name == guess:
            continue
        recs = _records_from(raw, {**spec, "xml_record_tag": name})
        if len(recs) < 2:
            continue
        core = _own_market_categories(recs)
        offer = core & {"price", "area", "rooms"}
        if len(offer) < 2:
            continue
        ident = _identifier_key(recs)
        score = (len(offer), 1 if ident else 0, len(recs), rich)
        if best is None or score > best[0]:
            best = (score, name, recs, core)
    if best is None:
        return None
    _score, name, recs, core = best
    trial = {**spec, "xml_record_tag": name}
    for field in ("id_field", "name_field"):
        cur = str(spec.get(field) or "")
        if cur and not _field_present(recs, cur):
            trial[field] = ""
    notes.append({"kind": "records", "level": "info",
                  "text": "уровень записи: <%s> вместо <%s> — у контейнера нет "
                          "своих цены/площади, у дочерних записей есть (%s)"
                          % (name, guess, ", ".join(sorted(core)))})
    return trial


def _reliable_record_tag(content, spec: dict, notes: list) -> dict:
    """Поправляет xml_record_tag, если угаданный тег — не запись.

    Дефект вскрылся на Range-выборке: у доведенного до целого префикса фида
    `reg_suggest` принимает за запись то родителя (`shop` вместо `offer`), то
    самого мелкого повторяющегося потомка (`value` вместо `offer`) — автогенератор
    видит 0–1 запись, ставит confidence 0.1 и пишет «записи не извлекаются».
    Ровно так молчали 34 фидов в прошлом прогоне.

    Двух сравниваемых признаков мало, нужен уровень элемента:

    — число записей не признак. Одно-записный фид законен:
      `newfeed.6feeds.ru/…/afi_park/yandex` отдаёт один `<offer internal-id="5-1-21-6">`
      с 37 `<image>` внутри; «самый щедрый по записям» кандидат там — картинки, и
      правка по числу ломала спек с confidence 0.85 в 0.0.

    — «богаче полями» тоже не признак сам по себе. В фидах domclick/termodom
      запись-комплекс (`<complex>`) содержит список `<flats><flat>`, и `<flat>`
      полей больше, чем `<complex>`: правка по одному богатству уводила 17 фидов
      с 0,6–0,7 в 0,2–0,35, потому что `flat` не имеет своего id в образце.

    Поэтому кандидат допускается только уровнем НЕ НИЖЕ угаданного (дети
    единственного контейнера-списка — это и есть записи фида), а на одном уровне
    — только если он богаче разными именами детей. Уровень считается по
    `_tag_shapes`: 0 — самый частый родитель тега встречается в документе один раз
    (то есть тег висит под контейнером списка), 1 — висит внутри записей.

    И последнее, что переводит спор в отказ: угаданный тег уже даёт записи С
    собственным идентификатором. Тогда уровень не меняется ни при каком богатстве
    — в `kutuzov-city.ru/…/dom_click.xml` один `<complex>` с `id` и 37 `<flat>` с
    `flat_id` внутри, `<flat>` богаче полями, но фид продаёт комплексы, и парсер
    на лотах теряет и цену комплекса, и дедупликацию. Проверка идёт по самим
    записям (`_identifier_key`), а не по `spec["id_field"]`: на этом шаге поле-id
    ещё не угадано.
    Когда угаданный тег не даёт записей (или не даёт идентификатора — так выглядит
    `<shop>` в YML), ограничения уровня и богатства работают как раньше: брать
    надо кандидата из упорядоченного `_record_like`, иначе фид молчит.
    """
    if isinstance(content, (dict, list)):
        return spec
    raw = content if isinstance(content, bytes) else str(content or "").encode("utf-8")
    # BOM — не пробел: bytes.lstrip() его не снимает, и фид с BOM выходил из
    # этой функции до выбора уровня записи (P5). Снимаем BOM вместе с ведущими
    # пробельными байтами; для разбора XML это безопасно.
    raw = raw.lstrip(b"\xef\xbb\xbf \t\r\n")
    if not raw[:1] == b"<":
        return spec
    guess = str(spec.get("xml_record_tag") or "")
    shapes = _tag_shapes(raw)
    guess_rich = (shapes.get(guess) or [0, False, 0, 0])[3]
    guess_rank = 0 if (guess in shapes and shapes[guess][2] <= 1) else 1
    current = _records_from(raw, spec)
    guess_id = _identifier_key(current)
    if current and guess_id:
        # «У записи есть id» ещё не значит «это правильный уровень»:
        # <complex> с вложенными <flat> тоже даёт id и name. Понижаем уровень
        # только по доказательству — у контейнера нет собственных цены/площади,
        # у детей есть (см. _offer_level_below).
        deeper = _offer_level_below(raw, spec, guess, current, notes)
        return deeper or spec
    best_tag, best_records, best_rich = "", [], 0
    for name, is_root, rich in _record_like(raw):
        if name == guess:
            continue
        rank = 0 if is_root else 1
        if current and (rank > guess_rank
                        or (rank == guess_rank and rich <= guess_rich)):
            continue
        recs = _records_from(raw, {**spec, "xml_record_tag": name})
        if not recs:
            continue
        # Про идентификатор см. выше: до сюда дело доходит только когда угаданный
        # тег не даёт записей вовсе либо не даёт поля-id (`<shop>` в YML).
        # Кандидат без поля-id допускается — иначе фиды, где запись не имеет
        # номера, остались бы на `<shop>`; но богатство и уровень по-прежнему
        # решающие.
        # Кандидат идёт первым по порядку `_record_like` (уровень → богатство →
        # частота), то есть дальше искать нечего — а каждый проб разбирает весь
        # документ с начала.
        best_tag, best_records, best_rich = name, recs, rich
        break
    if not best_tag:
        return spec
    notes.append({"kind": "records", "level": "info",
                  "text": "запись выбрана по уровню и богатству полей: <%s> "
                          "(уровень %d, %d разных детей, %d записей) вместо "
                          "угаданного <%s> (уровень %d, %d детей, %d записей)"
                          % (best_tag, rank, best_rich, len(best_records),
                             guess or "?", guess_rank, guess_rich, len(current))})
    trial = {**spec, "xml_record_tag": best_tag}
    # id и имя угаданы reg_suggest ПО ДРУГОМУ элементу (тому, что он принял за
    # запись). Оставить их — получить «поле id пустое в образце» на полностью
    # рабочем фиде: 26 фидов domclick/termodom провалились именно так, когда
    # тег сменился с <shop> на <offer>. Сбрасываем только те, которых в новых
    # записях правда нет; остальное дозаполнит _fill_missing_field_guesses.
    for field in ("id_field", "name_field"):
        cur = str(spec.get(field) or "")
        if not cur:
            continue
        if not _field_present(best_records, cur):
            trial[field] = ""
            notes.append({"kind": "records", "level": "info",
                          "text": "поле «%s» (%s) угадано по другому элементу — "
                                  "снимается, будет разгадано по записям"
                                  % (cur, field)})
    return trial


# ──────────────────────────────────────────────────────────────
#  ПРИВЯЗКА К ОБЪЕКТАМ, КОТОРЫЕ УЖЕ ЕСТЬ НА САЙТЕ
# ──────────────────────────────────────────────────────────────
# Словарь `field_semantics` угадывает поле ПО ИМЕНИ колонки, и на живых фидах
# это дважды давало обратный результат: у `JKSchema.Id` категория `id`, но это
# id жилого комплекса (6 разных значений на 400 строк), а настоящий ключ записи
# называется `ExternalId` (см. FEED-RAW-MAPPING-2026-10-22). Имя колонки —
# подсказка, значение — факт. Здесь проверяется факт: какая доля ЗНАЧЕНИЙ
# колонки совпадает с названием объекта, который уже заведён на сайте.
#
# Отсюда три следствия, и все три нужны автогенератору, а не только человеку:
#
#   — колонка с покрытием является полем названия независимо от того, как её
#     назвал застройщик (`JKSchema.House.Name`, `building-name`, `name`);
#   — покрытие считается по многим записям, поэтому одно-два совпадения в
#     короткой колонке (`water-supply`, `sales_info.timezone`) отбрасываются
#     правилом «не меньше двух разных значений»;
#   — если совпало название, но уникальное значение ОДНО, а фид заявляет
#     сотни записей, разбор дошёл до узла комплекса, а не квартиры. Это тот
#     самый кластер `<complex>` (25 спек из 179), и якорь ловит его машинно.
#
# Чего якорь сознательно не делает: он решает ТОЛЬКО «какая колонка чем
# является». Значения в карточку не подставляет — карточка тоже чья-то выгрузка,
# и её ошибка перешла бы в маппинг как правда.
_MAX_RECORDS_FOR_ANCHOR = 400   # покрытие считается по значениям: 50 записей мало
_ANCHOR_MIN_DISTINCT = 2        # одно значение — совпадение вслепую, а не покрытие
_ANCHOR_MIN_COVERAGE = 0.5
_ANCHOR_FUZZY_BUDGET = 200      # мягких сравнений на колонку: блок по индексу, но всё равно дорого
_ANCHOR_MIN_WORD = 6            # одиночное слово-окно принимается только для длинных названий
_ANCHOR_MIN_SCORE = 0.8         # «contains» у name_normalizer даёт 0,85–0,9, «fuzzy» — ниже
_ANCHOR_MAX_VALUE_LEN = 120     # длинные тексты (описания) содержат название как фрагмент
_SITE_REF_TABLES = ("housing_complexes", "crm_complexes")
_site_ref_cache: dict | None = None


def reference_from(names) -> dict:
    """Эталон из списка названий: предвычисленные формы + блокирующий индекс.

    Публичная, потому что ней не только сбор базы: тесты сверяют привязку на
    фиктивном перечне ЖК, а будущий экран сопоставления захочет эталон пофильтрованнее
    (по региону, по поставщику) — собирать ту же структуру придётся там же.
    """
    from redcat.sources import name_normalizer as nnorm

    uniq, seen = [], set()
    for nm in names or ():
        nm = str(nm or "").strip()
        if not (1 < len(nm) <= _ANCHOR_MAX_VALUE_LEN):
            continue
        if nm.casefold() in seen:
            continue
        seen.add(nm.casefold())
        uniq.append(nm)
    pool = {}
    for nm in uniq:
        x = nnorm.Name(nm)
        if x.norm:
            pool.setdefault(x.norm, x)
    index = nnorm.build_index(pool)
    return {"available": bool(pool), "names": uniq, "pool": pool, "index": index,
            "weights": nnorm._bucket_weights(index) if pool else {}, "db": ""}


def _build_site_reference() -> dict:
    """Собрать эталон названий из собранной базы. Только чтение, mode=ro.

    Отсутствие базы — не ошибка прогона: автогенератор работает и на стенде
    разработчика, и на чистой машине, где сбора ещё не было. Поэтому пустой
    ответ, а не исключение, и `build_spec` пишет в отчёт, что привязка
    пропущена, а не молчит.
    """
    try:
        import sqlite3

        from redcat.core import paths
    except Exception:  # noqa: BLE001 — нет слоя, нет и привязки
        return reference_from([])
    db = paths.REPORTS_DIR / "redcat_data.db"
    if not db.exists():
        return reference_from([])
    names: list = []
    try:
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=15) as c:
            tables = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            for table in _SITE_REF_TABLES:
                if table not in tables:
                    continue
                try:
                    for (nm,) in c.execute(
                            'SELECT DISTINCT "name" FROM "' + table + '"'
                            ' WHERE "name" IS NOT NULL AND TRIM("name") != \'\''):
                        names.append(str(nm or ""))
                except sqlite3.Error:
                    continue    # таблицы разные, колонок name мог не дать этот срез
    except sqlite3.Error:
        return reference_from([])
    ref = reference_from(names)
    ref["db"] = db.name if ref["available"] else ""
    return ref


def site_reference(refresh: bool = False) -> dict:
    """Эталон названий объектов сайта, один раз на процесс.

    Индекс строится по ~3000 названиям, и перестраивать его на каждый автоспек
    незачем: база пересобирается отдельным прогоном, а не между двумя
    автогенераторами подряд. `refresh=True` — для теста и для UI-кнопки
    «перечитать базу».
    """
    global _site_ref_cache
    if _site_ref_cache is None or refresh:
        _site_ref_cache = _build_site_reference()
    return _site_ref_cache


def _anchor_hit(value: str, ref: dict) -> tuple:
    """(название на сайте, score, как сошлось) для одного значения колонки.

    Строгие формы `name_normalizer` (норма → склейка → фонетика — это «Скай
    Гарден» = Sky Garden) ловят точные написания. Но фид почти никогда не даёт
    голое название комплекса: `JKSchema.House.Name` = «Счастье в Казани, корпус
    К7», а на сайте «Счастье в Казани». Поэтому второй шаг — окно слов значения
    (самое длинное, затем короче): нормализатор снимает «корп. 3», но «корпус К7»
    с буквой остаётся, и точного ключа не будет.

    По окнам стоят два правила, без них якорь врёт хуже, чем молчит:

    — окно обязано быть НЕ ПОЛНЫМ значением. Иначе `House.Name` со значением
      «Квартал 3» попадал на сайт «Квартал К3» (нормализатор съедает «К3» →
      «квартал»), а номер корпуса принимался за название жилого комплекса;

    — окна из одних цифр и слов-типов не привязывают ничего: «7» ≠ ЖК «7Я»,
      «квартал» ≠ «Квартал Текстура».

    Оценка считается по ОКНУ, а не по всему значению: «4 корпус 4» против сайта
    «4 корпус» — это 0,2 по строке, хотя совпало всё осмысленное.
    """
    from redcat.sources import name_normalizer as nnorm

    x = nnorm.Name(value)
    if not x.norm:
        return None, 0.0, ""
    pool = ref["pool"]
    hit = pool.get(x.norm)
    if hit is not None and _anchor_meaningful(x.norm.split()):
        return hit.raw, 1.0, "exact"
    tokens = x.norm.split()
    best, best_window = None, []
    for length in range(len(tokens) - 1, 0, -1):
        for i in range(0, len(tokens) - length + 1):
            window = tokens[i:i + length]
            cand = pool.get(" ".join(window))
            if cand is None or not _anchor_meaningful(window):
                continue
            if length == 1 and len(window[0]) < _ANCHOR_MIN_WORD:
                continue
            # первое найденное на этой длине и есть самое длинное: длиннее окно
            # — меньше шансов, что это совпадение случайно (окно «река» ловит
            # «Реку», окно «река 3 корпус» ловит только конкретный комплекс).
            best, best_window = cand, window
            break
        if best is not None:
            break
    if best is None:
        return None, 0.0, ""
    score, _why = nnorm.similarity(" ".join(best_window), best.raw)
    return best.raw, round(max(score, _ANCHOR_MIN_SCORE), 3), "contains"


_NOISE_WORDS = frozenset("""
    кп жк гк мкр кв рф ооо зп нз дом дома квартал корпус корп литер секция очередь
    этап фаза блок башня строение участок район city park residential complex
    residence клуб kvartal korpus korp""".split())


def _anchor_meaningful(window: list) -> bool:
    """В окне есть хотя бы одно осмысленное слово: не номер и не тип объекта."""
    return any(not w.isdigit() and w not in _NOISE_WORDS for w in window)


def _anchor_fuzzy(value: str, ref: dict, budget: int) -> tuple:
    """Мягкое сравнение с блокирующим индексом: полный перебор по 3000 именам
    на каждую колонку фида — секунды на спек, а спек вызывается из UI."""
    from redcat.sources import name_normalizer as nnorm

    x = nnorm.Name(value)
    if not x.norm:
        return None, 0.0, ""
    pool = ref["pool"]
    index = ref.get("index") or nnorm.build_index(pool)
    cand = nnorm.candidates(x, pool, index, ref.get("weights") or None)
    best, score, why = None, 0.0, ""
    for key, y in list(cand.items())[:budget]:
        s, reason = nnorm.similarity(x.raw, y.raw)
        if s > score:
            best, score, why = y.raw, s, "fuzzy:" + reason
    if best and score >= _ANCHOR_MIN_SCORE:
        return best, round(score, 3), why
    return None, 0.0, ""


def find_name_anchor(flats: list, reference: dict = None,
                     total_hint: int = 0) -> dict:
    """Какая колонка фида называет объект, уже заведённый на сайте.

    Возвращает единую структуру для отчёта и будущего экрана: победитель с
    покрытием, список колонок-кандидатов (человек смотрит второй, когда первый
    спорный), `unanchored` — колонки, которые не заанкорились ни на что, и
    `single_value_suspicion` — признак разбора не на том уровне.
    """
    ref = reference if reference is not None else site_reference()
    if not ref or not ref.get("available"):
        return {"available": False, "column": "", "coverage": 0.0,
                "text": "эталон названий недоступен — собранной базы нет, "
                        "привязка к объектам сайта пропущена"}
    columns: dict = {}
    for row in flats:
        if not isinstance(row, dict):
            continue
        for k, v in row.items():
            if not isinstance(v, str):
                continue
            v = v.strip()
            if not (2 < len(v) <= _ANCHOR_MAX_VALUE_LEN):
                continue
            bucket = columns.setdefault(str(k), {"uniq": {}})
            bucket["uniq"].setdefault(v, None)
    if not columns:
        return {"available": True, "column": "", "coverage": 0.0,
                "reference_size": len(ref["names"]),
                "candidates": [], "unanchored": [], "unanchored_count": 0,
                "single_value_suspicion": False}

    scored = []
    for name, bucket in columns.items():
        uniq = list(bucket["uniq"].keys())
        matched, examples = 0, []
        misses = []
        for v in uniq:
            to, score, how = _anchor_hit(v, ref)
            if to:
                matched += 1
                if len(examples) < 8:
                    examples.append({"from": v, "to": to, "score": score, "how": how})
            else:
                misses.append(v)
        # мягкое сравнение добирает хвосты только у колонки, где строгий шаг уже
        # нашёл название: иначе похожим на название казалось бы каждая служебная
        # колонка, а проверка недешёвая (индекс по ~2000 именам на каждое значение).
        if matched and matched < len(uniq) and misses:
            for v in misses[:_ANCHOR_FUZZY_BUDGET]:
                to, score, how = _anchor_fuzzy(v, ref, _ANCHOR_FUZZY_BUDGET)
                if to:
                    matched += 1
                    if len(examples) < 8:
                        examples.append({"from": v, "to": to, "score": score, "how": how})
        coverage = matched / len(uniq)
        scored.append({"column": name, "distinct": len(uniq), "matched": matched,
                       "coverage": round(coverage, 3), "examples": examples})
    scored.sort(key=lambda d: (d["matched"] >= _ANCHOR_MIN_DISTINCT,
                               d["coverage"], d["matched"]), reverse=True)

    ok = [d for d in scored
          if d["matched"] >= _ANCHOR_MIN_DISTINCT and d["coverage"] >= _ANCHOR_MIN_COVERAGE]
    best = ok[0] if ok else None
    unanchored = [{"column": d["column"], "distinct": d["distinct"]}
                  for d in scored if not d["matched"]]
    suspicion = bool(best and best["distinct"] == 1
                     and (total_hint or 0) >= _ANCHOR_MIN_DISTINCT * 2 + 1)
    if not best:
        maybe = [d for d in scored if d["matched"]]
        if maybe and maybe[0]["distinct"] == 1 and (total_hint or 0) >= 5:
            suspicion = True
    return {"available": True,
            "column": best["column"] if best else "",
            "site_names": sorted({e["to"] for e in best["examples"]}) if best else [],
            "distinct": best["distinct"] if best else 0,
            "matched": best["matched"] if best else 0,
            "coverage": best["coverage"] if best else 0.0,
            "examples": best["examples"] if best else [],
            "candidates": scored[:5],
            "unanchored": unanchored[:30], "unanchored_count": len(unanchored),
            "single_value_suspicion": suspicion,
            "reference_size": len(ref["names"]), "reference_db": ref.get("db", "")}


def _apply_anchor(spec: dict, anchor: dict, notes: list, total: int = 0) -> None:
    """Роль `name_field` по факту значений; всё остальное — только заметка."""
    if not anchor.get("available"):
        notes.append({"kind": "anchor", "level": "info",
                      "text": anchor.get("text") or "привязка к сайту не выполнялась"})
        return
    col = anchor.get("column") or ""
    cur = str(spec.get("name_field") or "")
    if col and col == str(spec.get("id_field") or ""):
        notes.append({"kind": "anchor", "level": "info",
                      "text": "колонка «%s» совпадает с объектами сайта, но это "
                              "поле идентификатора — названием оно не становится" % col})
    elif col and col != cur:
        spec["name_field"] = col
        notes.append({"kind": "anchor", "level": "ok",
                      "text": "названием взята колонка «%s»: %d из %d её значений — "
                              "объекты, уже заведённые на сайте (%d %%) Проверено по "
                              "значениям, а не по имени колонки"
                              % (col, anchor["matched"], anchor["distinct"],
                                 round(anchor["coverage"] * 100))})
    elif col:
        notes.append({"kind": "anchor", "level": "ok",
                      "text": "поле названия «%s» подтверждено привязкой к сайту: "
                              "%d из %d значений — заведённые объекты"
                              % (col, anchor["matched"], anchor["distinct"])})
    elif cur:
        notes.append({"kind": "anchor", "level": "warn",
                      "text": "ни одна колонка не привязалась к объектам сайта "
                              "(эталон — %d названий) — «%s» осталась угаданной по "
                              "словарю. Для нового комплекса это нормально; если "
                              "комплекс уже заведён, проверьте колонку вручную"
                              % (anchor.get("reference_size") or 0, cur)})
    if anchor.get("single_value_suspicion"):
        notes.append({"kind": "records", "level": "warn",
                      "text": "название совпало с объектом сайта, но уникальное "
                              "значение одно, а записей заявлено %d — разбор, "
                              "вероятно, дошёл до узла жилого комплекса, а не "
                              "квартиры. Смените xml_record_tag на дочерний тег "
                              "списка (`flat`, `offer`), иначе фид даст одну строку"
                              % (total or 0)})


def build_spec(url: str, content, key: str = "", title: str = "",
               pagination_style: str = "auto", fetcher=None) -> dict:
    """Полный автогенератор: угаданная reg_suggest спека + эмпирика + отчёт.

    content — полученный образец ответа (dict/list/bytes), fetcher —
    callable(url) -> {"content":..., "status":...} (или «голый» JSON) для
    эмпирических проб пагинации; без fetcher пагинация остаётся угаданной,
    остальное считается.

    Возврат: {"spec": {...}, "report": {"notes": [...], "pagination": {...},
    "anchor": {...}, "confidence": 0..1, "categories": [...],
    "records_count": N, "records_sample": [...]}}. Отчёт — не украшение: фронт
    показывает его целиком, чтобы человек видел, ПОЧЕМУ предложено так, и правил
    то, что машина не могла знать.
    """
    notes: list = []
    base_style = "jsonapi" if pagination_style == "auto" else pagination_style
    spec = suggest_spec(url, content, key=key, title=title,
                        pagination_style=base_style)
    spec = _reliable_record_tag(content, spec, notes)

    records = _records_from(content, spec)
    flats = [flatten_record(r) for r in records[:_MAX_RECORDS_FOR_FIELDS]
             if isinstance(r, dict)]
    if not flats:
        notes.append({"kind": "records", "level": "error",
                      "text": "записи не извлекаются — путь к списку не найден. "
                              "Уточните data_path (JSON), xml_record_tag (фид) "
                              "или стратегию парсинга"})
        return {"spec": spec,
                "report": {"notes": notes, "confidence": 0.1, "anchor": None,
                           "categories": [], "records_count": 0,
                           "records_sample": []}}

    cats = categories_of(flats)
    _fill_missing_field_guesses(spec, flats, notes)
    core = sorted({c for c in cats.values() if c in _CORE_CATEGORIES})
    if core:
        notes.append({"kind": "semantics", "level": "ok",
                      "text": "распознаны сущности рынка недвижимости: "
                              + ", ".join(core)})
    else:
        notes.append({"kind": "semantics", "level": "warn",
                      "text": "в записях нет ни цены, ни площади, ни ЖК — "
                              "источник похож на справочник или служебный "
                              "эндпоинт; проверьте, тот ли это адрес"})

    try:
        from redcat.data import field_semantics as fs
        raw_derived = fs.suggest_derived(flats[0])
    except Exception:  # noqa: BLE001
        raw_derived = {}
    derived = verify_derived(raw_derived, flats, notes)
    if derived:
        spec["derived"] = derived
    checks = suggest_consistency_checks(cats, derived, spec, notes)
    if checks:
        spec["consistency_checks"] = checks
    required = suggest_required(cats, flats, notes)
    if required:
        spec["required_fields"] = required
    id_ok = verify_id_field(records, spec, notes)

    total = read_total(content, spec)

    # Привязка к объектам сайта — после словаря, чтобы проверить его решение, и
    # до отчёта, чтобы человек видел покрытие, а не только угаданные категории.
    # Поля выбираются по большему числу записей, чем семантика: покрытие по 50
    # строкам на фиде из 1800 — это «нашёл одно название», а не привязка.
    anchor_flats = [flatten_record(r) for r in records[:_MAX_RECORDS_FOR_ANCHOR]
                    if isinstance(r, dict)]
    anchor = find_name_anchor(anchor_flats, total_hint=total or len(records))
    _apply_anchor(spec, anchor, notes, total=total or len(records))

    pagination = None
    if fetcher is not None:
        pagination = detect_pagination(fetcher, url, spec, notes,
                                       base_window=len(records), total_hint=total)
        if pagination.get("paginated") and pagination.get("params"):
            spec.update(pagination["params"])
        elif pagination.get("paginated") is False:
            spec["page_number_param"] = ""
            spec["page_size_param"] = ""
        # paginated=None — параметры НЕ обнуляем: лучше оставить угаданный
        # reg_suggest стиль, чем собрать ровно одну страницу.
        if not pagination.get("suspicious"):
            flag_narrow_window(total, pagination.get("window") or len(records),
                               spec, notes, paginated=pagination.get("paginated"))

    return {"spec": spec,
            "report": {"notes": notes, "pagination": pagination, "anchor": anchor,
                       "confidence": _confidence(spec, notes, flats, id_ok,
                                                 pagination, anchor),
                       "categories": sorted(set(cats.values())),
                       "records_count": len(records),
                       "records_sample": records[:5]}}


def _confidence(spec: dict, notes: list, flats: list, id_ok: bool,
                pagination: dict = None, anchor: dict = None) -> float:
    """Уверенность для UI: 1.0 = можно сохранять не глядя, <0.5 = править руками."""
    score = 0.3
    if id_ok:
        score += 0.2
    if spec.get("name_field"):
        score += 0.1
    if spec.get("numeric_fields"):
        score += 0.1
    if spec.get("derived"):
        score += 0.1
    if len(flats) >= 5:
        score += 0.1
    if spec.get("consistency_checks"):
        score += 0.05
    # проверенная на живых страницах пагинация стоит дороже угаданной:
    # именно она решает, соберёт ли источник весь рынок
    if pagination and pagination.get("paginated") is True:
        score += 0.1
    # привязка к объектам сайта — самое дешёвое и самое честное подтверждение
    # из существующих: имена колонок придумывает застройщик, а совпадение
    # значений с уже заведённым ЖК проверяется по факту.
    if anchor and anchor.get("column"):
        score += 0.05
    if any(n["level"] == "error" for n in notes):
        score -= 0.4
    if any(n["kind"] == "pagination" and n["level"] == "warn" for n in notes):
        score -= 0.15
    return max(0.0, min(1.0, round(score, 2)))


# ──────────────────────────────────────────────────────────────
#  ТРИБУНКА ОБРЕЗАННОГО ОБРАЗЦА (Range-выборка больших фидов)
# ──────────────────────────────────────────────────────────────
# Фид weight десятки мегабайт, а автогенератору нужны теги, id и типы полей —
# это видно на первых десятках записей. Обрезанный по байту образец парсится
# отказом, поэтому его сначала доводят до структурой целого: режут по последнему
# полностью закрытому элементу и закрывают незакрытых предков.
def _xml_events(data: bytes):
    """Элементные события XML без парсера: ('open', имя, конец, самозакрыт) / ('close', имя, конец).

   Comment, CDATA, PI и doctype пропускаются, `>` внутри кавычек атрибута не
    считается концом тега — иначе срез пришлось бы искать по первому `>` и
    терять запись на каждом `<title>ЖК «А>Б»</title>`.
    """
    i, n = 0, len(data)
    while i < n:
        lt = data.find(b"<", i)
        if lt < 0:
            return
        if data.startswith(b"<!--", lt):
            end = data.find(b"-->", lt)
            i = n if end < 0 else end + 3
            continue
        if data.startswith(b"<![CDATA[", lt):
            end = data.find(b"]]>", lt)
            i = n if end < 0 else end + 3
            continue
        if data.startswith(b"<?", lt) or data.startswith(b"<!", lt):
            end = data.find(b">", lt)
            i = n if end < 0 else end + 1
            continue
        # конец тега — первый '>' вне кавычек
        j, quote = lt + 1, None
        while j < n:
            ch = data[j:j + 1]
            if quote:
                if ch == quote:
                    quote = None
            elif ch in (b'"', b"'"):
                quote = ch
            elif ch == b">":
                break
            j += 1
        if j >= n:
            return                                  # обрывок тега на границе образца
        raw = data[lt + 1:j].strip()
        self_closed = raw.endswith(b"/")
        if self_closed:
            raw = raw[:-1].strip()
        closing = raw.startswith(b"/")
        if closing:
            raw = raw[1:].strip()
        name = re.split(rb"[\s/]", raw, maxsplit=1)[0].decode("utf-8", "replace")
        if name:
            yield ("close" if closing else "open", name, j + 1, self_closed)
        i = j + 1


def _tag_shapes(data: bytes) -> dict:
    """По документу: тег → [закрытий, есть ли дети, сколько раз самый частый родитель,
    сколько РАЗНЫХ имён детей].

    Нужен признак «это запись, а не поле». Листовые теги (`<name>`, `<price>`)
    повторяются чаще родителей — наивный «самый частый тег» даёт поле вместо
    записи, и автогенератор строит спек по 41 элементу `<name>`. Запись же либо
    содержит детей, либо несёт атрибут (`<offer id="12">`).

    Третье число — сколько раз в документе встречается самый частый родитель: 1
    значит «дети единственного контейнера-списка», то есть это записи фида.
    Четвёртое — число разных имён детей: у `<offer>` их двадцать (поля записи),
    у `<image>` ноль-два. Это отличает запись от вложенного поля, когда и то и
    другое висит под одним родителем (одно-записный фид domclick: один `<offer>`
    и 37 `<image>` внутри него).
    """
    shapes: dict = {}
    parents: dict = {}
    kids: dict = {}
    live: list = []
    for kind, name, _end, self_closed in _xml_events(data):
        rec = shapes.setdefault(name, [0, False, 0, 0])
        if kind == "open":
            parent = live[-1] if live else ""
            parents.setdefault(name, {})
            parents[name][parent] = parents[name].get(parent, 0) + 1
            if parent:
                shapes.setdefault(parent, [0, False, 0, 0])[1] = True
                kids.setdefault(parent, set()).add(name)
            if self_closed:
                rec[0] += 1
                continue
            live.append(name)
            continue
        while live and live[-1] != name:
            live.pop()
        if live:
            live.pop()
        rec[0] += 1
    for name, freq in parents.items():
        row = shapes.setdefault(name, [0, False, 0, 0])
        modal = max(freq, key=freq.get) if freq else ""
        # Третье число — СКОЛЬКО РАЗ В ДОКУМЕНТЕ встречается самый частый
        # родитель, а не сколько детей под ним висит. Разница принципиальная:
        # у `<offer>` в `<offers>` число детей 40, и «родитель один» там
        # никогда не получается — признак «дети единственного контейнера»
        # просто не срабатывал (в `<flat>`/`<complex>` считалось так же).
        row[2] = shapes.get(modal, [0, False, 0, 0])[0] if modal else 0
        row[3] = len(kids.get(name, ()))
    return shapes


def _record_like(data: bytes, limit: int = 8) -> list:
    """Кандидаты на «тег записи»: [(имя, дети единственного контейнера, richness)].

    Отбрасываются поля (листовые без атрибутов) и одиночки. Порядок: сначала те,
    у кого самый частый родитель встречается в документе один раз — это дети
    единственного контейнера-списка; внутри группы — по богатству полей, затем по
    частоте. Без этого порядка фида domclick/YML с `<images><image>` внутри
    каждой записи дают «запись» из 37 `<image>` вместо 37 `<offer>`.
    """
    out = []
    for name, (count, has_child, modal_parent, richness) in _tag_shapes(data).items():
        if count < 2:
            continue
        if not has_child and b"<" + name.encode("utf-8", "replace") + b" " not in data:
            continue                              # лист без атрибутов — это поле
        out.append((0 if modal_parent <= 1 else 1, -richness, -count,
                    name, modal_parent <= 1, richness))
    return [(name, root, rich)
            for _g, _r, _c, name, root, rich in sorted(out)[:limit]]


def _repair_xml_sample(data: bytes):
    """Целый XML из префикса, или None если чинить не из чего.

    Режем по последнему закрытию САМОГО ПОВТОРЯЮЩЕГОСЯ ТЕГА-ЗАПИСИ, а не по
    последнему закрытию вообще. Разница принципиальная: у фида на 300 записей
    префикс в 1200 байт обрывается внутри первой же записи, и срез «по последнему
    `>`» даёт документ с одним недобитым `<offer>` — автогенератор видит там один
    элемент и принимает его за запись родителя (`shop`), confidence уезжает в 0.
    Кандидат берётся из `_record_like`: листовые поля (`<name>`, `<price>`)
    закрываются позже и чаще, резать по ним — оставлять недобитую запись.

    Если к моменту среза стек пуст — корень закрыт, документ цел; всё, что идёт
    после последнего закрытого элемента и содержит «<», — обрывок открывающего
    тега, его отбрасываем.
    """
    stack, counts, last_end, seen_end = [], {}, {}, None
    for kind, name, end, self_closed in _xml_events(data):
        seen_end = end
        if kind == "open":
            stack.append(name)
            if self_closed:
                stack.pop()
                counts[name] = counts.get(name, 0) + 1
                last_end[name] = end
        else:
            if not stack:
                return None                          # закрылся элемент, которого не было
            if stack[-1] != name:                    # нестыковка имён — префикс сломан
                if name not in stack:
                    return None
                while stack and stack[-1] != name:
                    stack.pop()
            stack.pop()
            counts[name] = counts.get(name, 0) + 1
            last_end[name] = end
    if seen_end is None:
        return None                                  # ни одного закрытого элемента
    if not stack:
        # корень закрыт → документ цел; всё, что идёт после последнего закрытого
        # элемента и содержит «<», — обрывок начала-тега, его отбрасываем
        tail = data[seen_end:]
        return data if b"<" not in tail else data[:seen_end]
    if not counts:
        return None                                  # обрезан до первого закрытия
    # срезаем по концу самого повторяющегося «подобия записи» (см. _record_like):
    # leaf-поле `<name>` закрылось позже и чаще, но резать по нему — оставлять
    # недобитый `<offer>`, то есть ровно ту запись, из-за которой спек пуст
    rec = ""
    for name, _root, _rich in _record_like(data):
        if counts.get(name):
            rec = name
            break
    if not rec:
        rec = max(counts, key=lambda k: (counts[k], last_end[k]))
    cut = last_end[rec] if counts[rec] >= 2 else seen_end
    # стек на момент среза считаем заново — по префиксу, а не по памяти прохода
    prefix = data[:cut]
    live = []
    for kind, name, end, self_closed in _xml_events(prefix):
        if kind == "open":
            if not self_closed:
                live.append(name)
        elif live and live[-1] == name:
            live.pop()
    if not live:
        return prefix                                # закрывать нечего
    return prefix + "".join("</%s>" % t for t in reversed(live)).encode("utf-8")


def _repair_json_sample(data: bytes):
    """Целый JSON из префикса: режем по последнему разделителю вне строк и докрываем скобки."""
    stack, cut = [], None
    i, n, quote, esc = 0, len(data), False, False
    while i < n:
        ch = data[i:i + 1]
        if quote:
            if esc:
                esc = False
            elif ch == b"\\":
                esc = True
            elif ch == b'"':
                quote = False
            i += 1
            continue
        if ch == b'"':
            quote = True
        elif ch in (b"{", b"["):
            stack.append(ch)
        elif ch in (b"}", b"]"):
            if not stack:
                return None
            stack.pop()
            cut = i + 1
        elif ch == b",":
            cut = i + 1
        i += 1
    if not stack:
        return data                                  # закрылся — значит целый
    if cut is None:
        return None                                  # обрезан внутри первого же значения
    prefix = data[:cut].rstrip().rstrip(b",").rstrip()
    live = []
    for ch in prefix:
        b = ch.to_bytes(1, "little") if isinstance(ch, int) else ch
        if b in (b"{", b"["):
            live.append(b)
        elif b in (b"}", b"]") and live:
            live.pop()
    tail = b"".join(b"]" if o == b"[" else b"}" for o in reversed(live))
    return prefix + tail


def repair_sample(content):
    """Довести обрезанный образец до разбираемого документа.

    Целый (или непонятного формата) возвращает как есть, повреждённый без
    шансов — None: вызывающий должен тогда докачать ответ целиком, а не
    строить спек по пустому куску.
    """
    if isinstance(content, (dict, list)):
        return content
    if isinstance(content, str):
        content = content.encode("utf-8", "replace")
    if not isinstance(content, (bytes, bytearray)):
        return content
    head = bytes(content).lstrip()[:1]
    if head == b"<":
        return _repair_xml_sample(bytes(content))
    if head in (b"{", b"["):
        return _repair_json_sample(bytes(content))
    return content


# ──────────────────────────────────────────────────────────────
#  CLI: «python -m redcat.sources.spec_autogen https://…»
# ──────────────────────────────────────────────────────────────
def http_fetcher(timeout: int = 25, max_bytes: int = 0):
    """Fetcher через боевой public_get: редиректы проверяются, секреты не подставляются.

    Нужен и CLI, и веб-маршруту, чтобы «проверить пагинацию» ходил наружу тем же
    путём, что и реальный сбор, — а не отдельным requests.get мимо api_guard.

    `max_bytes` > 0 переключает на Range-выборку: скачивается не больше лимита,
    обрезанный образец чинится `repair_sample`, и в ответе появляется
    `sampled=True`. Пагинацию по такому образцу проверять нельзя — вызывающий
    обязан это учесть (см. detect_pagination: fetcher отдаёт один и тот же
    пропуск, и «страницы не отличаются» было бы ложным выводом).
    """
    import json
    from redcat.web.web_http_util import public_get, public_get_limited

    def fetch(url: str):
        if max_bytes:
            resp = public_get_limited(
                url, headers={"Accept": "application/json, text/xml, */*"},
                timeout=timeout, max_bytes=max_bytes)
            raw = resp.content
            try:
                content = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                content = raw
            repaired = repair_sample(content)
            if repaired is None:
                # образец не поддаётся доводке — качаем целиком, честнее
                # потратить трафик, чем построить спек по рваному куску
                full = public_get(url, headers={
                    "Accept": "application/json, text/xml, */*"}, timeout=timeout)
                try:
                    return {"content": full.json(), "status": full.status_code,
                            "sampled": False}
                except ValueError:
                    return {"content": full.content, "status": full.status_code,
                            "sampled": False}
            content = repaired
            if isinstance(content, (bytes, bytearray)):
                if bytes(content).lstrip()[:1] in (b"{", b"["):
                    try:
                        content = json.loads(
                            bytes(content).decode("utf-8", "replace"))
                    except ValueError:
                        pass
            return {"content": content, "status": resp.status_code,
                    "sampled": bool(resp.sampled)}

        resp = public_get(url, headers={"Accept": "application/json, text/xml, */*"},
                          timeout=timeout)
        try:
            return {"content": resp.json(), "status": resp.status_code}
        except ValueError:
            return {"content": resp.content, "status": resp.status_code}
    return fetch


_LEVEL_MARK = {"ok": "✓", "info": "·", "warn": "!", "error": "✗"}


def main(argv=None) -> int:
    import json
    import sys

    argv = list(sys.argv[1:] if argv is None else argv)
    urls = [a for a in argv if not a.startswith("-")]
    as_json = "--json" in argv
    no_probe = "--no-probe" in argv
    if not urls:
        print("Использование: python -m redcat.sources.spec_autogen URL "
              "[--json] [--no-probe]")
        print("  --json     отдать только спеку (для pipes)")
        print("  --no-probe не проверять пагинацию живыми запросами")
        return 2
    url = urls[0]
    from redcat.core import safe_stdout
    safe_stdout.enable()
    fetch = http_fetcher()
    try:
        sample = fetch(url)
    except Exception as e:  # noqa: BLE001 — пользователю нужен внятный текст, а не traceback
        print(f"Адрес не ответил: {type(e).__name__}: {str(e)[:200]}")
        return 1
    res = build_spec(url, sample["content"], key="", title="",
                     fetcher=None if no_probe else fetch)
    spec, report = res["spec"], res["report"]
    if as_json:
        print(json.dumps(spec, ensure_ascii=False, indent=2))
        return 0
    print(f"Записей в образце: {report['records_count']}   "
          f"уверенность: {report['confidence']}")
    print(f"Категории: {', '.join(report['categories']) or '—'}")
    print("Спек:")
    for key in ("parse_strategy", "xml_record_tag", "data_path", "total_path",
                "id_field", "name_field", "page_size_param", "page_number_param",
                "numeric_fields", "group_fields", "track_fields", "required_fields",
                "derived", "consistency_checks", "split_param"):
        if spec.get(key) not in (None, "", [], {}):
            print(f"  {key:<19} {json.dumps(spec[key], ensure_ascii=False)}")
    print("Отчёт автогенератора:")
    for n in report["notes"]:
        print(f"  {_LEVEL_MARK.get(n['level'], '?')} [{n['kind']}] {n['text']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
