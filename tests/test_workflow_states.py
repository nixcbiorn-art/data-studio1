"""Рабочий процесс записей: частичное обновление, доска, просрочка по дате."""
from __future__ import annotations

import pytest

from redcat.data import studio_store as store
from redcat.data import workflow as wf


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "studio.db"
    store.init(path)
    return path


def test_normalize_due_accepts_iso_and_strips_time():
    assert wf.normalize_due("2026-10-20") == "2026-10-20"
    assert wf.normalize_due("2026-10-20T18:30:00") == "2026-10-20"
    assert wf.normalize_due("") is None
    assert wf.normalize_due(None) is None


def test_normalize_due_names_bad_value():
    with pytest.raises(ValueError, match="ГГГГ-ММ-ДД"):
        wf.normalize_due("завтра")
    with pytest.raises(ValueError, match="ГГГГ-ММ-ДД"):
        wf.normalize_due("2026-13-45")


def test_set_state_is_partial(db):
    wf.set_state(db, "apartments", "1", status="в работе", assignee="Оля")
    second = wf.set_state(db, "apartments", "1", due="2026-11-01")
    assert second["assignee"] == "Оля"      # не стёрлось
    assert second["status"] == "в работе"   # не стёрлось
    assert second["due"] == "2026-11-01"


def test_first_state_gets_default_status(db):
    row = wf.set_state(db, "apartments", "7", assignee="Пётр")
    assert row["status"] == wf.DEFAULT_STATUSES[0]


def test_empty_string_clears_field(db):
    wf.set_state(db, "apartments", "9", assignee="Оля", due="2026-11-01")
    cleared = wf.set_state(db, "apartments", "9", assignee="", due="")
    assert cleared["assignee"] == ""
    assert cleared["due"] is None


def test_states_for_returns_only_known(db):
    wf.set_state(db, "apartments", "1", status="на проверке")
    got = wf.states_for(db, "apartments", ["1", "2"])
    assert got["1"]["status"] == "на проверке"
    assert "2" not in got


def test_board_counts_overdue_and_no_due(db):
    wf.set_state(db, "apartments", "1", status="в работе", due="2020-01-01")
    wf.set_state(db, "apartments", "2", status="готова", due="2020-01-01")
    wf.set_state(db, "apartments", "3", status="в работе")
    board = wf.board(db, "apartments", today="2026-10-18")
    assert board["total"] == 3
    # «готова» не просрочка, даже если дата прошла
    assert [r["record_id"] for r in board["overdue"]] == ["1"]
    assert board["no_due"] == 1
    stats = {s["status"]: s["count"] for s in board["statuses"]}
    assert stats["в работе"] == 2 and stats["готова"] == 1


def test_board_keeps_custom_statuses(db):
    wf.set_state(db, "apartments", "1", status="у подрядчика")
    board = wf.board(db)
    assert "у подрядчика" in [s["status"] for s in board["statuses"]]
    assert wf.statuses_present(db) == list(wf.DEFAULT_STATUSES) + ["у подрядчика"]


def test_forget_removes_only_that_record(db):
    wf.set_state(db, "apartments", "1", status="в работе")
    wf.set_state(db, "apartments", "2", status="в работе")
    assert wf.forget(db, "apartments", "1") == 1
    assert wf.get_state(db, "apartments", "1") is None
    assert wf.get_state(db, "apartments", "2") is not None


def test_list_states_orders_by_due(db):
    wf.set_state(db, "a", "1", due="2026-12-31")
    wf.set_state(db, "a", "2", due="2026-11-01")
    wf.set_state(db, "a", "3")
    ids = [r["record_id"] for r in wf.list_states(db, "a")]
    assert ids[:2] == ["2", "1"]   # сроки вперёд, без срока — в конце
