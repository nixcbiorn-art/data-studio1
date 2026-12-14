"""Состояние сбора (tg_scraper_ctl): честный статус и атомарный RUN_STATE.

Дефекты, которые тут проверяются:
  • `_scraper_status_text` всегда писала «✅ завершён», когда флаг running
    сброшен — включая упавший сбор (код возврата 1) и Ctrl+C. Пользователь
    видел зелёную галочку там, где сбора не было;
  • `_save_run_state` писал через `Path.write_text` — непарная запись с
    конкурентным чтением (/run_status, монитор) обрезает файл на середине
    дампа, `_load_run_state` глотает JSONDecodeError и возвращает {}, а
    `_scraper_is_running` при пустом состоянии объявляет «сбор не идёт» и
    `/run` запускает второй сбор поверх первого. Пишем temp + os.replace,
    предыдущий файл держим в .bak и читаем его при обрыве;
  • лог прошлого запуска уничтожался флагом open(..., "w") — разбор падения
    становился невозможным сразу после следующего /run;
  • неудачная запись состояния молча проходила (except OSError: pass).
"""
import json

import pytest

from redcat.bot import tg_scraper_ctl


@pytest.fixture
def ctl(tmp_path, monkeypatch):
    """Переносит все пути модуля в tmp и глушит фоновый монитор/сеть."""
    started = {}

    def fake_monitor(proc, chat_id, token):
        started["monitor"] = True

    monkeypatch.setattr(tg_scraper_ctl, "RUN_STATE", tmp_path / "tg_run_state.json")
    monkeypatch.setattr(tg_scraper_ctl, "SCRAPER_LOG", tmp_path / "tg_run.log")
    monkeypatch.setattr(tg_scraper_ctl, "SCRAPER_SCRIPT", tmp_path / "redcat_scraper.py")
    (tmp_path / "redcat_scraper.py").write_text("# заглушка пути\n", encoding="utf-8")
    monkeypatch.setattr(tg_scraper_ctl, "_SCRAPER_PROC", None)
    monkeypatch.setattr(tg_scraper_ctl, "_scraper_monitor", fake_monitor)
    return tmp_path


class _FakePopen:
    """Замена subprocess.Popen: сеть/процессы не трогаем, только фиксируем вызов."""

    last = None

    def __init__(self, cmd, **kwargs):
        _FakePopen.last = self
        self.cmd = list(cmd)
        self.kwargs = kwargs
        self.pid = 4321
        self._returncode = None

    def poll(self):
        return self._returncode

    def wait(self):
        return 0


@pytest.fixture
def fake_popen(monkeypatch):
    _FakePopen.last = None
    monkeypatch.setattr(tg_scraper_ctl.subprocess, "Popen", _FakePopen)
    return _FakePopen


def _write_state(path: str, state: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(state, fh, ensure_ascii=False)


# ──────────────────────────────────────────────────────────────
#  Честный статус
# ──────────────────────────────────────────────────────────────
def test_status_does_not_claim_success_after_failed_run(ctl, monkeypatch):
    monkeypatch.setattr(tg_scraper_ctl, "_process_alive", lambda pid: False)
    _write_state(str(ctl / "tg_run_state.json"), {
        "running": False, "pid": 4321,
        "started_at": "2026-10-16T10:00:00",
        "finished_at": "2026-10-16T10:05:00",
        "exit_code": 1, "args": ["--only", "apartments"]})
    text = tg_scraper_ctl._scraper_status_text()
    assert "✅ завершён" not in text, text
    assert "упал" in text and "1" in text


def test_status_marks_ctrl_c_as_interrupted(ctl, monkeypatch):
    monkeypatch.setattr(tg_scraper_ctl, "_process_alive", lambda pid: False)
    _write_state(str(ctl / "tg_run_state.json"), {
        "running": False, "pid": 4321, "exit_code": 3221225786})
    text = tg_scraper_ctl._scraper_status_text()
    assert "✅ завершён" not in text, text
    assert "прерван" in text


def test_status_reports_lost_process_as_unknown(ctl, monkeypatch):
    # флаг running остался, а процесс с таким PID уже мёртв (бот перезапускался)
    monkeypatch.setattr(tg_scraper_ctl, "_process_alive", lambda pid: False)
    _write_state(str(ctl / "tg_run_state.json"), {
        "running": True, "pid": 4321, "started_at": "2026-10-16T10:00:00",
        "exit_code": None})
    text = tg_scraper_ctl._scraper_status_text()
    assert "⏳ идёт" not in text, text
    assert "✅ завершён" not in text, text
    assert "неизвест" in text


def test_status_still_says_done_for_clean_exit(ctl, monkeypatch):
    monkeypatch.setattr(tg_scraper_ctl, "_process_alive", lambda pid: False)
    _write_state(str(ctl / "tg_run_state.json"), {
        "running": False, "pid": 4321, "exit_code": 0})
    text = tg_scraper_ctl._scraper_status_text()
    assert "✅ завершён" in text


def test_status_uses_live_process_object_even_if_flag_stale(ctl, fake_popen,
                                                            monkeypatch):
    # сбор жив в этом процессе, а флаг в файле потерян при обрыве записи
    proc = fake_popen(["python", "-m", "x"])
    monkeypatch.setattr(tg_scraper_ctl, "_SCRAPER_PROC", proc)
    _write_state(str(ctl / "tg_run_state.json"), {"running": False})
    assert tg_scraper_ctl._scraper_is_running() is True
    assert "⏳ идёт" in tg_scraper_ctl._scraper_status_text()


# ──────────────────────────────────────────────────────────────
#  Атомарность состояния
# ──────────────────────────────────────────────────────────────
def test_torn_state_read_from_backup_and_blocks_second_run(ctl, monkeypatch,
                                                           fake_popen):
    state = ctl / "tg_run_state.json"
    monkeypatch.setattr(tg_scraper_ctl, "_process_alive", lambda pid: True)
    assert tg_scraper_ctl._save_run_state(
        {"running": True, "pid": 4321, "args": ["--only", "apartments"]}) is True
    assert tg_scraper_ctl._save_run_state(
        {"running": True, "pid": 4321, "args": ["--only", "apartments"],
         "started_at": "2026-10-16T10:00:00"}) is True
    # обрыв между temp и os.replace: основной файл усечён на середине дампа
    state.write_text('{"running": true, "pi', encoding="utf-8")
    assert tg_scraper_ctl._load_run_state().get("running") is True
    assert tg_scraper_ctl._scraper_is_running() is True
    # и второй сбор поверх живого не запускается
    ok, text = tg_scraper_ctl._scraper_start("777", "TOKEN", ["--only", "jc"])
    assert ok is False
    assert "уже идёт" in text
    assert fake_popen.last is None, "Popen вызван при живом сборе"


def test_no_leftover_temp_files_after_save(ctl):
    assert tg_scraper_ctl._save_run_state({"running": True, "pid": 1}) is True
    assert tg_scraper_ctl._save_run_state({"running": False, "pid": 1}) is True
    leftovers = sorted(p.name for p in ctl.iterdir()
                       if p.name.endswith(".tmp")
                       or p.name.startswith(".tg_run_state"))
    assert leftovers == [], leftovers


def test_unwritable_state_returns_false_not_silent(ctl, monkeypatch):
    blocker = ctl / "blocker.txt"
    blocker.write_text("x", encoding="utf-8")
    # путь внутрь обычного файла — любая запись падает OSError
    monkeypatch.setattr(tg_scraper_ctl, "RUN_STATE",
                        blocker / "tg_run_state.json")
    assert tg_scraper_ctl._save_run_state({"running": True}) is False


# ──────────────────────────────────────────────────────────────
#  Лог прошлого запуска и сигнал о несохранённом состоянии
# ──────────────────────────────────────────────────────────────
def test_start_keeps_previous_run_log(ctl, fake_popen):
    log = ctl / "tg_run.log"
    log.write_text("Прошлый запуск: строки разбора падения\n", encoding="utf-8")
    ok, text = tg_scraper_ctl._scraper_start("777", "TOKEN",
                                             ["--only", "apartments"])
    assert ok is True, text
    # файл, открытый на запись, ещё жив (в него пишет потомок) — читаем через
    # flush-нутые данные
    for fh in (v for v in fake_popen.last.kwargs.values()
               if hasattr(v, "flush")):
        fh.flush()
    body = log.read_text(encoding="utf-8", errors="replace")
    assert "Прошлый запуск" in body, "лог предыдущего запуска затёрт"
    assert "apartments" in body
    fake_popen.last.kwargs["stdout"].close()   # освобождаем handle до teardown


def test_start_warns_when_state_not_saved(ctl, fake_popen, monkeypatch):
    blocker = ctl / "blocker.txt"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(tg_scraper_ctl, "RUN_STATE",
                        blocker / "tg_run_state.json")
    ok, text = tg_scraper_ctl._scraper_start("777", "TOKEN", ["--only", "jc"])
    assert ok is True
    assert "не сохран" in text.lower(), text
