"""web_routes_probe — пробные запросы к источникам."""
from __future__ import annotations

import json
import time
from redcat.data import dataops
from redcat.sources import registry as src
from redcat.sources import spec_autogen, spec_validator
from redcat.web.web_http_util import (
    _assert_public_url, _is_redcat_host, non_secret_params, public_get,
)
from redcat.web.web_telegram import read_env_token


def _substitute(url: str, allowed_keys=None) -> str:
    """Подставляет в {параметр} только не-секретные значения из окружения.

    src.env_params() возвращает ВСЕ REDCAT_* переменные, включая токен
    доступа и пароли IMAP/SMTP — они не должны уезжать на произвольный
    хост. Если источник объявил allowed_params, подставляются только они.
    """
    params = non_secret_params(src.env_params())
    allow = ({str(x) for x in allowed_keys} if allowed_keys else None)
    for key, value in params.items():
        if allow is not None and key not in allow:
            continue
        url = url.replace("{" + key + "}", str(value))
    return url


class ProbeRoutes:
    """Пробные запросы к источникам."""

    def _probe(self, b):
        url = (b.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise dataops.DataError("Укажите полный адрес, начиная с https://")
        # Секреты из .env в пользовательский URL не подставляем.
        url = _substitute(url, b.get("allowed_params") or None)
        # Внутрь локальной сети и на метаданные облака не ходим.
        _assert_public_url(url)
        token = (b.get("token") or read_env_token()).strip()
        started = time.perf_counter()

        if b.get("fetch_mode") == "browser":
            try:
                from redcat.collection import browser_fetch
            except ImportError:
                return {"ok": False,
                        "error": "browser_fetch.py не найден рядом с webapp.py."}
            try:
                with browser_fetch.BrowserFetcher("probe") as fetcher:
                    html = fetcher.fetch(
                        url,
                        wait_for=b.get("browser_wait_for") or "",
                        wait_ms=int(b.get("browser_wait_ms") or 0))
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}
            ms = round((time.perf_counter() - started) * 1000)
            preview = html[:4000]
            suggestion = src.suggest_spec(
                url, None, b.get("key", ""), b.get("title", ""),
                b.get("pagination_style", "jsonapi"))
            suggestion["fetch_mode"] = "browser"
            if b.get("browser_wait_for"):
                suggestion["browser_wait_for"] = b["browser_wait_for"]
            if b.get("browser_wait_ms"):
                suggestion["browser_wait_ms"] = int(b["browser_wait_ms"])
            validation = spec_validator.validate_on_sample(
                suggestion,
                html.encode("utf-8") if isinstance(html, str) else html)
            return {"ok": True, "status": 200, "ms": ms,
                    "preview": preview, "suggestion": suggestion,
                    "validation": validation}

        headers = {"Accept": "application/json"}
        if token and _is_redcat_host(url):
            headers["Authorization"] = f"Bearer {token}"
        elif token:
            print(f"  🔒 Токен не отправлен: {url} — не redcat.ai")
        try:
            # public_get: редиректы проверяются на каждом шаге,
            # чтобы внешний хост не переадресовал запрос в локальную сеть.
            resp = public_get(url, headers=headers, timeout=25)
        except dataops.DataError:
            raise
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        ms = round((time.perf_counter() - started) * 1000)
        # Пытаемся JSON. Если не выходит — возможно, это XML или HTML,
        # и парсер нужно выбрать по содержимому. suggest_spec принимает
        # и dict, и bytes — во втором случае он сам детектит стратегию
        # (xml_tag / next_data / embedded_json / json_ld).
        payload = None
        try:
            payload = resp.json()
            content_for_suggest = payload
            preview_text = json.dumps(payload, ensure_ascii=False)[:4000]
        except ValueError:
            content_for_suggest = resp.content
            preview_text = resp.text[:4000]

        suggestion = src.suggest_spec(
            b.get("url", url), content_for_suggest, b.get("key", ""),
            b.get("title", ""), b.get("pagination_style", "jsonapi"))
        validation = spec_validator.validate_on_sample(suggestion, resp.content)
        return {"ok": resp.ok, "status": resp.status_code, "ms": ms,
                "preview": preview_text,
                "suggestion": suggestion,
                "validation": validation}

    def _probe_spec(self, b):
        """Прогоняет готовый spec на одном ответе и возвращает отчёт.

        Полезно, когда черновик уже поправлен руками: пользователь нажимает
        «Проверить spec» и сразу видит, сколько записей извлёк парсер, какие
        поля не сошлись и какие стратегии не зарегистрированы.

        Ничего не сохраняет. Регистрация источника — отдельный маршрут
        source_save / source_save_raw.
        """
        spec_dict = b.get("spec") or {}
        url = (b.get("url") or spec_dict.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise dataops.DataError("Укажите URL для проверки.")

        # Те же ограничения, что и для «живого» пробника: без секретов в URL
        # и безходов внутрь локальной сети.
        url = _substitute(url, spec_dict.get("allowed_params") or None)
        _assert_public_url(url)
        token = (b.get("token") or read_env_token()).strip()
        fetch_mode = spec_dict.get("fetch_mode") or "http"

        if fetch_mode == "browser":
            try:
                from redcat.collection import browser_fetch
            except ImportError:
                return {"ok": False,
                        "error": "browser_fetch.py не найден рядом с webapp.py."}
            spec_obj, _ = spec_validator.to_spec(spec_dict)
            strategy = (spec_obj.fetch_strategy if spec_obj else "") or "browser"
            try:
                with browser_fetch.BrowserFetcher("probe_spec") as fetcher:
                    if strategy == "browser_xhr":
                        captured = fetcher.capture_json_responses(
                            url,
                            (spec_obj.browser_xhr_pattern if spec_obj else "") or "",
                            wait_for=(spec_obj.browser_wait_for if spec_obj else "") or "",
                            wait_ms=int((spec_obj.browser_wait_ms if spec_obj else 0) or 0),
                        )
                        if not captured:
                            return {"ok": False,
                                    "error": "ни одного JSON-XHR не поймано"}
                        raw = json.dumps(captured[0], ensure_ascii=False).encode("utf-8")
                    else:
                        html = fetcher.fetch(
                            url,
                            wait_for=(spec_obj.browser_wait_for if spec_obj else "") or "",
                            wait_ms=int((spec_obj.browser_wait_ms if spec_obj else 0) or 0),
                        )
                        raw = (html.encode("utf-8")
                               if isinstance(html, str) else html)
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        else:
            headers = {"Accept": "application/json"}
            if token and _is_redcat_host(url):
                headers["Authorization"] = f"Bearer {token}"
            elif token:
                print(f"  🔒 Токен не отправлен: {url} — не redcat.ai")
            try:
                resp = public_get(url, headers=headers, timeout=25)
            except dataops.DataError:
                raise
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}
            if resp.status_code >= 400:
                return {"ok": False, "status": resp.status_code,
                        "error": resp.text[:400]}
            raw = resp.content

        validation = spec_validator.validate_on_sample(spec_dict, raw)
        return {"ok": bool(validation.get("parse_ok")),
                "validation": validation}

    # ──────────────────────────────────────────────────────────
    #  spec_autogen: «дайте мне спеку по этой ссылке» одним шагом
    # ──────────────────────────────────────────────────────────
    def _spec_autogen(self, b):
        """build_spec поверх живого ответа + валидация. Отличие от _probe:

        _probe отдаёт УГАДАННЫЙ по одному образцу черновик; здесь же спек
        достраивается эмпирически (spec_autogen): стили пагинации
        перебираются сравнением страниц, derived-колонки проверяются счётом,
        id_field — уникальностью. Поэтому fetcher — ленивая public_get-обёртка
        с лимитом запросов: пагинация проверяется на живом эндпоинте, но
        один вызов маршрута не должен превращаться в сотню запросов к чужому
        API.

        Старые маршруты probe/probe_spec не трогаем — их использует UI.
        """
        url = (b.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            raise dataops.DataError("Укажите полный адрес, начиная с https://")
        # Как в _probe: не-секретные env-параметры подставляются, секреты — нет.
        url = _substitute(url, b.get("allowed_params") or None)
        _assert_public_url(url)
        token = (b.get("token") or read_env_token()).strip()
        style = b.get("pagination_style") or "auto"
        key = b.get("key", "")
        title = b.get("title", "")

        if b.get("fetch_mode") == "browser":
            try:
                from redcat.collection import browser_fetch
            except ImportError:
                return {"ok": False,
                        "error": "browser_fetch.py не найден рядом с webapp.py."}
            try:
                with browser_fetch.BrowserFetcher("spec_autogen") as fb:
                    html = fb.fetch(url,
                                    wait_for=b.get("browser_wait_for") or "",
                                    wait_ms=int(b.get("browser_wait_ms") or 0))
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}
            raw = html.encode("utf-8") if isinstance(html, str) else html
            content = raw
            # Браузерный fetcher для перебора пагинации — это перезапуск
            # браузера на каждый стиль; дороже, чем польза. Пагинация
            # останется угаданной, остальное spec_autogen посчитает.
            fetcher = None
        else:
            headers = {"Accept": "application/json",
                       "User-Agent": "Mozilla/5.0 (compatible; RedCatStudio)"}
            if token and _is_redcat_host(url):
                headers["Authorization"] = f"Bearer {token}"

            state = {"n": 0}
            LIMIT = 12      # jsonapi/simple/offset/page_only/plain × 2 страницы

            def fetcher(u):
                if state["n"] >= LIMIT:
                    raise dataops.DataError(
                        "лимит проверочных запросов исчерпан")
                state["n"] += 1
                resp = public_get(u, headers=headers, timeout=25)
                try:
                    content_ = resp.json()
                except ValueError:
                    content_ = resp.content
                return {"content": content_, "status": resp.status_code}

            try:
                first = fetcher(url)
            except dataops.DataError:
                raise
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}
            content = first["content"]
            raw = content if isinstance(content, (bytes, bytearray)) else \
                json.dumps(content, ensure_ascii=False).encode("utf-8")

        built = spec_autogen.build_spec(url, content, key=key, title=title,
                                        pagination_style=style, fetcher=fetcher)
        validation = spec_validator.validate_on_sample(built["spec"], raw)
        return {"ok": bool(validation.get("parse_ok")),
                "spec": built["spec"],
                "report": built["report"],
                "validation": validation}
