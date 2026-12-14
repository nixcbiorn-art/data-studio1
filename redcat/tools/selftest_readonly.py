"""
Проверка: приложение физически не может записать что-либо в API
===============================================================
Запустите:  python -m redcat.tools.selftest_readonly

Скрипт пытается отправить PUT / POST / PATCH / DELETE в сторонний адрес
всеми способами, которыми это вообще делается в проекте, и показывает,
что каждый из них блокируется до открытия сетевого соединения.

Интернет для проверки не нужен: запрос не доходит до сети — он падает
раньше. Если бы блокировка не работала, вы бы увидели сетевую ошибку
(таймаут, DNS), а не «ЗАБЛОКИРОВАНО».
"""

from __future__ import annotations

import sys

# Если вывод перенаправлен в файл (а не в реальную консоль), Python берёт
# кодировку локали ОС (на русской Windows — обычно cp1251), которая не
# умеет печатать эмодзи и часть символов из сообщений ниже — это роняло
# скрипт с UnicodeEncodeError вместо нормальной проверки.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except Exception:
            pass

from redcat.core import api_guard

TARGET = "https://api.redcat.ai/api/v1/estate/regulations/1"

api_guard.install()


def _try(label, fn):
    try:
        fn()
    except api_guard.WriteRequestBlocked:
        print(f"  ✅ {label:<34} ЗАБЛОКИРОВАНО")
        return True
    except Exception as e:  # noqa: BLE001 — любой другой исход = защита не сработала
        print(f"  ❌ {label:<34} НЕ заблокировано: {type(e).__name__}: {e}")
        return False
    print(f"  ❌ {label:<34} НЕ заблокировано: запрос ушёл в сеть!")
    return False


def _scan_raw_network_calls():
    """Находит обращения к сырым сетевым модулям вне requests/aiohttp.

    Guard стоит на трёх слоях: requests, aiohttp и http.client — а через
    http.client идут и urllib.request, и urllib3. То есть эти вызовы тоже
    блокируются. Скан нужен, чтобы видеть САМИ места: штатно их ровно одно
    (уведомления почты в Telegram, доверенный хост), и появление второго —
    сигнал посмотреть, что там за адрес.
    """
    import re as _re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent.parent
    pat = _re.compile(
        r"urllib\.request\.(urlopen|Request|install_opener)"
        r"|\bhttp\.client\b|from http import client")
    hits = []
    skip = ("tests/", "scripts/", "redcat/core/api_guard.py")
    for f in sorted(root.rglob("*.py")):
        rel = f.relative_to(root).as_posix()
        if any(rel.startswith(s) for s in skip) or f.name == "selftest_readonly.py":
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if pat.search(line):
                hits.append((rel, i))
    return hits


def main() -> int:
    print("🔒 ПРОВЕРКА РЕЖИМА «ТОЛЬКО ЧТЕНИЕ»")
    print("=" * 56)
    print(api_guard.status_text())
    print(f"\nЦель проверки: {TARGET}\n")

    ok = True

    try:
        import requests
    except ImportError:
        print("  ⚠️ requests не установлен — пропуск блока requests")
    else:
        session = requests.Session()
        print("Через requests.Session:")
        for method in ("PUT", "POST", "PATCH", "DELETE"):
            ok &= _try(f"session.request({method})",
                       lambda m=method: session.request(m, TARGET, json={"x": 1}))
        print("\nЧерез функции-обёртки requests:")
        for name in ("put", "post", "patch", "delete"):
            ok &= _try(f"requests.{name}()",
                       lambda n=name: getattr(requests, n)(TARGET, json={"x": 1}))

        # Обходной путь «через транспорт»: prepare_request + Session.send,
        # минуя Session.request. Раньше именно так guard можно было обойти.
        print("\nОбход через Session.send (prepare_request):")
        for method in ("PUT", "POST", "PATCH", "DELETE"):
            ok &= _try(
                f"session.send({method})",
                lambda m=method: session.send(
                    requests.Request(m, TARGET, json={"x": 1}).prepare()))

    try:
        import asyncio

        import aiohttp
    except ImportError:
        print("\n  ⚠️ aiohttp не установлен — пропуск блока aiohttp")
    else:
        print("\nЧерез aiohttp (асинхронный сбор):")

        async def call(method):
            async with aiohttp.ClientSession() as s:
                await s.request(method, TARGET, json={"x": 1})

        for method in ("PUT", "POST", "PATCH", "DELETE"):
            ok &= _try(f"aiohttp {method}",
                       lambda m=method: asyncio.run(call(m)))

    # Нижний штатный слой: http.client и urllib.request. Через них идут
    # «сырые» вызовы проекта (уведомления почты) и urllib3, поэтому блокировка
    # должна держаться и здесь — иначе инвариант обходится без requests.
    import http.client
    import urllib.request
    from urllib.parse import urlsplit

    _t = urlsplit(TARGET)
    print("\nЧерез http.client (нижний слой, обходит requests):")
    for method in ("PUT", "POST", "PATCH", "DELETE"):
        ok &= _try(
            f"http.client {method}",
            lambda m=method: http.client.HTTPSConnection(
                _t.hostname, _t.port or 443, timeout=5).request(m, _t.path, body=b"x"))
    print("\nЧерез urllib.request.urlopen (так почта шлёт в Telegram):")
    ok &= _try(
        "urllib POST (недоверенный хост)",
        lambda: urllib.request.urlopen(
            urllib.request.Request(TARGET, data=b"x", method="POST"), timeout=5))

    print("\nКонтрольная проверка — GET разрешён:")
    allowed = api_guard.check_method("GET", TARGET) == "GET"
    print(f"  {'✅' if allowed else '❌'} GET проходит проверку метода "
          f"(сам запрос здесь не отправляется)")
    ok &= allowed

    # Доверенные хосты: POST разрешён (Telegram Bot API), но и только —
    # PUT/PATCH/DELETE блокируются даже им.
    tg = "https://api.telegram.org/bot123456:TEST/sendMessage"
    print("\nДоверенный хост (Telegram Bot API):")
    try:
        post_ok = api_guard.check_method("POST", tg) == "POST"
    except api_guard.WriteRequestBlocked:
        post_ok = False
    print(f"  {'✅' if post_ok else '❌'} POST проходит (так работает бот)")
    ok &= post_ok
    try:
        api_guard.check_method("PUT", tg)
        put_blocked = False
    except api_guard.WriteRequestBlocked:
        put_blocked = True
    print(f"  {'✅' if put_blocked else '❌'} PUT заблокирован даже для "
          f"доверенного хоста")
    ok &= put_blocked

    # Исключение для входа в CRM: POST про ONLY на точный объявленный адрес,
    # и ничего больше. Проверяем грани: соседний путь того же хоста и PUT на
    # сам адрес входа обязаны оставаться заблокированными.
    crm_login = "https://crm.redcat.ai/v1/auth/password"
    api_guard.allow_login_endpoint(crm_login)
    print("\nВход в CRM (разрешён ровно один адрес):")
    try:
        login_ok = api_guard.check_method("POST", crm_login) == "POST"
    except api_guard.WriteRequestBlocked:
        login_ok = False
    print(f"  {'✅' if login_ok else '❌'} POST на {crm_login} проходит "
          f"(без него нельзя получить токен)")
    ok &= login_ok

    for label, method, url in (
        ("POST на /api/tasks того же хоста", "POST", "https://crm.redcat.ai/api/tasks"),
        ("POST на /v1/auth/password/extra", "POST", "https://crm.redcat.ai/v1/auth/password/extra"),
        ("PUT на сам адрес входа", "PUT", crm_login),
        ("POST на другой хост с тем же путём", "POST", "https://evil.example.com/v1/auth/password"),
    ):
        try:
            api_guard.check_method(method, url)
            blocked = False
        except api_guard.WriteRequestBlocked:
            blocked = True
        print(f"  {'✅' if blocked else '❌'} {label} заблокирован")
        ok &= blocked

    # Честная граница: guard насаждается только в requests/aiohttp.
    # Проверяем, что «сырые» пути в штатном коде проекта не встречаются —
    # иначе инвариант «только чтение» держится не механически, а по совести.
    print("\nСырые сетевые вызовы в коде проекта (все они под guard'ом):")
    raw_paths = _scan_raw_network_calls()
    if raw_paths:
        print("  ℹ️  места, где urllib/http.client используются напрямую:")
        for f, lineno in raw_paths:
            print(f"      {f}:{lineno}")
        print("      (штатно это уведомление почты в Telegram; доверенному")
        print("       хосту POST разрешён и здесь, появление ДРУГОГО адреса —")
        print("       повод разбираться, но не дыра: запрос блокируется слоем")
        print("       http.client до открытия сокета)")
    else:
        print("  ✅ urllib/http.client напрямую не вызываются нигде")

    print("\n" + "=" * 56)
    if ok:
        print(f"✅ ВСЁ В ПОРЯДКЕ. Заблокировано попыток записи: "
              f"{api_guard.blocked_count()}.")
        print("   Приложение умеет только читать данные из API.")
        return 0
    print("❌ ЗАЩИТА НЕ СРАБОТАЛА — не используйте сборщик, пока это не починено.")
    return 1


if __name__ == "__main__":
    from redcat.core import safe_stdout
    safe_stdout.enable()
    sys.exit(main())
