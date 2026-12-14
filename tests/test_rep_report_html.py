"""Ревизия report_html: столбчатые графики и блок аномалий.

1) _bar_chart обязан относиться к None как к «данных нет», а не как к нулю:
   сам модуль это задокументировал для _line_chart («старый запуск не должен
   врать о падении до нуля»), но бары молча рисовали нулевые столбцы.
2) anomaly_summary=None (проверка не выполнена) не имеет права выглядеть
   как зелёное «аномалий не обнаружено — данные выглядят согласованно».
"""
from redcat.reporting import report_html


def _bar(title="Новые лоты за запуск", labels=None, values=None):
    return report_html._bar_chart(
        title, labels or ["01.10", "02.10", "03.10"],
        values if values is not None else [None, 5, 0], unit="шт.")


def test_barchart_none_is_not_drawn_as_zero_bar():
    html = _bar()
    # значений два (5 и 0) — столбцов тоже два; None не превращается в 0
    assert html.count("<rect") == 2
    assert "5 шт" in html.replace("\u202f", " ")
    # подпись-тултип есть только на реальных значениях
    assert html.count("<title>") == 2


def test_barchart_real_zero_is_still_drawn():
    html = _bar(values=[0, 7])
    assert html.count("<rect") == 2   # ноль — это настоящее значение


def test_barchart_all_none_names_lack_of_data():
    html = _bar(values=[None, None, None])
    assert "<rect" not in html
    assert "Недостаточно данных" in html


def _history():
    return [
        {"run_id": 1, "started_at": "2026-10-14T10:00:00",
         "apartments_count": 10, "hc_count": 2, "price_median": 5_000_000,
         "price_per_sqm_median": 150_000, "changes_total": 3,
         "coverage_pct": 99.0, "duration_sec": 60},
        {"run_id": 2, "started_at": "2026-10-15T10:00:00",
         "apartments_count": 12, "hc_count": 2, "price_median": 5_100_000,
         "price_per_sqm_median": 152_000, "changes_total": 4,
         "coverage_pct": 98.0, "duration_sec": 55},
    ]


def test_missing_anomaly_summary_names_reason(tmp_path):
    out = tmp_path / "dash.html"
    report_html.build_dashboard(_history(), out, [], None)
    text = out.read_text(encoding="utf-8")
    assert "выглядят согласованно" not in text
    assert "проверка аномалий не выполнена" in text


def test_missing_anomaly_summary_kpi_not_clean_zero(tmp_path):
    out = tmp_path / "dash.html"
    report_html.build_dashboard(_history(), out, [], None)
    text = out.read_text(encoding="utf-8")
    assert '<span class="kl">Аномалий найдено</span><span class="kv">0</span>' \
           not in text
    assert '<span class="kl">Аномалий найдено</span><span class="kv">—</span>' \
           in text


def test_computed_zero_anomalies_still_reports_clean(tmp_path):
    """Поведение не ломается: реальный результат проверки с нулём аномалий
    так и остаётся «не обнаружено»."""
    out = tmp_path / "dash.html"
    summary = {"total": 0, "counts": {}, "items": []}
    report_html.build_dashboard(_history(), out, [], summary)
    text = out.read_text(encoding="utf-8")
    assert "Аномалий не обнаружено" in text
    assert '<span class="kl">Аномалий найдено</span><span class="kv">0</span>' \
           in text
