"""web_handler — HTTP-обработчик: базовые методы, статика, диспетчеризация GET/POST."""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler
from redcat.data import dataops
from redcat.web.web_config import WEB_DIR
from redcat.web.web_data import _json_safe
from redcat.web.web_http_util import MAX_BODY_BYTES
from redcat.web.web_routes_csv import CsvRoutes
from redcat.web.web_routes_crm import CrmRoutes
from redcat.web.web_routes_data import DataRoutes
from redcat.web.web_routes_export import ExportRoutes
from redcat.web.web_routes_get import GetRoutes
from redcat.web.web_routes_post import PostRoutes
from redcat.web.web_routes_mail import MailRoutes
from redcat.web.web_routes_lab import LabRoutes
from redcat.web.web_routes_probe import ProbeRoutes
from redcat.web.web_routes_stand import StandRoutes

_log = logging.getLogger(__name__)

# Сколько текста исключения показываем клиенту. Подробности — только в логе
# сервера: внешние тексты ошибок любят пересказывать пути, SQL и токены.
_MAX_CLIENT_ERROR = 200

_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _one_line(value) -> str:
    """Значение для заголовка: без переводов строк и управляющих символов.

    Перенос строки в заголовке — это инъекция нового заголовка (или всего
    тела ответа) в канал HTTP, поэтому режем безусловно, а не экранируем.
    """
    return _CTRL.sub("", str(value if value is not None else ""))


def _client_error_text(message) -> str:
    """Одна строка текста ошибки для клиента, обрезанная по длине."""
    s = _one_line(message).strip()
    if len(s) > _MAX_CLIENT_ERROR:
        s = s[:_MAX_CLIENT_ERROR] + "…"
    return s or "Неизвестная ошибка."


class Handler(GetRoutes, PostRoutes, DataRoutes, CsvRoutes, ProbeRoutes,
              ExportRoutes, MailRoutes, LabRoutes, CrmRoutes, StandRoutes,
              BaseHTTPRequestHandler):
    server_version = "RedCatStudio"

    def log_message(self, fmt, *args):
        pass

    # Сетевые ошибки, которые значат «клиент ушёл раньше, чем мы ответили».
    # Не считаем их проблемой — просто молча выходим.
    _NET_ERRORS = (
        BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
        ConnectionError, OSError,
    )

    def _send(self, payload, status=200, content_type="application/json",
              headers=None):
        try:
            if isinstance(payload, bytes):
                body = payload
            elif content_type.startswith("application/json"):
                body = json.dumps(_json_safe(payload), ensure_ascii=False,
                                  default=str).encode("utf-8")
            else:
                body = str(payload).encode("utf-8")
        except Exception:
            return
        try:
            self.send_response(status)
            self.send_header("Content-Type", _one_line(content_type))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (headers or {}).items():
                # Переносы строк в имени или значении заголовка — это
                # второй (чужой) заголовок в ответе. Вырезаем их безусловно.
                k = _one_line(key)
                if not k:
                    continue
                self.send_header(k, _one_line(value))
            self.end_headers()
            self.wfile.write(body)
        except self._NET_ERRORS:
            # Клиент отключился — не наша проблема
            pass

    def _error(self, message, status=400):
        try:
            self._send({"error": _client_error_text(message)}, status)
        except Exception:
            pass

    def _fail(self, exc, status=500):
        """500 для клиента — одна короткая строка, трейсбек — в лог сервера."""
        _log.exception("ошибка обработки запроса: %s", exc)
        return self._error(f"{type(exc).__name__}: {exc}", status)

    def handle_one_request(self):
        """Перехватываем сетевые обрывы на уровне сокета, чтобы
        socketserver не печатал traceback в консоль."""
        try:
            super().handle_one_request()
        except self._NET_ERRORS:
            self.close_connection = True

    def handle(self):
        try:
            super().handle()
        except self._NET_ERRORS:
            pass

    def _body(self):
        """Читает JSON-тело POST. Возвращает dict или None — если запрос
        уже отклонён (тогда вызывающий обязан НЕ продолжать, иначе в одно
        соединение уйдёт второй ответ)."""
        raw_length = self.headers.get("Content-Length") or 0
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            self._error("Некорректный Content-Length.", 400)
            return None
        if length < 0:
            self._error("Отрицательный Content-Length.", 400)
            return None
        if length > MAX_BODY_BYTES:
            self._error(
                f"Слишком большой запрос: {length} байт. "
                f"Лимит {MAX_BODY_BYTES // (1024 * 1024)} МБ.", 413)
            return None
        if not length:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Раньше сюда возвращался {} — и маршрут падал позже на KeyError,
            # отдавая клиенту 500 с трейсбеком вместо внятной ошибки.
            self._error("Некорректный JSON в теле запроса.", 400)
            return None
        except ValueError as e:
            self._error(f"Некорректный JSON в теле запроса: {e}", 400)
            return None
        if not isinstance(data, dict):
            self._error("Тело запроса — JSON-объект {...}, а не список "
                        "или строка.", 400)
            return None
        return data

    # ---------- защита локального сервера ----------
    def _guard(self, is_post: bool) -> bool:
        """Host + Origin + Content-Type. Возвращает False, если запрос отклонён."""
        allowed = getattr(self.server, "allowed_hosts", None)
        if allowed:
            host = (self.headers.get("Host") or "").lower()
            if host not in allowed:
                self._error("Недопустимый Host.", 403)
                return False
            origin = (self.headers.get("Origin") or "").lower()
            if origin and origin not in {f"http://{h}" for h in allowed}:
                self._error("Недопустимый Origin.", 403)
                return False
        if is_post:
            ctype = (self.headers.get("Content-Type") or "")
            ctype = ctype.split(";")[0].strip().lower()
            if ctype != "application/json":
                self._error("Ожидается Content-Type: application/json.", 415)
                return False
        return True

    # ---------- GET ----------


    def _api_stream_status_safe(self, p):
        """Безопасный вариант: любые исключения возвращаются как JSON.
        Причина — какие-то словари не хэшируются, ловим и отдаём текст.
        Трейсбек — только в лог сервера, клиенту остаётся одна строка."""
        try:
            from redcat.web.web_stream import stats as _st_bus
            try:
                bus = _st_bus()
            except Exception as e:  # noqa: BLE001
                _log.exception("stream stats (bus)")
                bus = {"error": _client_error_text(f"{type(e).__name__}: {e}")}
            try:
                from redcat.web.web_stream_mail import get_stats as _st_w
                workers = _st_w()
            except Exception as e:  # noqa: BLE001
                _log.exception("stream stats (workers)")
                workers = {"error": _client_error_text(f"{type(e).__name__}: {e}")}
            return self._send({"bus": bus, "workers": workers})
        except Exception as e:  # noqa: BLE001
            _log.exception("stream status упал")
            return self._send({"error": _client_error_text(
                f"{type(e).__name__}: {e}")}, 500)

    def handle_error(self, request, client_address):
        """Не печатать traceback при обрыве соединения."""
        import sys as _sys
        exc = _sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError,
                            ConnectionAbortedError, ConnectionError)):
            return
        super().handle_error(request, client_address)

    def do_GET(self):
        if not self._guard(False):
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        params = urllib.parse.parse_qs(parsed.query)
        try:
            if path.startswith("/api/"):
                return self._api_get(path[5:], params)
            return self._static(path)
        except dataops.DataError as e:
            return self._error(e)
        except self._NET_ERRORS:
            self.close_connection = True
        except Exception as e:  # noqa: BLE001
            return self._fail(e, 500)

    def _static(self, path):
        # Путь из браузера всегда закодирован: «mail x.html» приходит как
        # «mail%20x.html». Без unquote такие файлы отдавали 404, хотя лежали
        # в static/. Раскодировку делаем ровно один раз и только для path
        # (query разбирается отдельно в do_GET): двойная вернула бы «%252e»
        # обратно в «..» и сыграла бы роль обходного пути.
        decoded = urllib.parse.unquote(path)
        if "\x00" in decoded:
            # NUL в имени — это не файл, а ValueError из resolve() на Windows
            return self._send("404", 404, "text/plain; charset=utf-8")
        if decoded in ("/", "/index.html"):
            decoded = "/index.html"
        target = (WEB_DIR / decoded.lstrip("/")).resolve()
        # guard остаётся прежним: resolve() + relative_to. После unquote
        # «%2e%2e» становится «..», и выход за пределы каталога по-прежнему
        # ловится здесь же.
        try:
            target.relative_to(WEB_DIR.resolve())
        except ValueError:
            return self._send("404", 404, "text/plain; charset=utf-8")
        if not target.is_file():
            return self._send("404", 404, "text/plain; charset=utf-8")
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        self._send(target.read_bytes(), 200, ctype)

    # ---------- POST (LOCAL-ONLY: пишет только на ваш диск) ----------
    def do_POST(self):
        if not self._guard(True):
            return
        parsed = urllib.parse.urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            return self._error("Только /api/*", 404)
        route = parsed.path[5:]
        body = self._body()
        if body is None:
            return  # ответ уже отправлен (_body вернул None)
        try:
            return self._api_post(route, body)
        except dataops.DataError as e:
            return self._error(e)
        except self._NET_ERRORS:
            self.close_connection = True
        except Exception as e:  # noqa: BLE001
            return self._fail(e, 500)




    # ──────────────────────────────────────────────────────────────
    #  SSE-стриминг (patch_streaming.py)
    # ──────────────────────────────────────────────────────────────
    def _one(self, p, key, default=None):
        """Достаёт первое значение из parse_qs-словаря.
        Используется в _api_stream и других вспомогательных методах."""
        v = p.get(key) if isinstance(p, dict) else None
        if isinstance(v, list):
            return v[0] if v else default
        return v if v is not None else default

    def _api_stream(self, p: dict):
        """Server-Sent Events. Держит соединение открытым и пишет
        события из общей шины."""
        import queue as _q
        import time as _t
        import json as _json
        from redcat.web.web_stream import BUS

        # Последний ID — если клиент переподключился
        last_id_raw = self.headers.get("Last-Event-ID") or self._one(p, "last_id") or "0"
        try:
            last_id = int(last_id_raw)
        except (TypeError, ValueError):
            last_id = 0

        sub = BUS.subscribe()
        try:
            # Заголовки SSE
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            def _write(text: str):
                try:
                    self.wfile.write(text.encode("utf-8"))
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    raise

            # Приветствие
            _write(": redcat-stream\n\n")

            # Досылаем пропущенные
            for ev in BUS.since(last_id):
                payload = _json.dumps({
                    "type": ev["type"], "ts": ev["ts"], "data": ev["data"],
                }, ensure_ascii=False)
                _write(f"id: {ev['id']}\nevent: {ev['type']}\ndata: {payload}\n\n")

            # Основной цикл
            last_keepalive = _t.time()
            while True:
                try:
                    ev = sub.q.get(timeout=20)
                except _q.Empty:
                    # keep-alive раз в 20 сек
                    try:
                        _write(": ping\n\n")
                    except Exception:
                        break
                    continue
                if ev is None:
                    break
                payload = _json.dumps({
                    "type": ev["type"], "ts": ev["ts"], "data": ev["data"],
                }, ensure_ascii=False)
                try:
                    _write(f"id: {ev['id']}\nevent: {ev['type']}\n"
                           f"data: {payload}\n\n")
                except Exception:
                    break
        finally:
            BUS.unsubscribe(sub)
        return None

