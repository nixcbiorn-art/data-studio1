"""web_health — сводка «что сейчас не читается» для /api/health.

Каждый факт о сбое уже где-то живёт: несчитанные базы — в
`web_data.read_errors()` и `drift.read_errors()`, состояние воркера фида —
в `web_stream_feed.get_stats()`, guard только-чтения — в `api_guard`. По
отдельности они видны, только если открыть пять вкладок. Здесь они
собираются в один отчёт.

Два списка, и они не взаимозаменяемы:

  problems — сломанное чтение, упавший или молчащий воркер. Пока список
             непустой, `ok` не может быть `True`.
  notes    — состояние, которое сбоем не является: данные ещё не собраны,
             истории запусков нет, источников для отслеживания ноль.

Плюс `checked` — что именно посмотрели: «всё чисто» без перечня проверок
отличается от «мы ничего не проверяли» только словами, поэтому слова
обязательны.
"""
from __future__ import annotations

from datetime import datetime

from redcat.core import api_guard
from redcat.web.web_config import DATA_DB, EXTERNAL_DB, STATS_DB, STUDIO_DB

# Воркер фида делает шаг за FEED_POLL_SECONDS (120 с). Три шага без единого
# завершённого опроса означают, что он либо умер, либо его не запускали —
# и всё это время «изменений нет» было неправдой.
FEED_STALE_SECONDS = 3 * 120


def _age_seconds(iso: str) -> float | None:
    try:
        return (datetime.now() - datetime.fromisoformat(iso)).total_seconds()
    except (TypeError, ValueError):
        return None


def _run_note() -> str | None:
    """Что сказал последний запуск; None — если сказать нечего."""
    from redcat.web.web_data import runs_history
    runs = runs_history(limit=1)
    if not runs:
        return None
    last = runs[-1]
    count = last.get("primary_count")
    if count is None:
        count = last.get("apartments_count")
    return (f"последний запуск #{last.get('run_id', '—')}: "
            f"{last.get('started_at') or '—'}, "
            f"записей: {count if count is not None else 'не записано'}, "
            f"код: {last.get('exit_code', 0)}")


def _feed_problems(feed: dict) -> tuple[list, list]:
    problems, notes = [], []
    sources = int(feed.get("sources") or 0)
    not_collected = sorted(set(feed.get("not_collected") or ()))
    if feed.get("last_error"):
        problems.append(f"лента: воркер упал: {feed['last_error']}")
    for key, reason in sorted((feed.get("unreadable") or {}).items()):
        problems.append(f"лента: {key} — число записей не проверено ({reason})")
    for key in (feed.get("removed") or []):
        problems.append(f"лента: источник «{key}» исчез из списка отслеживаемых")
    if not_collected:
        # Отсутствие базы — не сбой: на свежей установке сбор ещё не
        # запускался, и 22 «проблемы» из «файла базы нет» отправляли бы
        # человека искать поломку там, где ничего не сломано.
        note = (f"лента: {len(not_collected)} источник(ов) ещё не собрано "
                f"(базы нет — это не сбой)")
        if len(not_collected) <= 6:
            note += ": " + ", ".join(not_collected)
        else:
            note += ": " + ", ".join(not_collected[:6]) + ", …"
        notes.append(note)
    last_poll = feed.get("last_poll")
    if sources and not last_poll:
        if not_collected and len(not_collected) == sources:
            notes.append("лента: опроса не было — ни одна база ещё не собрана")
        else:
            problems.append(
                f"лента: источников {sources}, но опрос не отработал ни разу")
    elif last_poll:
        age = _age_seconds(str(last_poll))
        if age is None:
            notes.append(f"лента: время последнего опроса не разобрать: {last_poll}")
        elif age > FEED_STALE_SECONDS:
            problems.append(
                f"лента молчит {int(age)} с при шаге опроса {FEED_STALE_SECONDS} с — "
                f"воркер, скорее всего, не работает")
    if not sources:
        notes.append("лента: источников для отслеживания сейчас нет")
    return problems, notes


def _databases() -> list:
    items = []
    for path in (DATA_DB, EXTERNAL_DB, STUDIO_DB, STATS_DB):
        try:
            exists = path.exists()
            size = path.stat().st_size if exists else 0
        except OSError:
            exists, size = False, 0
        items.append({"name": path.name, "path": str(path),
                      "exists": bool(exists), "size": int(size)})
    return items


def collect() -> dict:
    """Собирает отчёт о здоровье студии. Только чтение, без side-effects."""
    from redcat.web import web_data

    problems: list = []
    notes: list = []
    checked: list = []

    errors = web_data.read_errors()
    for key, reason in sorted(errors.items()):
        problems.append(f"не читается {key}: {reason}")
    checked.append("журнал сбоев чтения (история запусков, аномалии, "
                   "ряды значений, каталог источников)")

    # История заполненности живёт в тех же файлах и молчит так же честно,
    # как web_data: без её журнала «всё чисто» означало бы «не заглянули».
    from redcat.quality import drift
    drift_errors = drift.read_errors()
    for key, reason in sorted(drift_errors.items()):
        problems.append(f"не читается {key}: {reason}")
    errors = {**errors, **drift_errors}
    checked.append("журнал сбоев чтения истории заполненности (профили, "
                   "тренд по полям)")

    from redcat.web import web_stream_feed
    feed = web_stream_feed.get_stats()
    feed_problems, feed_notes = _feed_problems(feed)
    problems += feed_problems
    notes += feed_notes
    checked.append("воркер ленты источников")

    # Отброшенное условие фильтра = выдача шире запрошенной. Это не «пусто»,
    # а неверные цифры, поэтому — в problems, а не в notes.
    from redcat.web import web_filters
    for key, reason in sorted(web_filters.filter_notes().items()):
        # «условие отброшено» и «условие прошло непроверенным» — разные беды,
        # и путать их в отчёте нельзя: первая сужает выдачу, вторая не даёт
        # ручательства, что поле вообще существует.
        label = ("фильтр не наложен" if key.startswith("virtual_filter:")
                 else "фильтры не проверены")
        problems.append(f"{label} ({key}): {reason}")
    checked.append("условия фильтров, которые не удалось наложить")

    dbs = _databases()
    for d in dbs:
        if not d["exists"]:
            notes.append(f"база {d['name']} не найдена — данные ещё не собраны "
                         f"или вкладка с ней не открывалась")
    checked.append("файлы баз и их размеры")

    run_note = _run_note()
    if run_note:
        notes.append(run_note)
    checked.append("последний запуск сбора")

    now = datetime.now().isoformat(timespec="seconds")
    return {
        "ok": not problems,
        "problems": problems,
        "notes": [n for n in notes if n],
        "checked": checked,
        "read_errors": dict(errors),
        "feed": feed,
        "databases": dbs,
        "guard": {"blocked": api_guard.blocked_count(),
                  "text": api_guard.status_text()},
        "server_time": now,
    }
