"""
crm_login — проверка входа в CRM и разбор формы её ответов
==========================================================
Две задачи, обе без записи в API:

1. Убедиться, что логин и пароль из `.env` работают, токен получен и понятен
   сборщику. Наружу печатается только замаскированный вид токена.

        python -m redcat.tools.crm_login
        python -m redcat.tools.crm_login --force    # забыть кэш и зайти заново
        python -m redcat.tools.crm_login --clear    # удалить кэш токена

2. `--probe` — посмотреть, ЧТО именно отдают CRM-эндпоинты: структуру ответа,
   имена полей, тип пагинации. Это нужно, чтобы не угадывать `data_path` и
   параметры страниц в JSON-описаниях источников: CRM отвечает не в той форме,
   что портал недвижимости. Запросы строго GET, вывод — структура, а не данные.

        python -m redcat.tools.crm_login --probe
        python -m redcat.tools.crm_login --probe --only housing_complexes tasks
        python -m redcat.tools.crm_login --url /api/tasks?scope=mine&page=1
"""
from __future__ import annotations

import argparse
import json
import sys

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except Exception:  # noqa: BLE001
            pass

from redcat.collection import crm_auth  # noqa: E402

# Что пробуем по умолчанию. Пути взяты из живого трафика CRM-интерфейса:
# это те же ручки, которые дёргает сайт при открытии «Каталога» и «Задач».
PROBES = [
    ("pulse", "/api/pulse", "сводка счётчиков и сессии"),
    ("housing_complexes", "/api/housing-complexes?page=1", "каталог ЖК"),
    ("suppliers", "/api/suppliers?page=1", "поставщики"),
    ("tasks", "/api/tasks?scope=mine&status=open&page=1", "задачи в работе"),
    ("tasks_counters", "/api/tasks/counters", "счётчики задач (SLA)"),
    ("parsing_requests", "/api/parsing/requests?view=board&scope=all", "лента парсинга"),
    ("regions", "/api/regions", "справочник регионов"),
    ("filters_complexes", "/api/filters/complexes", "_facets_ каталога"),
    ("dictionaries_task_type", "/api/dictionaries/task.type", "словарь типов задач"),
]


# ──────────────────────────────────────────────────────────────
#  ПЕЧАТЬ СТРУКТУРЫ (без выгрузки самих данных)
# ──────────────────────────────────────────────────────────────
def _scalar(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "число"
    s = crm_auth.redact_text(str(v))
    return f"строка(«{s[:26]}»)" if s else "строка(пусто)"


def shape(value, depth=0, max_depth=3):
    """Краткое описание JSON-ответа: кто где лежит и сколько элементов."""
    pad = "  " * depth
    if isinstance(value, dict):
        if depth >= max_depth:
            return f"{{…{len(value)} ключей}}"
        lines = []
        for k, v in list(value.items())[:24]:
            if isinstance(v, (dict, list)):
                lines.append(f"{pad}  {k}: {shape(v, depth + 1, max_depth)}")
            else:
                lines.append(f"{pad}  {k}: {_scalar(v)}")
        if len(value) > 24:
            lines.append(f"{pad}  …ещё {len(value) - 24} ключ(ей)")
        inner = "\n".join(lines)
        return f"\n{inner}" if inner else " {}"
    if isinstance(value, list):
        head = f"список[{len(value)}]"
        if not value:
            return head + " — пусто"
        return f"{head} из первого элемента: {shape(value[0], depth + 1, max_depth)}"
    return _scalar(value)


def _pagination_hints(data):
    """Чем этот API нумерует страницы — по наличию meta/links/total."""
    hints = []
    if isinstance(data, dict):
        for k, v in data.items():
            lk = str(k).lower()
            if isinstance(v, dict):
                inner = {str(x).lower() for x in v}
                if {"total", "page", "pages", "size", "per_page"} & inner:
                    hints.append(f"пагинация в `{k}`: {sorted(inner)}")
                else:
                    hints.extend(_pagination_hints(v))
            elif lk in ("total", "count", "page", "pages", "per_page", "page_size"):
                hints.append(f"поле `{k}` = {v}")
            elif lk == "links" and isinstance(v, dict):
                hints.append(f"ссылки страниц в `links`: {sorted(str(x) for x in v)}")
    return list(dict.fromkeys(hints))[:6]


def probe(paths=None, only=None) -> int:
    try:
        sess = crm_auth.session()
    except crm_auth.CrmAuthError as e:
        print(f"❌ Вход не удался: {e}")
        return 1
    st = crm_auth.status()
    print(f"🔑 Вход выполнен: {st['fullName']} · тенант {st['tenantId']} · "
          f"токен {st['token']} · до {st['expiresAt']}\n")

    targets = [(k, u, d) for (k, u, d) in PROBES if not only or k in only]
    if paths:
        targets = [("(вручную)", p, "") for p in paths]
    if not targets:
        # Опечатка в --only раньше молча превращалась в «ничего не делаем»:
        # ровно тот же вывод, что у пустого списка ручек.
        print("❌ Ни одна ручка не выбрана. Доступные ключи --only: "
              + ", ".join(k for (k, _u, _d) in PROBES))
        return 1

    rc = 0
    for key, url, note in targets:
        full = crm_auth.absolute_url(url)
        print("─" * 62)
        print(f"📡 GET {url}")
        if note:
            print(f"   {note}")
        try:
            data = crm_auth.get_json(url, sess=sess)
        except crm_auth.CrmAuthError as e:
            print(f"   ❌ {e}")
            rc = rc or 2
            continue
        body = json.dumps(data, ensure_ascii=False) if not isinstance(data, str) else data
        print(f"   размер ответа: {len(body)} символов")
        print(f"   структура:{shape(data)}")
        hints = _pagination_hints(data)
        if hints:
            print("   подсказки пагинации:")
            for h in hints:
                print(f"     • {h}")
    print("─" * 62)
    print("\nℹ️  Структура нужна, чтобы описать источники в config/sources/ — "
          "сами строки данных тут не выводятся.")
    return rc


# ──────────────────────────────────────────────────────────────
#  ОСНОВНОЙ ХОД
# ──────────────────────────────────────────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Вход в RedCat CRM и разбор ответов")
    ap.add_argument("--force", action="store_true", help="не брать токен из кэша")
    ap.add_argument("--clear", action="store_true", help="удалить кэш токена и выйти")
    ap.add_argument("--probe", action="store_true",
                    help="показать структуру ответов CRM-эндпоинтов (только GET)")
    ap.add_argument("--only", nargs="+", metavar="KEY",
                    help="из какого набора ручек пробовать (см. список ниже)")
    ap.add_argument("--url", nargs="+", metavar="PATH",
                    help="пробовать конкретный путь, напр. /api/tasks?page=1")
    ap.add_argument("--list", action="store_true", help="показать список ручек и выйти")
    args = ap.parse_args(argv)

    if args.list:
        print("Ручки для --probe:")
        for k, u, d in PROBES:
            print(f"  {k:24} {u:52} {d}")
        return 0

    if args.clear:
        removed = crm_auth.clear_cache()
        print("🧹 Кэш токена удалён." if removed else "Кэша токена и нет.")
        return 0

    if args.url or args.probe:
        return probe(paths=args.url, only=args.only)

    try:
        payload = crm_auth.login(force=args.force)
    except crm_auth.CrmAuthError as e:
        print(f"❌ {e}")
        return 1

    st = crm_auth.status(payload)
    left = st["secondsLeft"]
    # None означает «дата истечения не прочиталась», а не «токен истёк в 1970».
    left_text = f"осталось {left // 60} мин" if left is not None else "срок не определён"
    print("✅ Вход в CRM выполнен")
    print(f"   Адрес:      {st['base']}")
    print(f"   Пользователь: {st['fullName']} ({st['login']})")
    print(f"   Тенант:     {st['tenantId']} · {st['tenantName']}")
    print(f"   Роль:       {', '.join(st['roles']) or '—'} · прав: {st['permissions']}")
    print(f"   Токен:      {st['token']}  (значение нигде не печатается)")
    print(f"   Годен до:   {st['expiresAt']} · {left_text}")
    print(f"   Кэш:        {st['cacheFile']}")
    print("\n   Дальше: python -m redcat.tools.crm_login --probe")
    return 0


if __name__ == "__main__":
    sys.exit(main())
