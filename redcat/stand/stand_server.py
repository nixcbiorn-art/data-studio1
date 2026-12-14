"""stand_server — HTTP-слой стенда: `/api/*` и одна страница.

Локальность как условие, а не как договорённость
------------------------------------------------
Сервер слушает только `127.0.0.1`, то есть из сети к нему не постучаться.
POST здесь — это «браузер → этот же процесс → локальная база», ровно как в
студии; наружу стенд не ходит вообще и api_guard ему не нужен (ни одного
сетевого клиента в модулях нет).

Что важно в маршрутах
---------------------
Имена таблиц и колонок в SQL не вставляются из запроса как есть: сначала
проверка по схеме (`stand_data.check_table`, `columns`), затем экранирование.
Значения фильтров уходят только параметрами. Так «свой SQL» из адресной
строки не собирается.
"""
from __future__ import annotations

import json
import logging
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from redcat.core import paths
# `stand_catalog`/`stand_import`/`stand_overlay` сами по себе здесь больше не
# вызываются — маршруты уехали в `stand_api`. Имена оставлены: это публичная
# поверхность модуля, на неё ссылаются скрипты и тесты.
from redcat.stand import stand_api, stand_catalog, stand_data, stand_import, stand_overlay  # noqa: F401

# Папки, где лежат файлы страницы. Первая — историческая (стенд со своим
# экраном), вторая — статика студии: с тех пор как стенд стал ещё и экраном
# продукта, файл один, и оба сервера отдают его, а не копию.
STATIC_DIR = paths.STAND_DIR
STATIC_DIRS = (paths.STAND_DIR, paths.WEB_DIR)
MAX_BODY = 64 * 1024 * 1024          # файл импорта может быть большим
VERSION = stand_api.VERSION


def find_free_port(preferred: int = 8899) -> int:
    """Предпочтительный порт или свободный рядом: второй запуск не должен
    падать из-за того, что первый ещё работает."""
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Handler(BaseHTTPRequestHandler):
    server_version = f"RedCatStand/{VERSION}"

    # ── мелочь транспорта ──────────────────────────────────────
    def log_message(self, fmt, *args):      # в консоль — только полезное
        logging.debug("stand http: " + fmt, *args)

    def _json(self, payload, code: int = 200):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _csv(self, filename: str, text: str):
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition",
                         f'attachment; filename="{filename}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _fail(self, code: int, message: str):
        self._json({"error": message}, code)

    def _query(self) -> dict:
        parsed = urllib.parse.urlparse(self.path)
        out: dict = {}
        for key, values in urllib.parse.parse_qs(parsed.query).items():
            out[key] = values[-1]
        return out, parsed.path

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > MAX_BODY:
            raise ValueError(f"слишком большой файл: {length} байт")
        raw = self.rfile.read(length)
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "json" not in ctype:
            raise ValueError("стенд принимает JSON")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("ожидается объект JSON")
        return data

    # ── GET ───────────────────────────────────────────────────
    def do_GET(self):
        try:
            query, path = self._query()
            if path.startswith("/api/"):
                return self._get_api(path, query)
            return self._static(path)
        except (stand_data.UnknownTable, ValueError, FileNotFoundError) as e:
            return self._fail(400, str(e))
        except Exception as e:                              # noqa: BLE001
            logging.exception("stand: GET %s", self.path)
            return self._fail(500, f"{type(e).__name__}: {e}")

    def _get_api(self, path: str, q: dict):
        return self._render(stand_api.get(self._alias(path), q))

    # ── POST ───────────────────────────────────────────────────
    def do_POST(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            body = self._body()
            if parsed.path.startswith("/api/"):
                return self._post_api(parsed.path, body)
            return self._fail(404, f"нет такого адреса: {parsed.path}")
        except (stand_data.UnknownTable, ValueError, FileNotFoundError) as e:
            return self._fail(400, str(e))
        except Exception as e:                              # noqa: BLE001
            logging.exception("stand: POST %s", self.path)
            return self._fail(500, f"{type(e).__name__}: {e}")

    def _post_api(self, path: str, body: dict):
        return self._render(stand_api.post(self._alias(path), body))

    @staticmethod
    def _alias(path: str) -> str:
        """`/api/stand/catalog` → `/api/catalog`.

        Нужно для одной-единственной комбинации: страница лежит в статике
        студии, поэтому отдельный сервер тоже отдаёт её по адресу `/stand.html`
        (fallback). А страница, открытая под этим именем, считает себя экраном
        продукта и зовёт `/api/stand/…`. Пусть оба префикса значат одно — иначе
        сохранённая ссылка на 8899/stand.html молча сыпала бы 404 на каждом
        запросе, хотя `content_stand.bat` открывает её как `/`.
        """
        if path.startswith("/api/stand/"):
            return "/api/" + path[len("/api/stand/"):]
        return path

    def _render(self, r: "stand_api.Response"):
        """Ответ из stand_api → то же, что отдавал этот сервер раньше.

        Ошибки уже превращены в код внутри `stand_api` (400/404/500), так что
        здесь остаётся только разложить их по транспортным методам.
        """
        if r.kind == "csv":
            return self._csv(r.filename, r.payload)
        if r.kind == "error":
            return self._fail(r.code, str(r.payload))
        return self._json(r.payload, r.code)

    # ── статика ────────────────────────────────────────────────
    def _static(self, path: str):
        name = "stand.html" if path in ("/", "", "/index.html") else path.lstrip("/")
        if not name.endswith((".html", ".css", ".js")):
            return self._fail(400, "непонятный файл")
        # Файл один, а папки две: своя статика раньше, статика студии позже —
        # так стенд, ставший экраном продукта, не имеет copies самой страницы.
        for folder in self._static_folders():
            try:
                file_path = (folder / name).resolve()
                file_path.relative_to(folder.resolve())      # без ../ в пути
            except (ValueError, OSError):
                return self._fail(400, "нельзя подняться над папкой статики")
            if file_path.is_file():
                break
        else:
            return self._fail(404, f"нет файла {name}")
        kind = {".html": "text/html", ".css": "text/css",
                ".js": "application/javascript"}[file_path.suffix]
        body = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @staticmethod
    def _static_folders():
        """Папки статики по порядку: своя, потом студийная.

        `STATIC_DIR` читается в момент вызова, а не на импорте: тесты подменяют
        его временной папкой, и подмена должна сработать как раньше.
        """
        dirs = [STATIC_DIR]
        dirs += [d for d in STATIC_DIRS if d != STATIC_DIR]
        return [d for d in dirs if d and d.is_dir()]


# ──────────────────────────────────────────────────────────────
#  ПСЕВДОНИМЫ: ТЕ ЖЕ ИМЕНА ФУНКЦИЙ, ЧТО БЫЛИ ДО ВЫНОСА В stand_api
# ──────────────────────────────────────────────────────────────
# Вся логика ответов переехала в `stand_api` — иначе второй сервер (студия)
# неминуемо начал бы считать «нет цен» и налагать слои правок по-своему.
# Здесь остаются только псевдонимы: старые вызовы `stand_server._rows(...)`
# продолжают работать и ведут ровно в ту же функцию.
_filters = stand_api.query_filters
_as_filters = stand_api.as_filters
_as_ids = stand_api.as_ids
_rows = stand_api.rows
_record = stand_api.record
_edit_cell = stand_api.edit_cell
_import_file = stand_api.import_file


def _selection_args(body: dict) -> dict:
    """Аргументы выборки из тела POST: выделение, поиск, сортировка.

    Пока не востребован ни одним маршрутом, но оставлена как часть контракта:
    массовая правка по выделению собирается именно из этих четырёх полей.
    """
    return {"ids": body.get("ids"), "q": body.get("q") or None,
            "filters": _as_filters(body.get("filters")),
            "sort": body.get("sort"), "order": body.get("order")}


# ──────────────────────────────────────────────────────────────
#  ЗАПУСК
# ──────────────────────────────────────────────────────────────
def make_server(port: int = 8899) -> ThreadingHTTPServer:
    class _Server(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    return _Server(("127.0.0.1", port), Handler)


def serve(port: int = 8899, open_browser: bool = True) -> int:
    """Поднимает стенд и не отпускает поток, пока сервер жив."""
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    chosen = port or find_free_port()
    server = make_server(chosen)
    url = f"http://127.0.0.1:{chosen}/"
    print(f"🧪 Стенд контент-менеджера: {url}")
    print(f"   данные (только чтение): "
          f"{', '.join(str(p) for p, _ in stand_data.DATABASES.values())}")
    print(f"   правки и импорт: {paths.STAND_DB}")
    print("   Ctrl+C — остановить.")
    if open_browser:
        threading.Timer(0.7, _open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n⏹️ Останавливаю стенд.")
    finally:
        server.shutdown()
        server.server_close()
    return 0


def _open(url: str):
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:                                        # noqa: BLE001
        pass
