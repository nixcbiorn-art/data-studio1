"""web_alerts — запуск правил оповещения и доставка результатов.

Почему доставка в web, а подсчёт в quality
-----------------------------------------
`redcat/quality/alerts.py` умеет только мерить и сравнивать — он не знает ни
про Telegram, ни про SSE-шину, ни про .env. Здесь собираются три вещи,
которые без web-слоя существовать не могут: адрес базы по имени таблицы,
каналы доставки и накопитель «мы уже об этом говорили».

Тишина важнее громкости
-----------------------
Планировщик hub смотрит расписание каждые 20 секунд. Правило «строк меньше
пяти» остаётся правдой и через минуту, и через шесть часов. Поэтому в
Telegram уходит *первое* срабатывание после нормального состояния и не чаще
раза в QUIET_MINUTES, а в стрим — смена состояния (провал и выздоровление).
Сам журнал при этом пишется каждый прогон: по нему видно, что правило горит
шестой час подряд, а не «один раз мигнуло».

Честность доставки
------------------
Отказ Telegram записывается как `telegram_failed` с причиной и не засчитывается
как «сообщили»: накопитель не обновляется, следующая проверка попробует снова.
Иначе правило выглядело бы отработавшим, а человек бы ничего не увидел.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

from redcat.quality import alerts
from redcat.web.web_config import DATA_DB, EXTERNAL_DB, HISTORY_DIR, STUDIO_DB
from redcat.web.web_stream import publish

STATE_FILE = HISTORY_DIR / "alert_state.json"
QUIET_MINUTES = 360                     # 6 часов: не чаще раза в полсуток
VALID_CHANNELS = ("stream", "telegram", "none")
STATE_TEXT = {
    "ok": "в норме",
    "fired": "сработало",
    "empty": "считать нечего",
    "broken": "правило не работает",
}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _esc(text) -> str:
    return (str(text or "").replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


# ── каналы и адрес базы ─────────────────────────────────────────────────────
def channels_of(rule: dict) -> set:
    text = str((rule or {}).get("channels") or "stream").lower()
    parts = {c.strip() for c in re.split(r"[,\s;]+", text) if c.strip()}
    if "none" in parts:
        return set()
    return parts & {"stream", "telegram"}


def _db_pair(data_db, external_db) -> tuple:
    """Базы берутся в момент вызова, а не в момент импорта модуля.

    Значение по умолчанию, вычисленное в сигнатуре, — это слепок пути на
    время импорта: подменить адрес базы из конфигурации или теста было
    нельзя, и планировщик мерил бы правила по старой базе, пока остальная
    программа смотрела в новую.
    """
    return (Path(DATA_DB if data_db is None else data_db),
            Path(EXTERNAL_DB if external_db is None else external_db))


def resolve_db(rule: dict, data_db=None, external_db=None,
               external_tables=()) -> Path:
    """Где искать величину: в основной базе или в внешней.

    Для вида `sql` поле `source` значит не таблицу, а базу: пусто — основная,
    `external` — внешняя. Так запрос может считать и там, и там, не заводя
    отдельной колонки под адрес.
    """
    data_db, external_db = _db_pair(data_db, external_db)
    kind = str((rule or {}).get("kind") or "").strip()
    source = str((rule or {}).get("source") or "").strip()
    if kind == "sql":
        return external_db if source == "external" else data_db
    if source and source in set(external_tables or ()):
        return external_db
    return data_db


def _external_tables() -> set:
    """Имена таблиц внешней базы — та же логика, что у web_data.db_for_table."""
    try:
        from redcat.web.web_data import _external_table_names
        return set(_external_table_names() or ())
    except Exception:                                     # noqa: BLE001
        return set()


# ── накопитель «уже говорили» ───────────────────────────────────────────────
def read_state() -> dict:
    """Пустое состояние — это накопитель без записей, а не аварийный флаг.

    Файл мог обрезаться на падении процесса; молча начать с чистого листа
    значит ещё раз отправить «сработало» заново — неприятно, но не страшно.
    Падать из-за этого нельзя: проверки правила важнее истории о них.
    """
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    rules = data.get("rules")
    if not isinstance(rules, dict):
        rules = {}
    data["rules"] = rules
    return data


def write_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def _in_quiet(last_fire, now: datetime,
              minutes: int = QUIET_MINUTES) -> bool:
    if not last_fire:
        return False
    try:
        prev = datetime.fromisoformat(str(last_fire))
    except (TypeError, ValueError):
        return False
    return (now - prev).total_seconds() < minutes * 60


def is_due(rule: dict, now: datetime | None = None) -> bool:
    """Созрело ли правило: cron важнее интервала; битой cron не созревает."""
    now = now or datetime.now()
    last = None
    if rule.get("last_run"):
        try:
            last = datetime.fromisoformat(str(rule["last_run"]))
        except (TypeError, ValueError):
            last = None
    spec = str(rule.get("cron") or "").strip()
    if spec:
        from redcat.collection import cron_spec
        if cron_spec.validate(spec):
            return False
        if last is None:
            return True
        return cron_spec.is_due(spec, last, now)
    if last is None:
        return True
    try:
        minutes = int(rule.get("interval_minutes") or 60)
    except (TypeError, ValueError):
        minutes = 60
    return (now - last).total_seconds() >= minutes * 60


# ── тексты и доставка ───────────────────────────────────────────────────────
def format_text(rule: dict, res: dict) -> str:
    head = {"fired": "🔴", "ok": "🟢", "empty": "⚪",
            "broken": "⚠️"}.get(res.get("state"), "•")
    lines = [f"{head} <b>{_esc(rule.get('name') or 'правило')}</b>",
             _esc(res.get("text") or "")]
    if res.get("reason"):
        lines.append(f"<i>{_esc(res['reason'])}</i>")
    return "\n".join(lines)


def _payload(rule: dict, res: dict) -> dict:
    return {"rule_id": rule.get("id"), "name": rule.get("name"),
            "kind": rule.get("kind"), "state": res.get("state"),
            "value": res.get("value"), "unit": res.get("unit"),
            "text": res.get("text"), "reason": res.get("reason"),
            "ts": _now()}


def telegram_send(text: str) -> dict:
    """Отправка в тот же чат, что и почтовые уведомления.

    Делегируем web_mail_notify: там уже есть чтение .env, urllib вместо
    requests (api_guard не пропускает POST из requests) и разбор ответа.
    """
    from redcat.web.web_mail_notify import _telegram_send
    return _telegram_send(text)


def run_rule(db_path, rule: dict, data_db=None, external_db=None,
             now: datetime | None = None, notify: bool = True) -> dict:
    """Одна проверка: померить → доставить → записать в журнал.

    `notify=False` — это «предпросмотр из интерфейса»: посчитать и показать,
    ничего не отправляя и не двигая накопитель.
    """
    now = now or datetime.now()
    path = resolve_db(rule, data_db, external_db, _external_tables())
    res = dict(alerts.evaluate(rule, path, now=now))
    rid = rule.get("id")
    delivered: list = []
    error = None
    sent_now = False

    state = read_state()
    key = str(rid)
    prev = state["rules"].get(key) or {}
    channels = channels_of(rule) if notify else set()

    if res["state"] == "fired":
        if "stream" in channels:
            publish("alert:fired", _payload(rule, res))
            delivered.append("stream")
        if "telegram" in channels and not _in_quiet(prev.get("last_fire"), now):
            got = telegram_send(format_text(rule, res))
            if got.get("ok"):
                delivered.append("telegram")
                sent_now = True
            else:
                delivered.append("telegram_failed")
                error = got.get("error") or "неизвестная причина"
    elif channels and prev.get("last_state") != res["state"]:
        if "stream" in channels:
            publish(f"alert:{res['state']}", _payload(rule, res))
            delivered.append("stream")
        if "telegram" in channels and res["state"] == "ok" \
                and prev.get("last_state") == "fired":
            got = telegram_send(format_text(rule, res))
            if got.get("ok"):
                delivered.append("telegram")
            else:
                delivered.append("telegram_failed")
                error = got.get("error") or "неизвестная причина"

    delivered_text = ",".join(delivered) if delivered else "none"
    res["delivered"] = delivered_text
    res["delivery_error"] = error
    if rid is not None:
        alerts.set_run(db_path, rid, res, delivered=delivered_text)
        if notify:
            state["rules"][key] = {
                "last_state": res["state"],
                "last_fire": (now.isoformat(timespec="seconds") if sent_now
                              else prev.get("last_fire")),
            }
            write_state(state)
    return res


def run_all(db_path=STUDIO_DB, data_db=None, external_db=None,
            now: datetime | None = None, only_due: bool = True,
            notify: bool = True) -> dict:
    """Прогон по всем включённым правилам. Ответ — сводка, не молчание."""
    now = now or datetime.now()
    rules = [r for r in alerts.list_rules(db_path, only_enabled=True)
             if not only_due or is_due(r, now)]
    counts = {"ok": 0, "fired": 0, "empty": 0, "broken": 0}
    results = []
    for rule in rules:
        try:
            res = run_rule(db_path, rule, data_db=data_db,
                           external_db=external_db, now=now, notify=notify)
        except Exception as e:                            # noqa: BLE001
            # Правило, которое умело падать, не должно обрывать весь прогон:
            # считаем это состоянием broken и пишем причину.
            res = {"state": "broken", "text": f"проверка упала: "
                                             f"{type(e).__name__}: {e}",
                   "value": None, "delivered": "none",
                   "delivery_error": str(e)}
        state = res["state"] if res["state"] in counts else "broken"
        counts[state] += 1
        results.append({"id": rule.get("id"), "name": rule.get("name"),
                        "state": state, "text": res.get("text"),
                        "delivered": res.get("delivered"),
                        "delivery_error": res.get("delivery_error")})
    if notify and rules:
        publish("alerts:run", {"checked": len(rules), "counts": counts,
                               "ts": _now()})
    enabled = alerts.list_rules(db_path, only_enabled=True)
    return {"checked": len(rules), "counts": counts, "results": results,
            "skipped": len(enabled) - len(rules)}


def status(db_path=STUDIO_DB, limit: int = 50) -> dict:
    """Всё, что нужно экрану правил: список, журнал, палитра значений."""
    from redcat.web.web_env import read_env
    rows = []
    for rule in alerts.list_rules(db_path):
        item = dict(rule)
        item["what"] = alerts.describe_rule(rule)
        item["channels_list"] = sorted(channels_of(rule))
        item["state_text"] = STATE_TEXT.get(rule.get("last_state") or "",
                                            "ещё не проверялось")
        rows.append(item)
    env = read_env() or {}
    return {"rules": rows,
            "events": alerts.list_events(db_path, limit=limit),
            "counts": alerts.counts(db_path),
            "kinds": [{"key": k, "label": v} for k, v in alerts.KINDS.items()],
            "ops": [{"key": k, "label": v} for k, v in alerts.OPS.items()],
            "aggs": [{"key": a, "label": alerts.AGG_LABELS[a]}
                     for a in alerts.AGGS],
            "channels": list(VALID_CHANNELS),
            "telegram_ready": bool(env.get("TELEGRAM_BOT_TOKEN")
                                   and env.get("TELEGRAM_CHAT_ID")),
            "quiet_minutes": QUIET_MINUTES,
            "state_file": str(STATE_FILE)}


def test_delivery(rule_name: str = "Проверка связи") -> dict:
    """Одно тестовое сообщение в чат — чтобы настроить каналы вслепую не пришлось."""
    got = telegram_send(f"🔔 <b>RedCat Studio</b>: проверка каналов "
                        f"оповещения ({rule_name}).")
    return {"ok": bool(got.get("ok")), "error": got.get("error")}
