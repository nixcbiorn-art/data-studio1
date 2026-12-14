"""spec_autogen — эмпирическая часть автогенератора, офлайн.

Fetcher'ы фиктивные: подставные страницы эмулируют API с offset-пагинацией,
API без пагинации (вторая страница identical), узкое окно (total ≫ страницы).
Сеть не нужна и не допускается — модуль сам наружу не ходит.
"""
from urllib.parse import parse_qs, urlsplit

from redcat.sources import spec_autogen


def _records(n=40):
    return [{"id": i, "name": f"квартира {i}", "price_rub": 6_000_000 + i,
             "total_area": 40.0 + i, "rooms_count": 2} for i in range(1, n + 1)]


def _spec_url():
    return "https://api.dev.example/v1/flats"


def _base_spec():
    first = {"data": _records(40)[:5], "meta": {"total": 40}}
    return spec_autogen.suggest_spec(_spec_url(), first, key="t", title="T")


# ──────────────────────────────────────────────────────────────
def _offset_api(records, default_limit=5):
    """API, который слушает только limit/offset и игнорирует page[size]-стиль."""
    def fetcher(url):
        q = parse_qs(urlsplit(url).query)
        off = int(q.get("offset", ["0"])[0])
        lim = int(q.get("limit", [str(default_limit)])[0])
        return {"content": {"data": records[off:off + lim],
                            "meta": {"total": len(records)}},
                "status": 200}
    return fetcher


def _flat_api(records):
    """API без пагинации: на любой запрос — один и тот же полный список."""
    def fetcher(url):
        return {"content": {"data": records, "meta": {"total": len(records)}},
                "status": 200}
    return fetcher


def test_detect_pagination_prefers_working_offset_over_jsonapi():
    notes: list = []
    res = spec_autogen.detect_pagination(_offset_api(_records()),
                                         _spec_url(), _base_spec(), notes)
    assert res["paginated"] is True
    assert res["style"] == "offset"
    # jsonapi проверен и отсеян: страница 2 не сдвинулась
    checked = {c["style"]: c for c in res["checked"]}
    assert "jsonapi" in checked
    assert not checked["jsonapi"]["shifted"]
    assert checked["offset"]["shifted"]


def test_no_pagination_when_page2_equals_page1():
    notes: list = []
    res = spec_autogen.detect_pagination(_flat_api(_records(10)),
                                         _spec_url(), _base_spec(), notes)
    assert res["paginated"] is False
    assert any("пагинации нет" in n["text"] for n in notes)


def test_narrow_window_warning():
    notes: list = []
    flagged = spec_autogen.flag_narrow_window(5000, 30, {"split_param": ""},
                                              notes)
    assert flagged
    assert any("окно пагинации узкое" in n["text"] for n in notes)
    # при заданном split_param окно уже не проблема — не предупреждаем
    notes2: list = []
    assert not spec_autogen.flag_narrow_window(
        5000, 30, {"split_param": "complex_id"}, notes2)
    assert not notes2


def test_derived_dropped_when_formula_does_not_compute():
    # цена текстом «от 5 млн» — price / area не считается ни в одной строке,
    # колонка должна отвалить (ровно дефект fsk/price_per_sqm)
    flats = [{"price": "от 5 млн", "area": 42.1, "id": 1}] * 5
    notes: list = []
    kept = spec_autogen.verify_derived({"price_per_sqm": "price / area"},
                                       flats, notes)
    assert kept == {}
    # а на числовой цене остаётся
    good = [{"price": 5_000_000, "area": 42.1, "id": 1}] * 5
    notes2: list = []
    kept2 = spec_autogen.verify_derived({"price_per_sqm": "price / area"},
                                        good, notes2)
    assert kept2 == {"price_per_sqm": "price / area"}


def test_verify_id_field_catches_non_unique():
    records = [{"id": 1}, {"id": 1}, {"id": 2}]
    notes: list = []
    assert not spec_autogen.verify_id_field(records, {"id_field": "id"}, notes)
    assert any("НЕ уникален" in n["text"] for n in notes)
    notes2: list = []
    assert spec_autogen.verify_id_field([{"id": 1}, {"id": 2}],
                                        {"id_field": "id"}, notes2)


def test_categories_of_flags_semantic_fields():
    cats = spec_autogen.categories_of(_records(3))
    assert cats.get("price_rub") == "price"
    assert cats.get("total_area") == "area"
    assert cats.get("id") == "id"


def test_build_spec_confidence_in_unit_interval():
    recs = _records(12)
    first = {"data": recs[:5], "meta": {"total": 12}}
    built = spec_autogen.build_spec(_spec_url(), first, key="t", title="T",
                                    fetcher=_offset_api(recs))
    report = built["report"]
    assert 0.0 <= report["confidence"] <= 1.0
    assert report["records_count"] == 5
    assert "price" in report["categories"]
    # offset-стиль подобран эмпирически и записан в спек
    assert built["spec"].get("page_number_param") == "offset"
