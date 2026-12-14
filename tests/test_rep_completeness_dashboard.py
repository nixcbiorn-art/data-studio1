"""Ревизия дашборда заполненности: пустые/частичные данные не должны ронять
рендер и не должны выглядеть как «всё чисто».

Первый тест — реальный temp-SQLite: таблица есть, строк нет.
"""
import sqlite3

import pytest

from redcat.quality import completeness
from redcat.reporting import completeness_dashboard


def _make_db(path):
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE apartments ("
                     "id INTEGER PRIMARY KEY, name TEXT, price REAL)")
        conn.commit()
    finally:
        conn.close()


def test_render_empty_table_does_not_crash(tmp_path, monkeypatch):
    """Пустая таблица: overall.pct is None — сводка не должна падать."""
    db = tmp_path / "redcat_data.db"
    _make_db(db)
    monkeypatch.setattr(completeness, "DATA_DB", db)

    data = completeness_dashboard.collect_tables(["apartments"])
    assert data, "collect_tables должен вернуть пустую таблицу"
    assert data[0]["overall"]["pct"] is None
    assert data[0]["records_total"] == 0

    out = tmp_path / "completeness.html"
    # до фикса здесь был TypeError: unsupported format string
    # passed to NoneType.__format__ (f"{ov:.1f}%")
    completeness_dashboard.render(data, out)

    text = out.read_text(encoding="utf-8")
    assert "<table" in text  # сводная таблица всё-таки отрендерена


def _empty_table_data():
    """Ровно та структура, которую collect_tables отдаёт для пустой таблицы:
    fields с fill_rate=0 (строки есть в схеме, данных — нет), records=[],
    overall.pct=None."""
    return [{
        "table": "apartments",
        "title": "Квартиры",
        "overall": {"pct": None, "fields": 0, "excluded": 3},
        "fields": [
            {"field": "name", "label": "Название", "kind": "required",
             "fill_rate": 0},
            {"field": "price", "label": "Цена", "kind": "numeric",
             "fill_rate": 0},
        ],
        "records": [],
        "records_total": 0,
        "group_field": None,
        "groups": [],
    }]


def test_empty_table_pill_names_reason(tmp_path):
    """Зелёная пилюля «все записи ≥ 80%» для таблицы без единой записи —
    это ложное «всё чисто». Дашборд обязан назвать причину."""
    out = tmp_path / "completeness.html"
    completeness_dashboard.render(_empty_table_data(), out)
    text = out.read_text(encoding="utf-8")
    assert "все записи ≥ 80%" not in text
    assert "нет записей" in text.lower()


def test_records_block_names_reason_for_empty_table(tmp_path):
    """Блок «Записи ниже порога» не должен молчать: пустота без причины
    читается как «проблем нет»."""
    out = tmp_path / "completeness.html"
    completeness_dashboard.render(_empty_table_data(), out)
    text = out.read_text(encoding="utf-8")
    assert "Записи ниже порога" in text
    assert "таблица пуста" in text


def test_total_below_kpi_not_green_when_no_records(tmp_path):
    """KPI «Записей ниже порога» на нулевом объёме — прочерк с причиной,
    а не зелёный ноль."""
    out = tmp_path / "completeness.html"
    completeness_dashboard.render(_empty_table_data(), out)
    text = out.read_text(encoding="utf-8")
    assert '<div class="kpi ok"><div class="kl">Записей ниже 80%' \
           '</div><div class="kv">0</div></div>' not in text
    assert '<div class="kl">Записей ниже 80%</div><div class="kv">—</div>' in text


def test_render_without_any_data_names_reason(tmp_path):
    """Пустой отчёт обязан называть причину и быть валидным UTF-8 HTML —
    голый «нет данных» без charset читается браузером как каша."""
    out = tmp_path / "completeness.html"
    completeness_dashboard.render([], out)
    text = out.read_text(encoding="utf-8")
    assert 'charset="utf-8"' in text.lower().replace(" ", "")
    assert "потому что" in text


def _grouped_table(n_groups: int) -> list:
    """Таблица с n групп по полю housing_complex_name."""
    return [{
        "table": "apartments",
        "title": "Квартиры",
        "overall": {"pct": 70.0, "fields": 1, "excluded": 0},
        "fields": [{"field": "price", "label": "Цена", "kind": "numeric",
                    "fill_rate": 60.0}],
        "records": [{"id": 1, "name": "лот", "pct": 55.0,
                     "missing": [], "missing_labels": ["Цена"]}],
        "records_total": 1,
        "group_field": "housing_complex_name",
        "groups": [
            {"group": f"ЖК {i}", "records": 5, "avg_pct": 40.0 + i,
             "below_80": 2, "worst_fields": ["price"],
             "worst_fields_labels": ["Цена"]}
            for i in range(n_groups)
        ],
    }]


def test_groups_bar_tail_counts_groups_not_fields(tmp_path):
    """30 групп: полосок 25, подпись обрезки обязана говорить «групп»,
    а не «полей» — иначе дашборд вводит в заблуждение."""
    out = tmp_path / "completeness.html"
    completeness_dashboard.render(_grouped_table(30), out)
    text = out.read_text(encoding="utf-8")
    assert "и ещё 5 групп" in text
    assert "ещё 5 полей" not in text


def test_groups_bars_do_not_silently_drop_beyond_40(tmp_path):
    """60 групп: до фикса в полоски попадало только ordered[:40], и
    подпись «ещё 15» молча теряла 20 групп из вида."""
    out = tmp_path / "completeness.html"
    completeness_dashboard.render(_grouped_table(60), out)
    text = out.read_text(encoding="utf-8")
    assert "и ещё 35 групп" in text

