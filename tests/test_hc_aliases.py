"""Словарь hc_aliases.json: записи живые, пары — точки сходимости.

Словарь правят вручную, и опечатка вроде «марин парк» вместо «мариин парк»
или латинская r внутри кириллицы («миrа») не падает нигде — запись либо
молча не действует, либо сходится только случайно. Эти тесты держат
словарь в чистоте на уровне данных, а не кода.
"""
from redcat.sources import hc_aliases
from redcat.sources import name_normalizer as nn


def test_dictionary_has_no_dead_entries():
    """После нормализации ключ обязан отличаться от значения и быть непустым."""
    raw = hc_aliases._read_raw()
    dropped = []
    for k, v in raw.items():
        nk, nv = nn.normalize(k), nn.normalize(v)
        if not nk or not nv or nk == nv:
            dropped.append((k, v))
    assert not dropped, (
        "записи, которые нормализация съедает (не действуют): %r" % dropped)


def test_dictionary_pairs_converge():
    """canon(ключ) == canon(значение) — пара сходится в один ключ сверки."""
    aliases = hc_aliases._load()
    assert aliases, "словарь пуст — hc_aliases.json не прочитан?"
    bad = {}
    for k, v in aliases.items():
        ck, cv = nn.canon(k, aliases), nn.canon(v, aliases)
        if ck != cv:
            bad[(k, v)] = (ck, cv)
    assert not bad, "пары не сходятся после canon: %r" % bad


def test_mariin_park_manual_pair():
    """«Мариин Парк» (Эталон, два «и») должен покрываться словарём напрямую,
    а не случайным авто-синонимом — раньше в словаре была опечатка «марин»."""
    aliases = hc_aliases._load()
    assert nn.canon("Мариин Парк", aliases) == "mariinn park"
    assert nn.canon("Mariinn Park", aliases) == "mariinn park"
