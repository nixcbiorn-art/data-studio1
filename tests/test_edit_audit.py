"""Ревизия локальных правок: что из них уже не на что накладывать.

Правки живут в studio.db отдельным слоем и накладываются на данные при чтении.
После пересбора часть id исчезает из источников (запись продали/сняли), а часть
полей меняет имя вместе со схемой. Такие правки не видны в выдаче — они просто
никуда не ложатся, — но продолжают уходить в выгрузку «списка правок», которую
пользователь передаёт тому, кто редактирует первоисточник. В итоге в списке
лежат пожелания к записей, которых больше нет.

Модуль `redcat.data.edit_audit` отвечает честно и поимённо: три причины
(нет таблицы / нет записи / нет поля) и сколько правок здоровых.
"""
import json
import sqlite3

import pytest

from redcat.data import edit_audit
from redcat.data import studio_store as store


TABLES_SQL = """
CREATE TABLE apartments (id INTEGER PRIMARY KEY, name TEXT, price TEXT);
CREATE TABLE offices (id INTEGER PRIMARY KEY, name TEXT);
INSERT INTO apartments (id, name, price) VALUES (1, 'А101', '100'), (2, 'А102', '200');
INSERT INTO offices (id, name) VALUES (7, 'О1');
"""


@pytest.fixture()
def studio(tmp_path):
    p = tmp_path / "studio.db"
    store.init(p)
    return p


@pytest.fixture()
def data_db(tmp_path):
    p = tmp_path / "redcat_data.db"
    conn = sqlite3.connect(p)
    conn.executescript(TABLES_SQL)
    conn.commit()
    conn.close()
    return p


def _audit(studio, data_db, specs=None):
    return edit_audit.audit_edits(str(studio), str(data_db), specs=specs)


def test_live_edits_are_counted_ok(studio, data_db):
    store.set_edit(studio, "apartments", 1, "price", "99")
    res = _audit(studio, data_db)
    assert res["total"] == 1
    assert res["ok"] == 1, res
    assert res["problems"] == []


def test_edit_to_deleted_record_is_reported(studio, data_db):
    store.set_edit(studio, "apartments", 999, "price", "99", note="снос")
    store.set_edit(studio, "apartments", 999, "name", "Новое имя")
    res = _audit(studio, data_db)
    bad = [p for p in res["problems"] if p["kind"] == "no_record"]
    assert len(bad) == 1, "правки по одной исчезнувшей записи — это одна проблема"
    assert bad[0]["record_id"] == "999"
    assert sorted(bad[0]["fields"]) == ["name", "price"]
    assert res["ok"] == 0


def test_source_without_table_is_not_blamed_per_record(studio, data_db):
    """Таблица целиком пропала после пересбора — причина «нет таблицы»,
    а не «все записи удалены» по отдельности."""
    store.set_edit(studio, "garage", 5, "price", "1")
    store.set_edit(studio, "garage", 6, "price", "2")
    res = _audit(studio, data_db)
    kinds = {p["kind"] for p in res["problems"]}
    assert kinds == {"no_table"}
    assert res["problems"][0]["count"] == 2


def test_renamed_column_shows_as_dead_field(studio, data_db):
    store.set_edit(studio, "apartments", 1, "name", "переименовали")
    res = _audit(studio, data_db, specs={})
    assert res["ok"] == 1
    # та же правка против схемы, где name стал title
    res2 = _audit(studio, data_db, specs={"apartments": {"id_field": "id",
                                                          "columns": ["id", "title", "price"]}})
    bad = [p for p in res2["problems"] if p["kind"] == "no_field"]
    assert bad and bad[0]["field"] == "name", res2


def test_summary_counts_do_not_double_count(studio, data_db):
    """Одна правка не может быть засчитана и здоровой, и проблемной."""
    store.set_edit(studio, "apartments", 1, "price", "100")       # живо
    store.set_edit(studio, "apartments", 777, "price", "100")     # записи нет
    res = _audit(studio, data_db)
    assert res["total"] == 2
    assert res["ok"] + res["problem_edits"] == res["total"], res


def test_missing_data_file_is_named_not_silenced(tmp_path, studio):
    res = edit_audit.audit_edits(str(studio), str(tmp_path / "нет.db"))
    assert res["reason"], "пустой результат обязан назвать причину"
    assert res["problems"] == [] and res["total"] == 0


def test_report_text_is_human_readable(studio, data_db):
    store.set_edit(studio, "apartments", 999, "price", "99")
    text = edit_audit.format_report(_audit(studio, data_db))
    assert "999" in text and "нет такой записи" in text
    assert "Здоровых правок" in text


def test_json_is_dumpable(studio, data_db):
    store.set_edit(studio, "apartments", 999, "price", "99")
    json.dumps(_audit(studio, data_db), ensure_ascii=False)


# ──────────────────────────────────────────────────────────────
#  CLI: python -m redcat.tools.audit_edits
# ──────────────────────────────────────────────────────────────
def test_cli_reports_and_exits_nonzero_on_problems(studio, data_db, capsys):
    from redcat.tools.audit_edits import main
    store.set_edit(studio, "apartments", 999, "price", "99")
    code = main(["--studio", str(studio), "--db", str(data_db)])
    out = capsys.readouterr().out
    assert code == 1, "есть проблемные правки — код возврата это показывает"
    assert "нет такой записи" in out


def test_cli_clean_run_exits_zero(studio, data_db, capsys):
    from redcat.tools.audit_edits import main
    store.set_edit(studio, "apartments", 1, "price", "99")
    assert main(["--studio", str(studio), "--db", str(data_db)]) == 0


def test_cli_json_is_machine_readable(studio, data_db, capsys):
    import json as _json
    from redcat.tools.audit_edits import main
    store.set_edit(studio, "garage", 5, "price", "1")
    assert main(["--studio", str(studio), "--db", str(data_db), "--json"]) == 1
    payload = _json.loads(capsys.readouterr().out)
    assert payload["problems"][0]["kind"] == "no_table"


def test_cli_csv_lists_the_problems(studio, data_db, tmp_path, capsys):
    from redcat.tools.audit_edits import main
    store.set_edit(studio, "apartments", 999, "price", "99")
    target = tmp_path / "problems.csv"
    main(["--studio", str(studio), "--db", str(data_db), "--csv", str(target)])
    text = target.read_text(encoding="utf-8-sig")
    assert "999" in text and "нет такой записи" in text


def test_cli_names_the_reason_when_files_are_missing(tmp_path, capsys):
    from redcat.tools.audit_edits import main
    code = main(["--studio", str(tmp_path / "нет.db"),
                 "--db", str(tmp_path / "тоже_нет.db")])
    out = capsys.readouterr().out
    assert code == 2, "не удалось выполнить ревизию — отдельный код возврата"
    assert "не найден" in out
