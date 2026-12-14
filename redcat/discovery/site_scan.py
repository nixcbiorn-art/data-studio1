"""site_scan — сбор кандидатов API-эндпоинтов с ОДНОГО сайта.

Откуда берём URL (в порядке «доверия»): снимок реальных XHR из браузера,
встроенный в страницу JSON (__NEXT_DATA__ / JSON-LD / application/json),
Sitemap из robots.txt, <link rel=alternate>, пути из атрибутов и текста
HTML, строки-пути из JS-бандлов того же хоста. Чужие хосты не собираем
вовсе — дешевле отклонить на этапе сбора, чем тратить бюджет проб и
допускать запросы «мимо» сайта.

Почему не «просканировать всё»: приложение работает ТОЛЬКО GET'ами
(api_guard), и мы не должны превращаться в сканер-хаммер. Поэтому —
бюджеты: max_candidates, max_probes, задержка на хост, таймаут запроса и
общий wall-budget. По исчерпании любого из них скан останавливается
аккуратно: возвращает собранное + stopped_reason, а не падает и не
«добирает» поверх лимита.

Никакого исполнения чужого JS (бандлы читаются как текст), никаких POST,
никаких логин-ручек и credentials. robots.txt Disallow уважается:
запрещённый путь отбрасывается ещё ДО запроса.
"""
from __future__ import annotations

import json
import re
import time
from functools import lru_cache
from urllib.parse import urljoin, urlsplit

from redcat.data import dataops
from redcat.discovery import api_filter
from redcat.web.web_http_util import _assert_public_url

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/122.0.0.0 Safari/537.36")

DEFAULT_TIMEOUT = 15          # секунд на сбор: robots, главная, бандл
PROBE_TIMEOUT = 30            # проба эндпоинта: фид квартир бывает в десятки МБ
HOST_DELAY = 0.25             # пауза между запросами на хост: не DoSим чужой API
WALL_BUDGET = 120             # общий бюджет скана, сек
MAX_CANDIDATES = 40
MAX_PROBES = 25               # проверок эндпоинтов с ответом
MAX_BUNDLE_BYTES = 2 * 1024 * 1024
MAX_BUNDLES = 3               # бандлов вслепую скачиваем мало: они большие
MAX_SITEMAPS = 3
MAX_SITEMAP_URLS = 25
MAX_PAGE_URLS = 15            # «без фанатизма»: с одной страницы — горстка путей
MAX_BUNDLE_HITS = 10          # путевых строк из одного бандла (лучшие по весу)

# Что в минифицированном бандле выглядит как Каталог, а не как служебная ручка.
# Вес только для порядка внутри лимита: отклонять по нему мы не имеем права —
# решение принимает api_filter по содержимому ответа.
_CATALOG_WORDS = ("flat", "apartment", "offer", "object", "propert", "estate",
                  "lot", "complex", "building", "project", "catalog", "listing",
                  "stock", "unit", "search", "filter", "section", "floors")


def _catalog_weight(path: str) -> int:
    low = path.lower()
    return sum(1 for w in _CATALOG_WORDS if w in low)

# Источники кандидатов в приоритетном порядке: то, что сайт САМ объявил
# машиночитаемым, интереснее строк из минифицированного JS.
_SOURCE_RANK = {"browser_xhr": 0, "embedded": 1, "robots": 2, "sitemap": 3,
                "html_link": 4, "html_attr": 5, "html_path": 6,
                "js_bundle": 7}

_RE_ATTRISH = re.compile(
    r"""((?:data-[a-z0-9_-]+|[a-z0-9_-]*(?:api|ajax|json)[a-z0-9_-]*))"""
    r"""\s*=\s*["']([^"']{2,220})["']""", re.I)
_RE_SCRIPT_SRC = re.compile(r"""<script\b[^>]*\bsrc=["']([^"']+)["']""", re.I)
_RE_LINK_TAG = re.compile(r"<link\b[^>]*>", re.I)
_RE_HREF = re.compile(r"""href=["']([^"']+)["']""", re.I)
_RE_REL = re.compile(r"""rel=["']([^"']*)["']""", re.I)
_RE_TYPE = re.compile(r"""type=["']([^"']*)["']""", re.I)
# Пути-кандидаты в тексте страницы. Кроме «классических» api/rest/feed/export
# берём ajax, graphql, wp-json и версионный корень /v1, /v2: на живых сайтах
# выдача сидит именно там, а сканер её раньше даже не запрашивал. Регулярка
# остаётся узкой — лучше недособрать, чем утонуть в шуме навигации.
_RE_PATHS = re.compile(
    r"""["'(]((?:https?://[^\s"'()<>\]]+)?/"""
    r"""(?:api|backend/api|rest|feeds?|export|ajax|graphql|wp-json|v\d+"""
    r"""|local/ajax|bitrix)"""
    r"""[^\s"'()<>\]]{0,140})""", re.I)
_RE_QUERYPATH = re.compile(r"""["'](/[A-Za-z0-9_./-]{2,60}\?[^"'\s]{1,120})["']""")
_RE_JS_STR = re.compile(r"""["'`]([^"'`\\\s]{3,160})["'`]""")
_RE_JS_HINT = re.compile(
    r"^/(?:api|backend|rest|feeds?|export|ajax|graphql|wp-json|v\d+"
    r"|local/ajax|bitrix)"
    r"|(?:/api/|/backend/|/rest/|/feed|/export|/ajax/|/graphql|/wp-json/"
    r"|/v\d+/|local/ajax/|bitrix|commerce)", re.I)
_RE_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>", re.I)
_RE_TEMPLATE = re.compile(r"(\$\{|%s|%d|<%|\{\{)")


def _norm_host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _clean(url: str) -> str:
    r"""Абсолютный вид + отрезанный фрагмент: #якорь — тот же эндпоинт.
    Хвост из `\` — артефакт экранирования внутри JS-строки, в URL его нет."""
    url = url.split("#", 1)[0].strip()
    return url.rstrip("\\")


# Минифицированный JS выдаёт за «пути» куски шаблонных строк и условий вида
# `),!(t.isPageOfComplex&&t.links.length>0)||...`. В URL таких символов быть не
# может, поэтому путь проверяем строго, а query — мягко (в нём бывает и скобка,
# и запятая: city=1,2&in=(1;2)). Лучше недособирать, чем слать GET в мусор.
_RE_PATH_OK = re.compile(r"^/[A-Za-z0-9._~%+@:/;,=-]*$")
_RE_QUERY_OK = re.compile(r"^[A-Za-z0-9._~%+@:/;&,=\[\]()!*$'~-]*$")


def _looks_like_url(url: str) -> bool:
    """Похоже ли собранное «что-то» на адрес. Строгие path и мягкая query
    дешевле, чем объяснять пользователю 404 по мусорной строке из бандла."""
    if len(url) > 300:
        return False
    parts = urlsplit(url)
    path = parts.path or "/"          # "https://site.ru" — это тот же корень
    if not path.startswith("/") or not _RE_PATH_OK.match(path):
        return False
    if parts.query and not _RE_QUERY_OK.match(parts.query):
        return False
    return True


class _Budget:
    """Счётчики запросов и времени. Один на весь скан.

    Разделяем «сбор» (robots/sitemap/HTML/бандлы) и «пробы» (GET эндпоинта
    за данными): max_probes ограничивает именно пробы — иначе проверка
    пагинации одного принятого кандидата сожрёт весь лимит, и остальным
    кандидатам не хватит даже первого взгляда.
    """

    def __init__(self, fetch, timeout=DEFAULT_TIMEOUT, delay=HOST_DELAY,
                 wall_budget=WALL_BUDGET, max_probes=MAX_PROBES, blocked=None,
                 probe_timeout=None):
        self.fetch = fetch
        self.timeout = timeout
        # Проба тянет целый фид, а не страницу: 15 с хватает главной, но
        # Яндекс-фид на 30 МБ с медленного хоста обрывался и выглядел мёртвым.
        # Явно заданный probe_timeout имеет приоритет (нужен тестам/отладке).
        self.probe_timeout = int(probe_timeout or PROBE_TIMEOUT)
        self.delay = delay
        self.max_probes = max_probes
        self.deadline = time.monotonic() + wall_budget
        self.wall_budget = wall_budget
        self.probes = 0
        self.last_url = ""
        self.stop_reason = ""
        # Предикат «сайт просил сюда не ходить». Ставится после разбора
        # robots.txt и действует на ВСЕ запросы, включая пробы пагинации:
        # Disallow, который обходят вторым запросом, — не уважение, а видимость.
        self.blocked = blocked

    def out_of_time(self) -> bool:
        if time.monotonic() >= self.deadline:
            self.stop_reason = (f"истёк общий бюджет времени "
                                f"({self.wall_budget} с)")
            return True
        return False

    def _get(self, url, headers=None, max_bytes=None, timeout=None):
        if self.out_of_time():
            return None
        if self.blocked is not None and self.blocked(url):
            raise _FetchError(url, "robots.txt запрещает этот путь — "
                                   "запрос не отправлен")
        time.sleep(self.delay)
        try:
            resp = self.fetch(url, headers=headers or {"User-Agent": USER_AGENT},
                              timeout=timeout or self.timeout)
        except Exception as e:  # noqa: BLE001 — чужой сайт может умирать как хочет
            raise _FetchError(url, e)
        self.last_url = url
        raw = getattr(resp, "content", b"") or b""
        if max_bytes and len(raw) > max_bytes:
            raw = raw[:max_bytes]
        status = getattr(resp, "status_code", 200)
        ctype = ""
        try:
            ctype = (resp.headers.get("Content-Type") or "").lower()
        except Exception:  # noqa: BLE001
            pass
        text = None
        if isinstance(raw, (bytes, bytearray)):
            text = raw.decode("utf-8", errors="replace")
        else:                                  # тестовый fake: content=str
            text = raw
            raw = raw.encode("utf-8", errors="replace")
        payload = None
        if status < 400:
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
        return {"status": status, "content_type": ctype, "bytes": raw,
                "json": payload if isinstance(payload, (dict, list)) else None,
                "text": text}

    def collect_get(self, url, headers=None, max_bytes=None):
        """Запрос ФАЗЫ СБОРА (robots/sitemap/HTML/бандл). Ошибки не роняют скан."""
        return self._get(url, headers, max_bytes)

    def probe(self, url):
        """GET эндпоинта за данными — лимитируется max_probes."""
        if self.probes >= self.max_probes:
            self.stop_reason = (f"исчерпан бюджет проб (max_probes="
                                f"{self.max_probes})")
            return None
        if self.out_of_time():
            return None
        self.probes += 1
        return self._get(url, headers={"User-Agent": USER_AGENT,
                                       "Accept": "application/json, "
                                                 "application/xml, text/xml;q=0.8"},
                         timeout=self.probe_timeout)

    def json_fetcher(self):
        """Ленивый fetcher для spec_autogen: пагинация проверяется на живом
        эндпоинте, но каждый запрос — из того же бюджета проб."""
        def _f(u):
            if self.probes >= self.max_probes:
                raise dataops.DataError("бюджет проб исчерпан")
            if self.out_of_time():
                raise dataops.DataError("истёк бюджет времени")
            self.probes += 1
            try:
                data = self._get(u, headers={"User-Agent": USER_AGENT,
                                             "Accept": "application/json"},
                                 timeout=self.probe_timeout)
            except _FetchError as e:
                # robots/транспорт — не повод ронять spec_autogen: тот ловит
                # ошибку fetcher'а и честно пишет «проба пагинации не удалась».
                raise dataops.DataError(str(e.reason))
            if data is None:
                raise dataops.DataError("бюджет исчерпан")
            content = data["json"]
            if content is None and data["text"] and \
                    data["text"].lstrip().startswith("<"):
                # XML-фид: spec_autogen понимает словари, отдаём ему записи
                recs, _ = api_filter.extract_records(None, data["bytes"], u)
                content = {"data": recs}
            return {"content": content, "status": data["status"]}
        return _f


class _FetchError(Exception):
    """Ошибка транспорта отдельного GET'а. collect-запросы её глотают с
    заметкой в errors, probe-запросы превращают в причину отказа — чужой
    сайт имеет право лежать, скан от этого не должен падать."""

    def __init__(self, url, reason):
        super().__init__(f"{url}: {reason}")
        self.url = url
        self.reason = reason

    def note(self) -> dict:
        from redcat.sources.reg_core import mask_url_secrets
        # Для текстовой причины (robots) префикс "str:" только замусоривает
        # вывод; имя класса уместно, когда прилетело исключение транспорта.
        text = (self.reason if isinstance(self.reason, str)
                else f"{type(self.reason).__name__}: {self.reason}")
        return {"stage": "fetch", "url": mask_url_secrets(str(self.url)),
                "error": text}


# ──────────────────────────────────────────────────────────────
#  robots.txt
# ──────────────────────────────────────────────────────────────
def _parse_robots(text: str) -> dict:
    """Среди всех user-agent групп берём только "*": выбирать поведение под
    свой UA было бы хитростью, а не уважением."""
    robots = {"checked": True, "usable": False, "disallow": [],
              "allow": [], "sitemaps": []}
    if not text:
        return robots
    in_star = None
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "sitemap" and value:
            robots["sitemaps"].append(value)
        elif key == "user-agent":
            in_star = value == "*"
        elif in_star and key == "disallow" and value:
            robots["disallow"].append(value)
            robots["usable"] = True
        elif in_star and key == "allow" and value:
            robots["allow"].append(value)
    return robots


@lru_cache(maxsize=512)
def _rule_matcher(rule: str):
    """Правило robots → проверка «попадает ли». RFC 9309 знает только префикс,
    но живые robots.txt (в т.ч. фидеров из config/sources_external) пишут
    по- Яндекс/Google-стилю: `/*?`, `/*.pdf`, `/goto*`, `$` в конце.
    Уважать только буквальное начало — значит «не заметить» реальный запрет,
    поэтому поддерживаем `*` и финальный `$`, а сопоставляем с path+query.
    """
    if rule.endswith("$"):
        body, anchored = rule[:-1], True
    else:
        body, anchored = rule, False
    parts = body.split("*")
    rx = ".*".join(re.escape(p) for p in parts)
    # Ведущая "*" ловит любой путь: "/*?" становится "/?.*" по паре path+query.
    return re.compile("^" + rx + ("$" if anchored else ""))


def _robots_target(url: str) -> str:
    p = urlsplit(url)
    return (p.path or "/") + (("?" + p.query) if p.query else "")


def _robots_blocks(robots: dict, url: str) -> bool:
    """Перекрывание правил: выигрывает самое длинное сработавшее (RFC 9309 и
    практика Google/Яндекс), при равной длине — Allow."""
    if not robots.get("usable"):
        return False
    target = _robots_target(url)
    best_len, blocked = -1, False
    for rules, blocked_flag in (tuple(robots.get("disallow") or ()), True), \
                              (tuple(robots.get("allow") or ()), False):
        for rule in rules:
            if not rule:
                continue
            if _rule_matcher(rule).match(target) and len(rule) > best_len:
                best_len, blocked = len(rule), blocked_flag
    return blocked


# ──────────────────────────────────────────────────────────────
#  Сборщики кандидатов (каждый — про один источник правды на странице)
# ──────────────────────────────────────────────────────────────
class _Collector:
    def __init__(self, site_url, site_host, allowed_hosts, budget, errors):
        self.site_url = site_url
        self.site_host = site_host
        self.allowed = allowed_hosts
        self.budget = budget
        self.errors = errors
        self.cands: list = []
        self.seen: set = set()
        self.dropped = 0

    def add(self, url, source, content=None, raw=None):
        url = _clean(url)
        if not url or url in self.seen:
            return
        if not _looks_like_url(url):
            return                        # мусор из минифицированного JS
        if not api_filter.same_site(url, self.site_host, self.allowed):
            # Удалённый хост не получит от нас НИ ОДНОГО запроса; если он
            # приехал из robots/sitemap — учтём это как отклонённого.
            self.dropped += 1
            self.seen.add(url)
            self.cands.append({"url": url, "source": source,
                               "_foreign": True})
            return
        if _RE_TEMPLATE.search(url):
            return                        # шаблонные {$...} строки из бандлов
        if url.startswith("data:") or url.startswith(("mailto:", "tel:",
                                                      "javascript:", "blob:")):
            return
        self.seen.add(url)
        cand = {"url": url, "source": source}
        if content is not None:
            cand["content"] = content
            if raw is not None:
                cand["raw"] = raw
        self.cands.append(cand)

    # --- HTML -----------------------------------------------------
    def from_html(self, html: str):
        page_urls = self._paths_from_text(html)
        for m in _RE_LINK_TAG.finditer(html):
            tag = m.group(0)
            href_m = _RE_HREF.search(tag)
            if not href_m:
                continue
            href = href_m.group(1)
            rel = (_RE_REL.search(tag).group(1).lower()
                   if _RE_REL.search(tag) else "")
            typ = (_RE_TYPE.search(tag).group(1).lower()
                   if _RE_TYPE.search(tag) else "")
            absu = urljoin(self.site_url, href)
            if "alternate" in rel and any(
                    t in typ for t in ("rss", "atom", "json", "xml")):
                self.add(absu, "html_link")
            elif absu.lower().split("?", 1)[0].endswith((".json", ".xml")):
                self.add(absu, "html_link")
        for m in _RE_ATTRISH.finditer(html):
            value = m.group(2)
            if "/" in value and re.search(
                    r"(api|feed|json|xml|rest|export|commerce|ajax|graphql"
                    r"|wp-json)", value, re.I):
                self.add(urljoin(self.site_url, value), "html_attr")
        # Слотов на пробы мало: сначала каталожные пути (/api/flats), потом
        # всё остальное. Это только порядок — вердикт по-прежнему за телом.
        page_urls.sort(key=lambda u: (-_catalog_weight(u), len(u), u))
        for u in page_urls[:MAX_PAGE_URLS]:
            self.add(urljoin(self.site_url, u), "html_path")
        # Встроенный JSON — сам контент страницы, не отдельный запрос.
        strategy = src_detect_strategy(html)
        if strategy:
            self.add(self.site_url, "embedded", content=html,
                     raw=html.encode("utf-8", errors="replace"))

    def _paths_from_text(self, html: str):
        found = []
        for rx in (_RE_PATHS, _RE_QUERYPATH):
            for m in rx.finditer(html):
                u = m.group(1)
                if u not in found:
                    found.append(u)
        return found

    def bundles(self, html: str):
        """Строки-пути из JS-бандлов своего хоста (или явно разрешённого).
        Бандл читается как текст: исполнение чужого JS запрещено инвариантом
        и просто опасно."""
        script_urls, prio = [], []
        for m in _RE_SCRIPT_SRC.finditer(html):
            su = urljoin(self.site_url, m.group(1))
            host = _norm_host(su)
            if host != self.site_host and not api_filter.same_site(
                    su, self.site_host, self.allowed):
                continue
            (prio if _RE_JS_HINT.search(su) or re.search(
                r"(app|main|bundle|chunk)", su, re.I) else script_urls).append(su)
        for su in (prio + script_urls)[:MAX_BUNDLES]:
            if self.budget.out_of_time():
                break
            try:
                data = self.budget.collect_get(su, max_bytes=MAX_BUNDLE_BYTES)
            except _FetchError as e:
                self.errors.append(e.note())
                continue
            if not data or data["status"] >= 400:
                continue
            strings = []
            for m in _RE_JS_STR.finditer(data["text"] or ""):
                s = m.group(1)
                if _RE_JS_HINT.search(s):
                    strings.append(s)
                if len(strings) >= 200:            # не перебираем весь бандл
                    break
            # Мест на пробу мало, поэтому берём не «первые попавшиеся», а
            # самые похоже-каталожные: /api/flats/ важнее, чем /api/landing/.
            strings.sort(key=lambda s: (-_catalog_weight(s), len(s), s))
            for s in strings[:MAX_BUNDLE_HITS]:
                # относительный "/api/..." клеим к корню сайта, абсолютный
                # urljoin протаскивает как есть (и он пройдёт проверку хоста)
                self.add(urljoin(self.site_url, s), "js_bundle")

    # --- sitemap ---------------------------------------------------
    def sitemaps(self, robots: dict):
        sm_urls = [urljoin(self.site_url, s) for s in robots.get("sitemaps") or []]
        if not sm_urls:
            sm_urls = [urljoin(self.site_url, "/sitemap.xml")]
        listed = 0
        for sm in sm_urls[:MAX_SITEMAPS]:
            if self.budget.out_of_time() or listed >= MAX_SITEMAP_URLS:
                break
            try:
                data = self.budget.collect_get(sm)
            except _FetchError as e:
                self.errors.append(e.note())
                continue
            if not data or data["status"] >= 400:
                continue
            for m in _RE_LOC.finditer(data["text"] or ""):
                loc = m.group(1)
                low = loc.lower().split("?", 1)[0]
                # Берём машиночитаемое: фиды (.xml/.json) и API-пути.
                # HTML-страницы из sitemap — это страницы для людей, их
                # соберёт pass по HTML, не здесь.
                if low.endswith((".xml", ".json")) or _RE_JS_HINT.search(
                        urlsplit(loc).path):
                    self.add(loc, "sitemap")
                    listed += 1
                    if listed >= MAX_SITEMAP_URLS:
                        break


def _detect_strategy_wrap():
    from redcat.sources.reg_suggest import _detect_parse_strategy

    def detect(text):
        s = _detect_parse_strategy(text)
        return s if s in ("next_data", "json_ld", "embedded_json") else ""
    return detect


src_detect_strategy = _detect_strategy_wrap()


def _suggest_key(site_url: str, url: str) -> str:
    """Техническое имя источника: хост + самый «говорящий» сегмент пути."""
    host = _norm_host(site_url).replace("www.", "").split(".")[0]
    segs = [s for s in (urlsplit(url).path or "").split("/") if s]
    meaningful = [s for s in segs
                  if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{2,20}", s)][:2]
    tail = "_".join(meaningful[-2:]) if meaningful else "api"
    key = f"{host}_{tail}".lower()
    return re.sub(r"[^a-z0-9_]+", "_", key)[:40].strip("_") or "discovered"


def _suggest_title(site_url: str, url: str) -> str:
    host = _norm_host(site_url).replace("www.", "")
    segs = [s for s in (urlsplit(url).path or "").split("/") if s]
    tail = segs[-1].replace("_", " ") if segs else "API"
    return f"{host} — {tail}"[:80]


def _empty_scan_reason(errors: list, robots: dict, mode: str) -> str:
    """Почему скан не собрал ни одного кандидата.

    Пустой stopped_reason при ok=True читается как «всё в порядке, просто
    адресов нет», хотя чаще всего сайт просто не ответил. Причина должна быть
    названа тем же фактом, который её вызвал: ошибкой транспорта, запретом
    robots.txt или действительно пустой разметкой — а не догадкой.
    """
    texts = [str((e or {}).get("error") if isinstance(e, dict) else e)
             for e in errors]
    texts = [t for t in texts if t]
    forbidden = [t for t in texts if "robots.txt запрещает" in t]
    if texts and len(forbidden) == len(texts):
        return ("главная страница и карта сайта закрыты robots.txt — скан не "
                "обходит запреты, поэтому собирать было нечего")
    if texts:
        kinds: dict = {}
        for t in texts:
            kind = t.split(":")[0].strip() or "ошибка"
            kinds[kind] = kinds.get(kind, 0) + 1
        top = max(kinds, key=lambda k: kinds[k])
        hint = ("" if mode == "browser" else
                " — у одностраничников адреса рождаются только в JS, "
                "попробуйте режим «через браузер»")
        return (f"сайт не ответил ни на один запрос ({top}, ошибок: "
                f"{len(texts)}); собирать было нечего{hint}")
    if robots.get("usable") and robots.get("disallow"):
        return ("разметка главной страницы не содержит адресов, а robots.txt "
                "запрещает большую часть путей — кандидатов не нашлось")
    return ("ни в HTML главной страницы, ни в robots.txt или карте сайта "
            "адресов, похожих на API, не обнаружено")


# Основные причины отказа — по ним скан сворачивает «ничего не принято» в
# одну честную строку, а не заставляет человека читать 9 карточек.
_REJECT_KINDS = (
    ("разноформенные", "разноформенные списки: меню и справочники вместо "
                       "однородной выдачи"),
    ("ни одной core-категории", "адреса без полей недвижимости (карты страниц, "
                               "новости, sitemap'ы)"),
    ("скор", "списки-справочники без ключевых полей"),
    ("не извлекается", "ответы без списка записей"),
    ("чужой хост", "чужие хосты вне allow-list"),
    ("robots.txt запрещает", "запреты robots.txt"),
    ("HTTP", "эндпоинты, которые не ответили нормально"),
    ("антибот", "антибот-челленджи вместо данных"),
    ("бюджет", "кандидаты, не проверенные из-за бюджета"),
)


_REJECT_KINDS_LABELS = {k: lbl for k, lbl in _REJECT_KINDS}


def _plural(n: int, one: str, few: str, many: str) -> str:
    """Русская форма числительного: 1 адрес, 2 адреса, 5 адресов."""
    n = abs(int(n)) % 100
    if 11 <= n <= 14:
        return many
    tail = n % 10
    if tail == 1:
        return one
    if 2 <= tail <= 4:
        return few
    return many


def _no_accept_reason(rejected: list, mode: str) -> str:
    """Одним предложением: почему из собранных адресов не годен ни один."""
    if not rejected:
        return ""
    kinds: dict = {}
    for e in rejected:
        for r in (e.get("reasons") or [""]):
            key = next((k for k, _lbl in _REJECT_KINDS if k in r), None)
            if key:
                kinds[key] = kinds.get(key, 0) + 1
                break
    total = f"{len(rejected)} {_plural(len(rejected), 'адрес', 'адреса', 'адресов')}"
    if not kinds:
        return (f"просмотрено {total}, ни один не прошёл фильтр"
                " — причины по каждому кандидату ниже")
    top = sorted(kinds.items(), key=lambda kv: -kv[1])[:2]
    what = ", ".join(f"{_REJECT_KINDS_LABELS.get(k, k)} ({n})" for k, n in top)
    hint = ("" if mode == "browser" else
            "; если сайт одностраничный и данные приходят по XHR, запустите "
            "скан в режиме «через браузер»")
    return f"просмотрено {total}, годных нет: {what}{hint}"


# ──────────────────────────────────────────────────────────────
#  ПУБЛИЧНАЯ ТОЧКА
# ──────────────────────────────────────────────────────────────
def discover(site_url: str, mode: str = "http", max_probes: int = MAX_PROBES,
             allowed_hosts=(), on_progress=None,
             max_candidates: int = MAX_CANDIDATES, timeout: int = DEFAULT_TIMEOUT,
             wall_budget: int = WALL_BUDGET, delay: float = HOST_DELAY,
             fetch=None) -> dict:
    """Скан сайта: кандидаты → фильтр → ранжированный вывод со спеками.

    Возвращает {ok, site, probed, collected, accepted, rejected,
    stopped_reason, robots, errors}. Принятые элементы содержат spec/report
    из spec_autogen.build_spec (пагинация проверена живыми запросами в
    пределах бюджета) и validation из spec_validator.

    fetch — инъекция транспорта для офлайн-тестов; с ней SSRF-проверка
    пользовательского URL пропускается осознанно: запросы никуда кроме
    фейка не уходят, а DNS-резолюв в тесте был бы тестом на домен-лист IANA.
    С сетью по умолчанию путь один: public_get с проверкой каждого редиректа.
    """
    site_url = (site_url or "").strip()
    if not site_url.startswith(("http://", "https://")):
        raise dataops.DataError("Укажите полный адрес сайта, начиная с https://")
    if fetch is None:
        from redcat.web.web_http_util import public_get
        _assert_public_url(site_url)          # локальная сеть/метаданные — нельзя
        fetch = lambda u, headers=None, timeout=None: public_get(  # noqa: E731
            u, headers=headers, timeout=timeout or DEFAULT_TIMEOUT)

    site_host = _norm_host(site_url)
    errors: list = []
    budget = _Budget(fetch, timeout=timeout, delay=delay,
                     wall_budget=wall_budget, max_probes=max_probes)

    def progress(**kw):
        if on_progress:
            try:
                merged = {"stage": "", "collected": len(collector.cands) if collector else 0,
                          "probed": budget.probes, "accepted": 0}
                merged.update(kw)
                on_progress(merged)
            except Exception:  # noqa: BLE001 — прогресс не роняет скан
                pass

    collector = None
    # 1. robots.txt — и как источник sitemap, и как источник запретов.
    robots = {"checked": False, "usable": False, "disallow": [],
              "allow": [], "sitemaps": []}
    try:
        data = budget.collect_get(urljoin(site_url, "/robots.txt"))
        if data and data["status"] < 400:
            robots = _parse_robots(data["text"] or "")
    except _FetchError as e:
        robots["checked"] = True
        errors.append(e.note())
    if robots.get("usable"):
        # С этого момента ни один GET (включая пробы пагинации) не уходит
        # на запрещённый путь. Сам robots.txt — исключение: его мы читаем,
        # чтобы вообще узнать правила.
        def _blocked(u, _r=robots):
            return (urlsplit(u).path != "/robots.txt"
                    and _robots_blocks(_r, u))
        budget.blocked = _blocked
    progress(stage="robots", robots=robots)

    # 2. Главная страница сайта.
    collector = _Collector(site_url, site_host, tuple(allowed_hosts or ()),
                           budget, errors)
    page_html = ""
    try:
        data = budget.collect_get(site_url)
        if data and data["status"] < 400:
            page_html = data["text"] or ""
    except _FetchError as e:
        errors.append(e.note())

    # 3. Снимок реальных XHR (браузер) — только по явной просьбе.
    if mode == "browser":
        for u, payload in _browser_xhr(site_url, budget, errors):
            collector.add(u, "browser_xhr", content=payload)
    progress(stage="collect")

    if page_html:
        collector.from_html(page_html)
        collector.bundles(page_html)
        collector.sitemaps(robots)
    else:
        # Антибот может не давать главную, но /sitemap.xml часто открыт:
        # один вежливый запрос вместо «скан не собрал ничего».
        collector.sitemaps({"sitemaps": [], "usable": False})
    progress(stage="collect", collected=len(collector.cands))

    # 4. Лимит кандидатов: режем по приоритету источников, остаток — в причину.
    foreign = [c for c in collector.cands if c.get("_foreign")]
    ordinary = [c for c in collector.cands if not c.get("_foreign")]
    ordinary.sort(key=lambda c: (_SOURCE_RANK.get(c["source"], 9), c["url"]))
    stopped = budget.stop_reason
    if len(ordinary) > max_candidates:
        dropped_n = len(ordinary) - max_candidates
        ordinary = ordinary[:max_candidates]
        stopped = stopped or (f"кандидатов больше лимита: отброшено "
                              f"{dropped_n} низкорейтинговых "
                              f"(max_candidates={max_candidates})")
    cands = foreign + ordinary
    if not cands and not stopped:
        stopped = _empty_scan_reason(errors, robots, mode)

    # 5. Пробы + фильтр.
    accepted, rejected = [], []
    allowed = tuple(allowed_hosts or ())
    for cand in cands:
        is_foreign = bool(cand.pop("_foreign", False))
        host_ok = (not is_foreign) and api_filter.same_site(
            cand["url"], site_host, allowed)
        robots_blocked = _robots_blocks(robots, cand["url"])
        # Отсев ДО запроса — это и обещание продукта (Disallow не пробивается),
        # и экономия: зачем слать GET в метрику, если она отклонена по URL.
        pre = api_filter.precheck_reasons(cand["url"], host_ok=host_ok,
                                          robots_blocked=robots_blocked)
        data = None
        if not pre and "content" not in cand:
            try:
                data = budget.probe(cand["url"])
            except _FetchError as e:
                errors.append(e.note())
                data = {"status": 0, "content_type": "", "bytes": b"",
                        "json": None,
                        "text": f"ошибка транспорта: {e.reason}"}
        entry = api_filter.inspect_candidate(
            cand, data, host_ok=host_ok, robots_blocked=robots_blocked)
        if entry["verdict"] == "accept":
            accepted.append(entry)
        else:
            rejected.append(entry)
        progress(stage="probe", current=cand["url"],
                 accepted=len(accepted), collected=len(cands))

    # 6. Дедуп семейств: одна форма ответа = один источник.
    accepted, dups = api_filter.dedupe(accepted)
    rejected.extend(dups)

    # 7. Спек для принятых — spec_autogen с живым fetcher'ом в пределах бюджета.
    live_fetcher = budget.json_fetcher()
    for entry in accepted:
        has_budget = (budget.probes < budget.max_probes
                      and time.monotonic() < budget.deadline)
        api_filter.finalize(entry, live_fetcher if has_budget else None,
                            key=_suggest_key(site_url, entry["url"]),
                            title=_suggest_title(site_url, entry["url"]))
        if not has_budget:
            entry["reasons"].append(
                "бюджет исчерпан — пагинация не проверена живыми запросами, "
                "спек построен по одному образцу")
        progress(stage="finalize", current=entry["url"],
                 accepted=len(accepted), collected=len(cands))

    accepted.sort(key=lambda e: -e["score"])
    api_filter.strip_ctx(accepted + rejected)
    stopped = budget.stop_reason or stopped
    if not accepted and rejected and not stopped:
        stopped = _no_accept_reason(rejected, mode)

    result = {
        "ok": True,
        "site": site_url,
        "probed": budget.probes,
        "collected": len(cands),
        "accepted": accepted,
        "rejected": rejected,
        "stopped_reason": stopped,
        "robots": robots,
        "errors": errors,
        # правила фильтра — чтобы фронт показывал ту же мерку, по которой
        # решал сервер, а не свои догадки про «хороший скор».
        "criteria": {
            "accept_threshold": api_filter.ACCEPT_THRESHOLD,
            "min_records": api_filter.MIN_RECORDS,
            "min_homogeneity": round(api_filter.MIN_HOMOGENEITY * 100),
        },
    }
    progress(stage="done", accepted=len(accepted), collected=len(cands))
    return result


def _browser_xhr(site_url: str, budget: _Budget, errors: list):
    """(url, json) реальных XHR-ответов фидера.

    Основной путь слушает page.on("response") — capture_json_responses
    возвращает только тела без URL, а без адреса кандидата мы не можем
    ни проверить хост, ни потом по этому адресу собирать.
    """
    out = []
    try:
        from redcat.collection.browser_fetch import BrowserFetcher
    except ImportError as e:
        errors.append({"stage": "browser", "url": site_url,
                       "error": f"Playwright недоступен: {e}"})
        return out
    try:
        with BrowserFetcher("site_scan", headless=True) as fb:
            page = getattr(fb, "_page", None)
            if page is not None:
                captured = []

                def _on(resp):
                    try:
                        ct = (resp.headers.get("content-type") or "").lower()
                        if "json" not in ct:
                            return
                        captured.append((resp.url, resp.json()))
                    except Exception:  # noqa: BLE001 — не наш контент
                        pass

                page.on("response", _on)
                page.goto(site_url, wait_until="domcontentloaded")
                # Ждём, пока фидер догрузит XHR: пауза вписана в wall-budget,
                # дольше ждать — значит отъедать бюджет у проб.
                remain = max(0.0, budget.deadline - time.monotonic())
                page.wait_for_timeout(int(min(8.0, remain) * 1000))
                out = captured
            else:  # старый/иной BrowserFetcher без _page — хотя бы тела
                for payload in fb.capture_json_responses(site_url, ""):
                    out.append((site_url, payload))
    except Exception as e:  # noqa: BLE001 — браузер упал, скан продолжается на http
        errors.append({"stage": "browser", "url": site_url,
                       "error": f"{type(e).__name__}: {e}"})
    return out
