"""stand_sources — откуда у ЖК данные: ссылки источников из отчёта парсинга.

Зачем отдельный слой
--------------------
В `housing_complexes` нет колонок «источник» и «адрес фида»: сборщик кладёт
туда результат, а откуда он взялся, знает отчёт парсинга. Ссылки отчёта уже
разложены по строкам в `crm_parsing_overview_links` (см. препроцессор
`crm_parsing_overview_link_rows`): одна строка — одна ссылка, `level='complex'`,
`key` = id жилого комплекса. Здесь этот отчёт соединяется с таблицей ЖК по
идентификатору, и получаются **виртуальные** колонки:

    _источник       — «feed_yandex: фид Яндекса — trest-group.ru»
    _источник_url   — полные адреса источников
    _источник_тип   — тип источника: фид Яндекса, XML-экспорт, корень сайта…
    _источник_хост  — хосты источников

Почему виртуальные, а не настоящие
----------------------------------
1. Собранная база открыта `mode=ro` и пересоздаётся сборщиком: писать в неё
   новые колонки нельзя ни при каком раскладе.
2. Источник — не свойство комплекса, а факт отчёта. Он может отсутствовать
   (сборка прошла, ссылки в отчёте нет) — и это надо показывать пустым полем,
   а не выдуманным «сайт застройщика».
3. Слой участвует в выгрузке CSV, но не в правках и фильтрах: это чтение,
   а не поле, которое контент-менеджер исправляет.

Границы честности
-----------------
`crm_parsing_overview_links` на срезе 21.10.2026 знает 1 312 ЖК из 1 360.
Для остальных 48 источник честно пустой: в карточке так и написано, что
строки отчёта с этим id нет. Если таблицы отчёта в базе нет вовсе (урезанная
или старая сборка), виртуальные колонки не появляются — лучше не показать
ничего, чем показать пустую колонку как «источник не найден» у всех.

Кэш
---
Отчёт меняется вместе с базой, а не между запросами. Кэш ключуется путём,
`mtime` и размером файла: после нового прогона сборки отпечаток меняется и
карта перечитывается. Одна запись на процесс — отчёт небольшой (пара тысяч
строк), но на каждую страницу его читать незачем.
"""
from __future__ import annotations

import sqlite3
import urllib.parse

from redcat.stand import stand_data

COMPLEX_TABLE = "housing_complexes"
LINKS_TABLE = "crm_parsing_overview_links"
LEVEL = "complex"

# Виртуальные колонки. `virtual: True` — единственный признак для фронта:
# такие поля можно показать и выгрузить, но нельзя править, фильтровать и
# сортировать (SQL их не знает).
VIRTUAL_FIELDS = (
    {"name": "_источник", "label": "источник", "type": "TEXT", "virtual": True,
     "title": "модуль сбора · тип источника · хост"},
    {"name": "_источник_url", "label": "источник: адрес", "type": "TEXT",
     "virtual": True, "title": "полные адреса источников из отчёта парсинга"},
    {"name": "_источник_тип", "label": "источник: тип", "type": "TEXT",
     "virtual": True, "title": "фид Яндекса, XML-экспорт, JSON, корень сайта…"},
    {"name": "_источник_хост", "label": "источник: хост", "type": "TEXT",
     "virtual": True, "title": "хосты источников"},
)

# Что считать «настоящим» источником данных. Фид и XML-экспорт — машинные
# адреса, с них сборщик читает лоты; корень сайта и страница объекта — тоже
# источник, но обычно это HTML-разбор. Порядок нужен только для показа:
# первым идёт то, что вероятнее всего и есть фид.
KIND_RANK = {
    "фид Яндекса": 0,
    "XML-экспорт": 1,
    "JSON": 2,
    "прочий путь": 3,
    "корень сайта": 4,
    "страница объекта": 5,
    "битый URL": 6,
}

_CACHE: dict = {"key": None, "map": {}}


def _rank(entry: dict) -> tuple:
    return (KIND_RANK.get(entry.get("kind") or "", 9),
            entry.get("module") or "", entry.get("host") or "",
            entry.get("url") or "")


def _int(value) -> int:
    """Число из отчёта — без падения на мусоре.

    `stale`/`problems` приходят из чужой базы: пустая строка, NULL или
    «—» вместо числа не должны ронять всю карту источников и оставлять ЖК
    без адресов. Непонятное значение считаем нулём — это только счётчик
    для значка, а не данные для решения.
    """
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _load(db: str) -> dict:
    """{id ЖК: [источник]} из отчёта. Пустая карта — отчёта нет или он пуст."""
    try:
        path = stand_data.db_path(db)
    except stand_data.UnknownTable:
        return {}
    if not path.exists():
        return {}
    try:
        st = path.stat()
        key = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    if _CACHE["key"] == key:
        return _CACHE["map"]

    mapping: dict = {}
    try:
        with stand_data.opened(db) as conn:
            cols = {r["name"] for r in conn.execute(
                f"PRAGMA table_info({stand_data.quote(LINKS_TABLE)})")}
            # Без key/link строку не с чем связать; без level в таблице могут
            # лежать и застройщики, и модули — угадывать нельзя.
            if not {"key", "link", "level"} <= cols:
                raise sqlite3.OperationalError("в отчёте нет нужных колонок")

            def expr(name):
                return stand_data.quote(name) if name in cols else f"NULL AS {name}"

            sql = ("SELECT " + ", ".join(expr(n) for n in (
                "key", "module", "link", "link_host", "link_kind", "state",
                "stale", "problems", "lastRunAt")) +
                f" FROM {stand_data.quote(LINKS_TABLE)} WHERE level = ?")
            rows = conn.execute(sql, (LEVEL,))
            seen: set = set()
            for r in rows:
                url = str(r["link"] or "").strip()
                ident = str(r["key"] or "").strip()
                if not ident or not url:
                    continue
                host = str(r["link_host"] or "").strip()
                if not host:
                    try:
                        host = urllib.parse.urlparse(url).netloc.lower()
                    except ValueError:
                        host = ""
                module = str(r["module"] or "").strip()
                entry = {
                    "module": module,
                    "kind": str(r["link_kind"] or "").strip(),
                    "host": host,
                    "url": url,
                    "state": str(r["state"] or "").strip(),
                    "stale": _int(r["stale"]),
                    "problems": _int(r["problems"]),
                    "lastRunAt": str(r["lastRunAt"] or "").strip(),
                }
                # Один и тот же адрес от одного модуля — одна ссылка **у этого
                # ЖК**. Разные модули на том же адресе оставляем: это разные
                # пути сбора. Ключ дедупликации включает id: один общий фид
                # кормит десятки комплексов, и без id в ключе источники
                # доставались бы только первому из них.
                dedup = (ident, module, url)
                if dedup in seen:
                    continue
                seen.add(dedup)
                mapping.setdefault(ident, []).append(entry)
    except (sqlite3.Error, OSError):
        mapping = {}

    for entries in mapping.values():
        entries.sort(key=_rank)
    _CACHE["key"] = key
    _CACHE["map"] = mapping
    return mapping


def _unique(values) -> list:
    out, seen = [], set()
    for value in values:
        value = str(value or "").strip()
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _label(entries) -> str:
    """Короткая подпись для колонки и карточки каталога.

    Группируем по «модуль: тип», хосты складываем через запятую: у одного ЖК
    бывает три ссылки одного модуля, и повторять модуль трижды в ячейке
    незачем. Порядок групп — по `KIND_RANK`: фид раньше корня сайта.
    """
    groups: dict = {}
    for e in sorted(entries, key=_rank):
        head = ": ".join(part for part in (e.get("module"), e.get("kind")) if part)
        head = head or "источник"
        groups.setdefault(head, []).append(e.get("host"))
    parts = []
    for head, hosts in groups.items():
        hosts = _unique(hosts)
        parts.append(head + (" — " + ", ".join(hosts) if hosts else ""))
    return "; ".join(parts)


def _urls(entries) -> str:
    return "; ".join(_unique(e.get("url") for e in sorted(entries, key=_rank)))


def _kinds(entries) -> str:
    return ", ".join(_unique(e.get("kind") for e in sorted(entries, key=_rank)))


def _hosts(entries) -> str:
    return ", ".join(_unique(e.get("host") for e in sorted(entries, key=_rank)))


def virtual_fields(db: str, table: str) -> list:
    """Виртуальные колонки источника для таблицы — или [] для всех остальных.

    Наличие отчёта проверяется по непустой карте, а не по имени таблицы: в
    старой сборке таблица может быть, но без строк, и четыре пустые колонки
    «источник» только сбивали бы с толку.
    """
    if table != COMPLEX_TABLE:
        return []
    if not _load(db):
        return []
    return [dict(f) for f in VIRTUAL_FIELDS]


def attach(db: str, table: str, rows, id_field: str = "id") -> bool:
    """Добавляет виртуальные поля в строки на месте. Вызывать ДО слоя правок.

    Правка `id` (массовая замена в стенде) не должна менять источник: строку
    связываем с отчётом по идентификатору из сборки, пока он ещё исходный.
    """
    if table != COMPLEX_TABLE or not rows:
        return False
    mapping = _load(db)
    if not mapping:
        return False
    for row in rows:
        entries = mapping.get(str(row.get(id_field) or ""), ())
        row["_источник"] = _label(entries)
        row["_источник_url"] = _urls(entries)
        row["_источник_тип"] = _kinds(entries)
        row["_источник_хост"] = _hosts(entries)
    return True


def entries(db: str, table: str, record_id) -> list:
    """Структурированные источники одной записи — для блока в карточке."""
    if table != COMPLEX_TABLE:
        return []
    return [dict(e) for e in _load(db).get(str(record_id or ""), ())]


def entries_many(db: str, table: str, ids) -> dict:
    """{id: [источник]} одним чтением кэша — для страницы карточек."""
    if table != COMPLEX_TABLE:
        return {}
    mapping = _load(db)
    return {str(i): [dict(e) for e in mapping.get(str(i), ())]
            for i in ids if i not in (None, "")}
