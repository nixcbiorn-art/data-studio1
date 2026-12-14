"""
СТОРОЖ (watcher): лёгкий опрос API между полными сборами, без сохранения данных
================================================================================
Полный сбор идёт раз в день (обычно в 10:00). Между сборами этот модуль ходит
по отслеживаемым источникам дешёвыми GET-пробами и ловит изменения раньше,
чем завтрашний прогон: «+3 квартиры, 12 цен обновлено».

Принципы (согласованы с остальным проектом):

  • Только GET. Guard наследуется из redcat.core.api_guard — наружу уходят
    только GET/HEAD/OPTIONS, журналируются все исходящие запросы.
  • Данные не сохраняются. В watch_state.db лежат только хэши записей,
    наборы полей (для дрейфа схемы), счётчики и события — килобайты даже
    за год, и по ним нельзя восстановить сами данные.
  • Первый прогон по источнику — тихая базовая линия: без уведомлений,
    чтобы не свалить вас «изменениями», которые всегда были.
  • Неполная проба (сеть, не-200, не-JSON) НЕ считается изменением данных.
    Это отдельное событие «источник недоступен» после N сбоев подряд,
    и отдельное «восстановился» — когда проба снова прошла.
  • Уведомления уходят в уже настроенный Telegram-чат приложения
    (те же TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID из .env). Тихие часы
    задаются переменной окружения WATCH_QUIET_HOURS="23:00-08:00":
    уведомления гасятся, события при этом всё равно пишутся в базу.

Запуск — один короткий цикл проб (Планировщик Windows дёргает его каждые
N минут; долгоживущего демона не нужно — цикл сам завершается):

    python -m redcat.collection.watcher                 # один цикл
    python -m redcat.collection.watcher --dry-run     # без Telegram, только текст
    python -m redcat.collection.watcher --list        # состояние источников

Конфигурация — config/watch.json (образец: config/watch.example.json).
Код выхода: 0 — цикл прошёл, 2 — нечего смотреть (конфиг отсутствует
или в нём нет включённых источников), причина печатается, а не молчание.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time as dtime
from pathlib import Path

# Guard включается импортом: наружу из этого процесса уходят только GET.
import redcat.core.api_guard  # noqa: F401

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "watch.json"
DEFAULT_STATE = PROJECT_ROOT / "watch_state.db"

DEFAULT_TIMEOUT = 30          # секунды на одну пробу
DEFAULT_FAIL_THRESHOLD = 3    # столько сбоев подряд = «источник недоступен»

# Поля, которые считаем идентификаторами записи (первое найденное wins).
ID_KEYS = ("id", "uuid", "uid", "key", "slug", "code")


# ──────────────────────────────────────────────────────────────
#  Цели наблюдения и конфигурация
# ──────────────────────────────────────────────────────────────

@dataclass
class WatchTarget:
    name: str
    url: str
    data_path: tuple = ()      # где в ответе массив записей, напр. ("items",)
    interval_min: int = 0      # не чаще чем раз в N минут (0 = каждый цикл)
    enabled: bool = True
    headers: dict = field(default_factory=dict)  # напр. X-Tenant-Id для шлюза


def load_targets(path: Path) -> list:
    """Читает конфигурацию сторожа. Отсутствующий файл — это честное
    «нечего смотреть», а не ошибка: вызывающий код решает сам."""
    path = Path(path)
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data.get("sources") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    targets = []
    for it in items:
        if not isinstance(it, dict) or not it.get("enabled", True):
            continue
        if not it.get("name") or not it.get("url"):
            continue
        targets.append(WatchTarget(
            name=str(it["name"]),
            url=str(it["url"]),
            data_path=tuple(it.get("data_path") or ()),
            interval_min=int(it.get("interval_min") or 0),
            headers=dict(it.get("headers") or {}),
        ))
    return targets


# ──────────────────────────────────────────────────────────────
#  Проба: GET → JSON → записи → хэши
# ──────────────────────────────────────────────────────────────

class ProbeError(Exception):
    """Проба не удалась: сеть, не-200, не-JSON, нет data_path.
    Это сбой наблюдения, а НЕ изменение данных — путать нельзя."""

    def __init__(self, message: str, status=None):
        super().__init__(message)
        self.status = status


def http_get_json(url: str, timeout: int = DEFAULT_TIMEOUT, headers: dict = None):
    hdrs = {"Accept": "application/json",
            "User-Agent": "redcat-watcher/1.0 (+read-only)"}
    hdrs.update(headers or {})
    req = urllib.request.Request(url, method="GET", headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            raw = resp.read()
    except ProbeError:
        raise
    except Exception as e:  # noqa: BLE001 — любая сетевая ошибка = сбой пробы
        raise ProbeError(f"{type(e).__name__}: {e}")
    if status != 200:
        raise ProbeError(f"HTTP {status}", status=status)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        raise ProbeError("ответ не JSON")


def extract_records(payload, data_path: tuple = ()) -> list:
    """Достаёт список записей из ответа. Без data_path: список — как есть,
    словарь — одна запись, скаляр — одна запись-значение."""
    node = payload
    for key in data_path:
        if isinstance(node, dict) and key in node:
            node = node[key]
        else:
            raise ProbeError(f"data_path не найден: {key!r}")
    if isinstance(node, list):
        return [r if isinstance(r, dict) else {"_value": r} for r in node]
    if isinstance(node, dict):
        return [node]
    return [{"_value": node}]


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)


def fingerprint_record(rec: dict) -> str:
    """Хэш записи. Это единственное, что попадает в базу состояния."""
    return hashlib.sha256(_canon(rec).encode("utf-8")).hexdigest()


def record_key(rec: dict) -> str:
    """Ключ записи для сравнения «та же запись». Без id-подобного поля
    ключем служит сам хэш: тогда изменение записи честно выглядит как
    «одна удалена + одна добавлена», а не как магическая перепись."""
    for k in ID_KEYS:
        v = rec.get(k)
        if isinstance(v, (str, int)) and not isinstance(v, bool):
            return f"{k}={v}"
    return "hash:" + fingerprint_record(rec)


def diff_records(old: dict, new: dict) -> dict:
    """old/new: {rec_key: hash}. Только счётчики — данных здесь нет."""
    old_keys, new_keys = set(old), set(new)
    added = new_keys - old_keys
    removed = old_keys - new_keys
    changed = {k for k in old_keys & new_keys if old[k] != new[k]}
    return {"added": len(added), "removed": len(removed), "changed": len(changed)}


def schema_fields(records: list) -> set:
    return {k for r in records for k in r.keys()}


# ──────────────────────────────────────────────────────────────
#  Тихие часы
# ──────────────────────────────────────────────────────────────

def _parse_hhmm(s: str) -> dtime:
    h, m = s.strip().split(":", 1)
    return dtime(int(h), int(m))


def in_quiet_hours(now: datetime = None, spec: str = None) -> bool:
    """WATCH_QUIET_HOURS="23:00-08:00". Интервал может пересекать полночь.
    Битый формат — не «всё тихо», а «тихих часов нет»: лучше лишнее
    уведомление, чем молчание из-за опечатки."""
    spec = spec if spec is not None else os.environ.get("WATCH_QUIET_HOURS", "")
    if not spec or "-" not in spec:
        return False
    a, b = spec.split("-", 1)
    try:
        t1, t2 = _parse_hhmm(a), _parse_hhmm(b)
    except Exception:
        return False
    cur = (now or datetime.now()).time()
    if t1 <= t2:
        return t1 <= cur < t2
    return cur >= t1 or cur < t2   # интервал через полночь


# ──────────────────────────────────────────────────────────────
#  Состояние: только хэши, счётчики и события
# ──────────────────────────────────────────────────────────────

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(
  name TEXT PRIMARY KEY,
  url TEXT,
  fields TEXT NOT NULL DEFAULT '[]',
  checked_at TEXT,
  fails INTEGER NOT NULL DEFAULT 0,
  down_alerted INTEGER NOT NULL DEFAULT 0,
  baseline_at TEXT
);
CREATE TABLE IF NOT EXISTS fingerprints(
  source TEXT NOT NULL,
  rec_key TEXT NOT NULL,
  rec_hash TEXT NOT NULL,
  PRIMARY KEY(source, rec_key)
);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT NOT NULL,
  at TEXT NOT NULL,
  kind TEXT NOT NULL,
  message TEXT NOT NULL
);
"""


class State:
    def __init__(self, path):
        self.path = Path(path)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    def get_source(self, name: str):
        row = self.conn.execute(
            "SELECT * FROM sources WHERE name=?", (name,)).fetchone()
        return dict(row) if row else None

    def save_source(self, name: str, url: str, fields: set,
                    checked_at: str, fails: int = 0, down_alerted: int = 0,
                    baseline_at: str = None):
        self.conn.execute(
            """INSERT INTO sources(name,url,fields,checked_at,fails,
                                  down_alerted,baseline_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET
                 url=excluded.url, fields=excluded.fields,
                 checked_at=excluded.checked_at, fails=excluded.fails,
                 down_alerted=excluded.down_alerted,
                 baseline_at=COALESCE(excluded.baseline_at, sources.baseline_at)""",
            (name, url, json.dumps(sorted(fields), ensure_ascii=False),
             checked_at, fails, down_alerted, baseline_at))
        self.conn.commit()

    def set_fingerprints(self, name: str, fps: dict):
        with self.conn:
            self.conn.execute("DELETE FROM fingerprints WHERE source=?", (name,))
            self.conn.executemany(
                "INSERT OR REPLACE INTO fingerprints VALUES(?,?,?)",
                [(name, k, h) for k, h in fps.items()])

    def get_fingerprints(self, name: str) -> dict:
        rows = self.conn.execute(
            "SELECT rec_key, rec_hash FROM fingerprints WHERE source=?",
            (name,)).fetchall()
        return {r["rec_key"]: r["rec_hash"] for r in rows}

    def add_event(self, source: str, kind: str, message: str, at: str):
        self.conn.execute(
            "INSERT INTO events(source,at,kind,message) VALUES(?,?,?,?)",
            (source, at, kind, message))
        self.conn.commit()

    def recent_events(self, limit: int = 20) -> list:
        rows = self.conn.execute(
            "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


# ──────────────────────────────────────────────────────────────
#  Уведомления: тот же Telegram-чат, что у остальных уведомлений приложения
# ──────────────────────────────────────────────────────────────

def notify_telegram(text: str) -> dict:
    """Отправка через общий путь приложения (web_mail_notify). Импорт ленивый:
    модуль остаётся пригодным и без веб-слоя (тесты, CLI)."""
    from redcat.web.web_mail_notify import _telegram_send
    return _telegram_send(text)


# ──────────────────────────────────────────────────────────────
#  Сторож
# ──────────────────────────────────────────────────────────────

@dataclass
class CycleResult:
    probed: int = 0
    skipped: list = field(default_factory=list)      # ещё не подошло interval_min
    changed: list = field(default_factory=list)      # имена источников с изменениями
    notified: int = 0
    down: list = field(default_factory=list)         # ушедшие в «недоступен»
    recovered: list = field(default_factory=list)
    errors: list = field(default_factory=list)       # сбои пробы (до порога алерта)


class Watcher:
    def __init__(self, state_path=DEFAULT_STATE, notify=None,
                 dry_run: bool = False, fail_threshold: int = DEFAULT_FAIL_THRESHOLD,
                 now=None):
        self.state = State(state_path)
        self.notify = notify or notify_telegram
        self.dry_run = dry_run
        self.fail_threshold = fail_threshold
        self._now = now          # тестам: фиксированное время

    def _now_str(self) -> str:
        return (self._now or datetime.now()).isoformat(timespec="seconds")

    def _send(self, text: str, result: CycleResult):
        if self.dry_run or in_quiet_hours(now=self._now):
            return
        try:
            r = self.notify(text)
            if r.get("ok"):
                result.notified += 1
            else:
                # Уведомление не ушло — событие остаётся в базе, причина
                # видна в консоли, а не сгорает молча.
                print(f"⚠️ Telegram: {r.get('error')}", file=sys.stderr)
        except Exception as e:  # noqa: BLE001 — уведомление не должно ронять цикл
            print(f"⚠️ уведомление не отправлено: {e}", file=sys.stderr)

    def _due(self, target: WatchTarget) -> bool:
        if not target.interval_min:
            return True
        row = self.state.get_source(target.name)
        if not row or not row.get("checked_at"):
            return True
        try:
            last = datetime.fromisoformat(row["checked_at"])
        except ValueError:
            return True
        delta = (self._now or datetime.now()) - last
        return delta.total_seconds() >= target.interval_min * 60

    def probe_target(self, target: WatchTarget, result: CycleResult):
        if not self._due(target):
            result.skipped.append(target.name)
            return
        now = self._now_str()
        try:
            payload = http_get_json(target.url, headers=target.headers)
            records = extract_records(payload, target.data_path)
        except ProbeError as e:
            self._handle_failure(target, str(e), now, result)
            return

        fps = {record_key(r): fingerprint_record(r) for r in records}
        fields = schema_fields(records)
        row = self.state.get_source(target.name)

        if row is None or not row.get("baseline_at"):
            # Первая проба: базовая линия тихо, без уведомлений. Иначе самый
            # первый запуск свалил бы вас «изменениями», которые всегда были.
            self.state.set_fingerprints(target.name, fps)
            self.state.save_source(target.name, target.url, fields, now,
                                   fails=0, down_alerted=0,
                                   baseline_at=row and row.get("baseline_at") or now)
            self.state.add_event(target.name, "baseline",
                                 f"базовая линия: {len(fps)} записей", now)
            result.probed += 1
            return

        old_fps = self.state.get_fingerprints(target.name)
        diff = diff_records(old_fps, fps)
        try:
            old_fields = set(json.loads(row.get("fields") or "[]"))
        except ValueError:
            old_fields = set()
        new_fields = fields - old_fields
        gone_fields = old_fields - fields

        was_down = bool(row.get("down_alerted"))
        self.state.set_fingerprints(target.name, fps)
        self.state.save_source(target.name, target.url, fields, now,
                               fails=0, down_alerted=0,
                               baseline_at=row.get("baseline_at"))

        if any(diff.values()) or new_fields or gone_fields:
            parts = []
            if diff["added"] or diff["removed"] or diff["changed"]:
                parts.append(f"+{diff['added']} новых, "
                             f"{diff['changed']} изменено, "
                             f"−{diff['removed']} удалено")
            if new_fields:
                parts.append("новые поля: " + ", ".join(sorted(new_fields)))
            if gone_fields:
                parts.append("пропали поля: " + ", ".join(sorted(gone_fields)))
            msg = (f"👀 Сторож: {target.name}\n" + "\n".join(parts)
                   + f"\nВсего записей: {len(fps)}")
            self.state.add_event(target.name, "change", msg, now)
            result.changed.append(target.name)
            self._send(msg, result)

        if was_down:
            rmsg = f"✅ Сторож: {target.name} снова доступен"
            self.state.add_event(target.name, "recovered", rmsg, now)
            result.recovered.append(target.name)
            self._send(rmsg, result)

        result.probed += 1

    def _handle_failure(self, target: WatchTarget, error: str,
                        now: str, result: CycleResult):
        row = self.state.get_source(target.name)
        fails = (row["fails"] if row else 0) + 1
        down_alerted = bool(row and row["down_alerted"])
        fields = set()
        if row:
            try:
                fields = set(json.loads(row.get("fields") or "[]"))
            except ValueError:
                fields = set()
        self.state.save_source(target.name, target.url, fields, now,
                               fails=fails, down_alerted=int(down_alerted),
                               baseline_at=row and row.get("baseline_at"))
        if fails >= self.fail_threshold and not down_alerted:
            msg = (f"🚨 Сторож: {target.name} недоступен "
                   f"({fails} раз подряд): {error}")
            self.state.add_event(target.name, "down", msg, now)
            self.state.conn.execute(
                "UPDATE sources SET down_alerted=1 WHERE name=?",
                (target.name,))
            self.state.conn.commit()
            result.down.append(target.name)
            self._send(msg, result)
        else:
            # До порога — это ещё не алерт, но молчать о сбое нельзя:
            # причина видна в консоли цикла.
            result.errors.append(f"{target.name}: сбой {fails}/{self.fail_threshold}: {error}")

    def run_cycle(self, targets: list) -> CycleResult:
        result = CycleResult()
        for t in targets:
            try:
                self.probe_target(t, result)
            except Exception as e:  # noqa: BLE001 — один источник не роняет цикл
                result.errors.append(f"{t.name}: {type(e).__name__}: {e}")
        return result


# ──────────────────────────────────────────────────────────────
#  CLI
# ──────────────────────────────────────────────────────────────

def _print_summary(result: CycleResult):
    if result.changed:
        print("📢 Изменения: " + ", ".join(result.changed))
    if result.recovered:
        print("✅ Восстановились: " + ", ".join(result.recovered))
    if result.down:
        print("🚨 Недоступны: " + ", ".join(result.down))
    for e in result.errors:
        print("⚠️ " + e)
    if result.skipped:
        print("⏭ Пропущены (интервал): " + ", ".join(result.skipped))
    quiet = in_quiet_hours()
    print(f"🧿 Цикл завершён: проб {result.probed}, изменений {len(result.changed)},"
          f" уведомлений {result.notified}"
          + (" (тихие часы)" if quiet and not result.notified else ""))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Сторож: лёгкие GET-пробы между полными сборами.")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG),
                    help="путь к watch.json")
    ap.add_argument("--state", default=str(DEFAULT_STATE),
                    help="путь к watch_state.db")
    ap.add_argument("--dry-run", action="store_true",
                    help="не слать Telegram, только печатать")
    ap.add_argument("--list", action="store_true",
                    help="показать состояние источников и события и выйти")
    args = ap.parse_args(argv)

    if args.list:
        st = State(args.state)
        print("Источники сторожа:")
        for t in load_targets(Path(args.config)):
            row = st.get_source(t.name)
            if row and row.get("checked_at"):
                print(f"  {t.name}: проба {row['checked_at']}, "
                      f"сбоев подряд {row['fails']}")
            else:
                print(f"  {t.name}: ещё не пробовался")
        print("Последние события:")
        for ev in st.recent_events(10):
            print(f"  [{ev['at']}] {ev['kind']}: {ev['source']} — {ev['message']}")
        st.close()
        return 0

    targets = load_targets(Path(args.config))
    if not targets:
        print(f"Нечего смотреть: {args.config} отсутствует или в нём нет "
              "включённых источников. Скопируйте config/watch.example.json "
              "в config/watch.json и впишите адреса.")
        return 2

    watcher = Watcher(state_path=args.state, dry_run=args.dry_run)
    try:
        result = watcher.run_cycle(targets)
    finally:
        watcher.state.close()
    _print_summary(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
