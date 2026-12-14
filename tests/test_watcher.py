"""Тесты сторожа (redcat.collection.watcher).

Покрывают контракт модуля: тихая базовая линия, детект изменений без
хранения данных, отделение сбоев пробы от изменений, тихие часы.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from redcat.collection import watcher  # noqa: E402


def _target(name="demo", url="https://api.example.com/items",
            data_path=(), interval_min=0):
    return watcher.WatchTarget(name=name, url=url,
                               data_path=data_path,
                               interval_min=interval_min)


class FakeNotify:
    """Собирает отправленные сообщения вместо реального Telegram."""

    def __init__(self):
        self.sent = []

    def __call__(self, text):
        self.sent.append(text)
        return {"ok": True, "error": None}


class TestExtractionAndHashing(unittest.TestCase):
    def test_data_path_walks_into_payload(self):
        payload = {"meta": {"total": 2}, "items": [{"id": 1}, {"id": 2}]}
        recs = watcher.extract_records(payload, ("items",))
        self.assertEqual(len(recs), 2)

    def test_missing_data_path_is_probe_error_not_change(self):
        with self.assertRaises(watcher.ProbeError):
            watcher.extract_records({"other": []}, ("items",))

    def test_record_key_prefers_id(self):
        self.assertEqual(watcher.record_key({"id": 42, "x": 1}), "id=42")
        self.assertEqual(watcher.record_key({"uuid": "abc"}), "uuid=abc")

    def test_record_key_falls_back_to_hash(self):
        a = {"name": "Пейв"}
        key = watcher.record_key(a)
        self.assertTrue(key.startswith("hash:"))

    def test_diff_counts(self):
        old = {"id=1": "h1", "id=2": "h2", "id=3": "h3"}
        new = {"id=2": "h2", "id=3": "h3new", "id=4": "h4"}
        d = watcher.diff_records(old, new)
        self.assertEqual(d, {"added": 1, "removed": 1, "changed": 1})


class TestQuietHours(unittest.TestCase):
    def test_day_range(self):
        now = datetime(2026, 11, 10, 23, 30)
        self.assertTrue(watcher.in_quiet_hours(now, "23:00-08:00"))
        now = datetime(2026, 11, 10, 12, 0)
        self.assertFalse(watcher.in_quiet_hours(now, "23:00-08:00"))

    def test_overnight_range(self):
        now = datetime(2026, 11, 10, 3, 0)
        self.assertTrue(watcher.in_quiet_hours(now, "23:00-08:00"))
        now = datetime(2026, 11, 10, 9, 0)
        self.assertFalse(watcher.in_quiet_hours(now, "23:00-08:00"))

    def test_broken_spec_means_no_quiet(self):
        now = datetime(2026, 11, 10, 23, 30)
        self.assertFalse(watcher.in_quiet_hours(now, "когда-нибудь"))
        self.assertFalse(watcher.in_quiet_hours(now, ""))


class TestWatcherCycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.notify = FakeNotify()
        self.now = datetime(2026, 11, 10, 12, 0)

    def _watcher(self, quiet=None):
        env = {}
        if quiet is not None:
            env["WATCH_QUIET_HOURS"] = quiet
        patcher = mock.patch.dict("os.environ", env, clear=False)
        self.addCleanup(patcher.stop)
        patcher.start()
        w = watcher.Watcher(
            state_path=Path(self.tmp.name) / "watch_state.db",
            notify=self.notify, now=self.now)
        # Windows не даёт удалить открытый sqlite-файл — закрываем до cleanup
        self.addCleanup(w.state.close)
        return w

    def _probe(self, payload):
        return mock.patch.object(watcher, "http_get_json",
                                 return_value=payload)

    def test_first_probe_is_silent_baseline(self):
        w = self._watcher()
        with self._probe([{"id": 1, "price": 100}, {"id": 2, "price": 200}]):
            result = w.run_cycle([_target()])
        self.assertEqual(result.probed, 1)
        self.assertEqual(self.notify.sent, [])
        self.assertEqual(result.changed, [])
        events = w.state.recent_events()
        self.assertEqual(events[0]["kind"], "baseline")

    def test_unchanged_second_probe_stays_silent(self):
        payload = [{"id": 1, "price": 100}]
        w = self._watcher()
        with self._probe(payload):
            w.run_cycle([_target()])
        with self._probe(payload):
            result = w.run_cycle([_target()])
        self.assertEqual(self.notify.sent, [])
        self.assertEqual(result.changed, [])
        kinds = [e["kind"] for e in w.state.recent_events()]
        self.assertNotIn("change", kinds)

    def test_change_detected_and_notified_with_counts(self):
        w = self._watcher()
        with self._probe([{"id": 1, "price": 100}, {"id": 2, "price": 200}]):
            w.run_cycle([_target()])
        with self._probe([{"id": 1, "price": 110}, {"id": 3, "price": 300}]):
            result = w.run_cycle([_target()])
        self.assertEqual(result.changed, ["demo"])
        self.assertEqual(len(self.notify.sent), 1)
        self.assertIn("+1 новых", self.notify.sent[0])
        self.assertIn("1 изменено", self.notify.sent[0])
        self.assertIn("−1 удалено", self.notify.sent[0])

    def test_schema_drift_reported(self):
        w = self._watcher()
        with self._probe([{"id": 1, "price": 100}]):
            w.run_cycle([_target()])
        with self._probe([{"id": 1, "price": 100, "discount": 5}]):
            result = w.run_cycle([_target()])
        self.assertEqual(result.changed, ["demo"])
        self.assertIn("новые поля: discount", self.notify.sent[0])

    def test_probe_failure_is_not_a_change(self):
        w = self._watcher()
        with self._probe([{"id": 1}]):
            w.run_cycle([_target()])
        with mock.patch.object(watcher, "http_get_json",
                               side_effect=watcher.ProbeError("HTTP 503")):
            result = w.run_cycle([_target()])
        self.assertEqual(result.changed, [])
        self.assertEqual(result.down, [])          # до порога — не алерт
        self.assertEqual(len(result.errors), 1)
        row = w.state.get_source("demo")
        self.assertEqual(row["fails"], 1)

    def test_down_alert_after_threshold_and_recovery(self):
        w = self._watcher()
        with self._probe([{"id": 1}]):
            w.run_cycle([_target()])
        for expected_fails in (1, 2, 3):
            with mock.patch.object(watcher, "http_get_json",
                                   side_effect=watcher.ProbeError("timeout")):
                result = w.run_cycle([_target()])
        self.assertEqual(result.down, ["demo"])
        self.assertTrue(any("недоступен" in m for m in self.notify.sent))
        # повторные циклы сбоев НЕ дублируют алерт
        with mock.patch.object(watcher, "http_get_json",
                               side_effect=watcher.ProbeError("timeout")):
            result2 = w.run_cycle([_target()])
        self.assertEqual(result2.down, [])
        # восстановление — отдельное событие
        with self._probe([{"id": 1}]):
            result3 = w.run_cycle([_target()])
        self.assertEqual(result3.recovered, ["demo"])
        self.assertTrue(any("снова доступен" in m for m in self.notify.sent))

    def test_quiet_hours_suppress_notify_but_keep_events(self):
        # now = 12:00, интервал 11:00-13:00 его накрывает
        w = self._watcher(quiet="11:00-13:00")
        with self._probe([{"id": 1, "price": 100}]):
            w.run_cycle([_target()])
        with self._probe([{"id": 1, "price": 999}]):
            result = w.run_cycle([_target()])
        self.assertEqual(result.changed, ["demo"])
        self.assertEqual(self.notify.sent, [])     # уведомление задавлено
        kinds = [e["kind"] for e in w.state.recent_events()]
        self.assertIn("change", kinds)             # событие записано

    def test_interval_skips_too_frequent_probes(self):
        w = self._watcher()
        t = _target(interval_min=30)
        with self._probe([{"id": 1}]):
            r1 = w.run_cycle([t])
        with self._probe([{"id": 1, "price": 5}]):
            r2 = w.run_cycle([t])   # тот же момент времени — рано
        self.assertEqual(r1.probed, 1)
        self.assertEqual(r2.probed, 0)
        self.assertEqual(r2.skipped, ["demo"])

    def test_no_raw_data_in_state_db(self):
        """Главный контракт «не сохранять»: уникальная строка из payload
        не должна оказаться в базе состояния."""
        marker = "УНИКАЛЬНАЯ-СТРОКА-ПЕЙВ-77341"
        w = self._watcher()
        with self._probe([{"id": 1, "name": marker}]):
            w.run_cycle([_target()])
        raw = (Path(self.tmp.name) / "watch_state.db").read_bytes()
        self.assertNotIn(marker.encode("utf-8"), raw)

    def test_one_source_failure_does_not_stop_cycle(self):
        w = self._watcher()
        bad = _target(name="bad", url="https://example.com/bad")
        with mock.patch.object(watcher, "http_get_json",
                               side_effect=watcher.ProbeError("HTTP 500")):
            result = w.run_cycle([bad, _target(name="good")])
        # good тоже упадёт из-за side_effect — но цикл должен перебрать всех
        self.assertEqual(len(result.errors), 2)


    def test_headers_forwarded_to_probe(self):
        w = self._watcher()
        t = _target()
        t.headers = {"X-Tenant-Id": "ru-redcat"}
        with mock.patch.object(watcher, "http_get_json",
                               return_value=[{"id": 1}]) as m:
            w.run_cycle([t])
        self.assertEqual(m.call_args.kwargs.get("headers"),
                         {"X-Tenant-Id": "ru-redcat"})


class TestConfigLoading(unittest.TestCase):
    def test_missing_config_means_empty_not_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(watcher.load_targets(Path(tmp) / "nope.json"), [])

    def test_disabled_and_incomplete_entries_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "watch.json"
            p.write_text(json.dumps({"sources": [
                {"name": "a", "url": "https://x", "enabled": False},
                {"name": "b"},
                {"name": "c", "url": "https://y", "data_path": ["items"],
                 "interval_min": 15},
            ]}, ensure_ascii=False), encoding="utf-8")
            targets = watcher.load_targets(p)
        self.assertEqual([t.name for t in targets], ["c"])
        self.assertEqual(targets[0].data_path, ("items",))
        self.assertEqual(targets[0].interval_min, 15)


if __name__ == "__main__":
    unittest.main()
