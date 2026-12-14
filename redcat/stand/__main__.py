"""Точка входа стенда: `python -m redcat.stand`.

Флаги намеренно те же по духу, что у сборщика: порт можно задать, а можно
разрешить взять свободный; браузер по умолчанию открывается сам, а для
проверок и автотестов есть `--no-browser`.
"""
from __future__ import annotations

import argparse
import sys

from redcat.stand import stand_server


def _force_utf8_streams() -> None:
    """Консоль может быть в cp866/cp1251 — тогда баннер с эмодзи роняет запуск.

    Это не косметика: `print("🧪 …")` в serve() при кодировке вывода cp1251
    даёт UnicodeEncodeError, и стенд не поднимается вообще (проверено на
    запуске из .bat без кодовой страницы UTF-8). `selftest_readonly` делает
    то же самое; здесь — на входе в стенд, чтобы помогли оба пути запуска:
    и `content_stand.bat`, и просто `python -m redcat.stand`.
    """
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
            except Exception:                                       # noqa: BLE001
                pass


def main(argv=None) -> int:
    _force_utf8_streams()
    ap = argparse.ArgumentParser(
        description="RedCat — локальный стенд контент-менеджера")
    ap.add_argument("--port", type=int, default=8899,
                    help="слушать этот порт (по умолчанию 8899; если занят — берём свободный)")
    ap.add_argument("--no-browser", action="store_true",
                    help="не открывать браузер — для проверки из консоли")
    args = ap.parse_args(argv)
    return stand_server.serve(port=args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    sys.exit(main())
