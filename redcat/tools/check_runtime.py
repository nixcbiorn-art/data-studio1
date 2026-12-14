#!/usr/bin/env python3
"""check_runtime.py — диагностика окружения.

Вывод этого инструмента копируют и приносят «разбираться» (в чат, в тикет,
скриншотом), поэтому он не печатает значения секретов — только факт, что
параметр задан, и его длину. Раньше сюда шло начало значения (`v[:4] + "..."`),
и по строке вывода наружу уезжали куски `REDCAT_TOKEN`, IMAP- и SMTP-паролей.
"""
from redcat.core import paths
import importlib.util
import sys
HERE = paths.ROOT

# Имя параметра считается секретным по подстроке в названии (регистр не важен).
_SECRET_HINTS = ("token", "password", "passwd", "pass", "secret", "apikey",
                 "api_key", "credential", "key", "auth", "session")


def is_secret_name(name: str) -> bool:
    n = (name or "").lower()
    return any(h in n for h in _SECRET_HINTS)


def render_line(key: str, value: str) -> str:
    """Строка отчёта по одному параметру .env: секрет показан как факт наличия."""
    v = (value or "").strip()
    key = (key or "").strip()
    mark = "OK" if v else "!!"
    if not v:
        return f"  {mark} {key} = (пусто) — параметр не задан"
    if is_secret_name(key):
        return f"  {mark} {key} = задан, {len(v)} симв. (значение скрыто)"
    return f"  {mark} {key} = {v}"


def env_report(text: str) -> list:
    """Строки отчёта по содержимому .env: комментарии и пустые строки пропущены."""
    out = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out.append(render_line(k, v.strip().strip('"').strip("'")))
    return out


def check_modules(names=("requests", "aiohttp", "pandas", "dotenv",
                         "playwright")) -> list:
    return [f"  {'OK' if importlib.util.find_spec(n) else 'XX'} {n}"
            for n in names]


def main(argv=None) -> int:
    from redcat.core import safe_stdout
    safe_stdout.enable()
    scripts = ("redcat/collection/redcat_scraper.py", "redcat/web/webapp.py",
               "redcat/bot/tg_bot.py", "studio.py")
    print("=" * 70)
    print("  ДИАГНОСТИКА ОКРУЖЕНИЯ")
    print("=" * 70)
    print(f"\n▸ PYTHON: {sys.executable}")
    print(f"  version: {sys.version.split()[0]}  platform: {sys.platform}")
    print(f"\n▸ ПАПКА: {HERE}")
    for f in scripts:
        print(f"  {'OK' if (HERE / f).exists() else 'XX'} {f}")
    print("\n▸ МОДУЛИ:")
    for line in check_modules():
        print(line)
    env = HERE / ".env"
    print("\n▸ .env:")
    if not env.exists():
        print(f"  XX нет: {env}")
    else:
        for line in env_report(env.read_text(encoding="utf-8",
                                             errors="replace")):
            print(line)
    print("\n" + "=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
