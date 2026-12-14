"""Маскировка токенов, вшитых в путь URL (P0 «секреты в логах»).

Внешние API (JCat, Profitbase) носят ключ прямо в пути, и такие URL
уходят в redcat_scraper.log, журнал API и консоль. Функция работает
только с текстом для печати: запросы идут по оригинальному URL — это
тоже зафиксировано ниже, чтобы маскировку случайно не подсунули в сетевой
слой.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from redcat.sources.reg_core import mask_url_secrets

TOKEN = "6878e75f5a0cd24381f46b0e1c"
PROFITBASE = ("https://pb16259.profitbase.ru/export/profitbase_xml/"
              "6545b1f4a2b14c0d9e7f3a5c1d2b4e6f?scheme=https")


def test_hex_token_segment_is_masked():
    out = mask_url_secrets(f"https://api.jcat.ru/v1/{TOKEN}/catalog")
    assert TOKEN not in out
    assert "…" in out
    # начало остается читаемым — иначе журнал бесполезен
    assert TOKEN[:6] in out


def test_profitbase_url_masked_but_host_kept():
    out = mask_url_secrets(PROFITBASE)
    assert "6545b1f4a2b14c0d9e7f3a5c1d2b4e6f" not in out
    assert out.startswith("https://pb16259.profitbase.ru/export/")
    assert "scheme=https" in out          # query не трогаем


def test_plain_urls_unchanged():
    for url in ("https://samolet.ru/backend/api/v3/flats/?free=1",
                "https://example.com/a/77000000/b",     # чисто числовой id
                "https://example.com/short/ab12"):
        assert mask_url_secrets(url) == url


def test_query_and_host_never_masked():
    # маскировка работает по сегментам пути; хост и query остаются —
    # иначе нельзя отличить один источник от другого в журнале
    url = "https://api.example.com/v3/realms/77000000/status"
    assert mask_url_secrets(url) == url


def test_non_text_input_passes_through():
    assert mask_url_secrets(None) is None
    assert mask_url_secrets(42) == 42
    assert mask_url_secrets("нет слэшей тут") == "нет слэшей тут"


def test_masking_is_display_only():
    """Маскировка — только для печати, сетевой вызов получает оригинал URL.

    Если mask_url_secrets случайно попадёт в аргумент запроса, сбор
    перестанет работать молча и очень глупо (обрезанный токен). Проверяем
    конкретно это: маскированный текст не должен быть аргументом fetch/get.
    """
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "redcat"
    call_it = re.compile(
        r"(?:fetch_raw|fetch_json|public_get|\.get|\.request|"
        r"session\.\w+|urlopen)\s*\(\s*[^,)]*mask_url_secrets")
    offenders = []
    for py in sorted(root.rglob("*.py")):
        text = py.read_text(encoding="utf-8", errors="ignore")
        for m in call_it.finditer(text):
            line = text[:m.start()].count("\n") + 1
            offenders.append(f"{py.name}:{line}: {m.group(0)[:60]}")
    assert not offenders, "маскировка попала в сетевой вызов: " + \
        "; ".join(offenders)


def test_log_sites_keep_the_original_variable():
    """В логах маскируют переменную, а не переприсваивают её.

    `url = mask_url_secrets(url)` в цикле сбора убило бы следующие
    страницы запроса — такие переприсваивания ищем явно.
    """
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "redcat"
    bad = re.compile(r"^\s*(url|href|endpoint)\s*=\s*mask_url_secrets\(")
    offenders = []
    for py in sorted(root.rglob("*.py")):
        for i, line in enumerate(py.read_text(encoding="utf-8",
                                              errors="ignore").splitlines(), 1):
            if bad.match(line):
                offenders.append(f"{py.name}:{i}: {line.strip()[:60]}")
    assert not offenders, "маскировка перезаписала рабочий URL: " + \
        "; ".join(offenders)
