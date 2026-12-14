"""diagnose: инициализация error на XML-ветке + проверка отслеживаемых полей.

(a) Ландмина: на XML-ветке локальная `error` никогда не присваивается, а
    если парсер вернул None — UnboundLocalError роняет диагностику.
(b) Опечатка в имени поля track_fields/numeric_fields раньше молча убивала
    отслеживание изменений навсегда — дешёвый офлайн-хелпер обязан это
    ловить по уже замапленным строкам.
"""
from types import SimpleNamespace

import pytest

from redcat.collection import diagnose
from redcat.sources import registry as src


# ── (b) чистый хелпер, без сети ──────────────────────────────
def test_missing_tracked_fields_lists_unknown():
    spec = SimpleNamespace(track_fields=["price", "typo"],
                           numeric_fields=["area"])
    rows = [{"price": 1, "area": 2}]
    assert diagnose.missing_tracked_fields(rows, spec) == ["typo"]


def test_missing_tracked_fields_good_spec_empty():
    spec = SimpleNamespace(track_fields=["a"], numeric_fields=["b"])
    assert diagnose.missing_tracked_fields([{"a": 1, "b": 2}], spec) == []


def test_missing_tracked_fields_ignores_empty_spec():
    spec = SimpleNamespace(track_fields=[], numeric_fields=[])
    assert diagnose.missing_tracked_fields([{"a": 1}], spec) == []


def test_missing_tracked_fields_handles_non_dict_rows():
    spec = SimpleNamespace(track_fields=["x"], numeric_fields=[])
    assert diagnose.missing_tracked_fields([{"x": 1}, None, 5], spec) == []


# ── (a) XML-ветка не падает с UnboundLocalError ──────────────
def _xml_spec():
    return SimpleNamespace(
        key="feed", title="Фид", url="https://x/feed",
        resolved_url=lambda params: "https://x/feed",
        headers={}, format="xml", page_size_param="", page_number_param="",
        data_path=("item",), total_path=(), next_link_path=(),
        id_field="id", name_field="name", track_fields=[], numeric_fields=[],
        split_param=None, max_records=None, pagination_strategy="")


def test_xml_branch_no_unbound_local_error(monkeypatch):
    # _get_raw успешен, но parse_payload возвращает None → data is None
    monkeypatch.setattr(diagnose, "_get_raw",
                        lambda *a, **k: (b"<xml/>", 200, 5, None))
    monkeypatch.setattr(src, "parse_payload", lambda raw, spec: None)
    monkeypatch.setattr(src, "mask_url_secrets", lambda u: str(u))
    rep = diagnose.diagnose_source(_xml_spec(), session=None, params={})
    assert rep.problems, "ветка data is None должна быть помечена проблемой"
    assert any(l["level"] == diagnose.BAD for l in rep.lines)


def test_xml_branch_records_error_text(monkeypatch):
    monkeypatch.setattr(diagnose, "_get_raw",
                        lambda *a, **k: (b"<xml/>", 200, 5, None))
    monkeypatch.setattr(src, "parse_payload", lambda raw, spec: None)
    monkeypatch.setattr(src, "mask_url_secrets", lambda u: str(u))
    # не должно бросать UnboundLocalError
    try:
        diagnose.diagnose_source(_xml_spec(), session=None, params={})
    except UnboundLocalError as e:  # pragma: no cover - красный до фикса
        pytest.fail(f"UnboundLocalError в XML-ветке: {e}")
