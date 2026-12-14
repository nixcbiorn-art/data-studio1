"""Регрессии сверки ЖК (дефект п.5 из ревью).

reconcile() падал ZeroDivisionError, когда справочник непустой, но ни у
одной его записи нет валидного id: guard смотрел `not directory` вместо
`not dir_ids`, и расчёт покрытия делил на пустое множество id.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.quality import hc_crosscheck as hc


def test_reconcile_directory_without_ids_does_not_crash():
    # кейс из ревью: idCard=None у единственной записи справочника
    res = hc.reconcile([{"hcId": 1}], [{"idCard": None}])
    assert res["summary"]["hc_in_directory"] == 0
    # ранний выход с предупреждением — падения на делении нет
    assert any(c["level"] == hc.WARNING for c in res["checks"])


def test_reconcile_directory_all_ids_null_with_real_fk():
    # квартиры привязаны к ЖК, справочник есть, но id нигде не собрался
    apartments = [{"housing_complex_id": 5, "price": "100"}]
    directory = [{"idCard": None, "name": "Какой-то ЖК"}]
    res = hc.reconcile(apartments, directory)
    assert res["summary"]["apartments"] == 1
    assert res["summary"]["hc_in_directory"] == 0
    assert any("id" in (c["text"] + c.get("detail", "")).lower()
               for c in res["checks"])


def test_reconcile_empty_directory_still_ok():
    res = hc.reconcile([{"housing_complex_id": 5}], [])
    assert res["summary"]["hc_in_directory"] == 0


def test_reconcile_normal_path_computes_coverage():
    apartments = [
        {"housing_complex_id": 5, "price": "100"},
        {"housing_complex_id": 7, "price": "200"},
    ]
    directory = [{"id": 5, "name": "Пять"}, {"id": 7, "name": "Семь"}]
    res = hc.reconcile(apartments, directory)
    assert res["summary"]["hc_in_directory"] == 2
    assert res["summary"]["coverage_pct"] == 100.0
