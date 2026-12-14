"""scrape_plan — на какие волны разбить источники прогона.

Почему нельзя просто бросить все спеки в пул
--------------------------------------------
Источники связаны: дочерний берёт значения дробления из уже собранного
родителя (`split_values_from` → `collected[parent]` в scrape_collect). Если
родитель и дочка стартуют одновременно, дочка видит пустого родителя и либо
пропускается, либо уходит в `split_values_extra`. Сегодня это работает именно
потому, что очередь строгая: `regions` собирается раньше `housing_complexes`.

Поэтому прогон делится на волны — топологические уровни того же графа
зависимостей. Внутри волны источники независимы и едут параллельно, следующая
волна стартует только когда предыдущая закончена. Глубина у нас маленькая
(обычно 2-3), так что почти всё и так едет одновременно.

Отдельная дорожка для browser-источников
----------------------------------------
`fetch_mode: "browser"` идёт через Playwright, а его sync-API привязан к
треду, который его запустил: зелёные корутины Playwright не переносятся между
потоками, и два источника в двух потоках ломаются не «тихо», а падением
зелёного лога. Такие спеки едут в ОДНОМ выделенном треде, по очереди, но не
блокируя пул обычных источников.

Циклы и несуществующие родители
-------------------------------
Спеки правит человек через JSON. Ссылка на несобранный в этом прогоне ключ —
не ошибка (у дочернего есть `split_values_extra`, а родитель может быть
припаркован), а цикл (`a <- b <- a`) алгоритм Кана просто не разберёт. Такое
кольцо дописывается последней волной с предупреждением: лучше прогон с одной
лишней последовательной ступенью, чем падение планировщика.
"""
from __future__ import annotations

import os
from collections import deque

# Сколько источников собирать одновременно по умолчанию. Больше четырёх —
# уже спор с сервером, а не с локальной машиной: каждый источник несёт свою
# параллельность, а бюджет хоста (scrape_hostlane) общий.
DEFAULT_SOURCE_WORKERS = 4

# Потолок заведомо грубый: смысл не в защите железа, а в том, что 12
# одновременных источников означают 12 одновременных диалогов с API, и это
# почти всегда медленнее, а не быстрее.
MAX_SOURCE_WORKERS = 12


def split_parent(spec):
    """Ключ источника-родителя, из которого этот спек берёт значения дробления.

    Только если дробление реально используется: `split_values_from` без
    `split_param`/`split_url_template` ни к чему не привязан (такие спеки
    встречаются — поле осталось от старой формы описания).
    """
    if not (getattr(spec, "split_param", "") or getattr(spec, "split_url_template", "")):
        return None
    return getattr(spec, "split_values_from", None) or None


def is_isolated(spec):
    """Источник, который нельзя пускать в общем пуле тредах (Playwright)."""
    return getattr(spec, "fetch_mode", "http") == "browser"


def build_waves(specs):
    """Разложить спеки по волнам зависимостей.

    Возвращает dict:
      waves     — [[spec, ...], ...]; в волну попадают и browser-источники,
                  иначе их дочерние не дождались бы родителя;
      isolated  — browser-спеки (им нужен один выделенный тред);
      levels    — {key: номер волны} для отладки и логов;
      warnings  — что планировщик счёл странным и как это обошёл.
    Порядок внутри волны — исходный порядок прогона, чтобы вывод и мерж
    результатов были предсказуемы.
    """
    specs = list(specs)
    isolated = [s for s in specs if is_isolated(s)]
    pool = specs
    keys = [s.key for s in pool]
    known = set(keys)
    warnings = []

    deps = {}       # key -> родитель (внутри этого прогона)
    children = {k: [] for k in keys}
    for s in pool:
        parent = split_parent(s)
        if not parent:
            continue
        if parent == s.key:
            warnings.append(f"источник '{s.key}' дробится сам по себе — "
                            f"зависимость проигнорирована")
            continue
        if parent not in known:
            # Не ошибка: родителя нет в этом прогонe (--only, припаркованный
            # справочник). Дочерний возьмёт split_values_extra или прошлый
            # снимок — как и работал в строгой очереди.
            continue
        deps[s.key] = parent
        children[parent].append(s.key)

    indeg = {k: (1 if k in deps else 0) for k in keys}
    remaining = set(keys)
    waves = []
    level_of = {}
    frontier = deque(sorted((k for k in keys if indeg[k] == 0),
                            key=keys.index))
    level = 0
    while remaining:
        if not frontier:
            break
        current = list(frontier)
        frontier.clear()
        order = sorted(current, key=keys.index)
        for k in order:
            remaining.discard(k)
            level_of[k] = level
        nxt = []
        for k in order:
            for child in children.get(k, ()):
                indeg[child] -= 1
                if indeg[child] <= 0:
                    nxt.append(child)
        waves.append([_by_key(pool, k) for k in order])
        level += 1
        frontier.extend(sorted(nxt, key=keys.index))

    if remaining:
        stuck = sorted(remaining, key=keys.index)
        warnings.append(
            "цикл зависимостей не разобрался: "
            + ", ".join(f"'{k}' <- '{deps.get(k)}'" for k in stuck)
            + " — дописано последней волной, соберётся последовательно")
        level_of.update({k: level for k in stuck})
        waves.append([_by_key(pool, k) for k in stuck])

    return {"waves": waves, "isolated": isolated, "levels": level_of,
            "warnings": warnings, "deps": deps,
            "depth": len(waves)}


def _by_key(pool, key):
    for s in pool:
        if s.key == key:
            return s
    raise KeyError(key)


def lanes(wave):
    """Сколько дорожек движется в этой волне одновременно.

    HTTP-источник — своя дорожка (свой тред со своим event loop'ом). Все
    browser-источники волны делят ОДНУ выделенную дорожку: их тред один, но
    он всё равно отдельный — волна из Playwright-источника и HTTP-источника
    едет по двум дорожкам сразу, а не ждёт друг друга.
    """
    http = sum(1 for s in wave if not is_isolated(s))
    return http + (1 if len(wave) - http else 0)


def worker_count(specs, waves=None, requested=None):
    """Сколько тредов завести: столько, сколько реально нужно этому прогону.

    Один источник — один тред (поведение ровно как у старой очереди).
    Десять независимых — не десять: максимум берём из самой широкой волны, а
    сверху ограничиваем запросом/переменной окружения.
    """
    waves = waves if waves is not None else build_waves(specs)["waves"]
    widest = max((lanes(w) for w in waves), default=0)
    if requested in (None, ""):
        requested = os.environ.get("REDCAT_SOURCE_WORKERS", "") or None
    if requested not in (None, ""):
        try:
            n = int(float(str(requested).strip()))
        except (TypeError, ValueError):
            n = DEFAULT_SOURCE_WORKERS
        if n < 1:
            n = 1
        return max(1, min(widest if widest else 1, n, MAX_SOURCE_WORKERS))
    return max(1, min(widest, DEFAULT_SOURCE_WORKERS))
