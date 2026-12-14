"""Токеновая оценка имён: режим включён только явно, цифры — по калибровке.

Проверяет три вещи: что поведение по умолчанию не изменилось (режим «letter»),
что веса слов считаются по корпусу (частое слово дешевле редкого) и что
токеновая оценка сама по себе считает то, ради чего её писали — пересечение
слов, а не букв.
"""
import pytest

from redcat.sources import name_normalizer as nn


@pytest.fixture(autouse=True)
def _restore():
    mode, idf = nn._SCORING_MODE, nn._IDF
    yield
    nn._SCORING_MODE, nn._IDF = mode, idf


def _score(a, b, mode="token"):
    nn.set_scoring(mode)
    return nn.similarity(a, b)


def test_default_mode_is_letter():
    assert nn._SCORING_MODE == "letter"
    a, b = "ЖК Лучи", "Луче"
    assert nn.similarity(a, b) == _score(a, b, "letter")


def test_unknown_mode_rejected():
    with pytest.raises(ValueError):
        nn.set_scoring("cosine")


def test_token_score_links_inflected_words():
    # «Лучи» ↔ «Луче»: одно слово, отличается одной буквой — пересечение есть
    got = nn.token_score(nn.Name("Лучи"), nn.Name("Луче"))
    assert 0.75 <= got < 1.0


def test_set_corpus_makes_frequent_word_cheaper_than_rare():
    corpus = ["Спутник %d" % i for i in range(1, 41)] + ["Лучи", "Луче", "Светоч"]
    weights = nn.set_corpus(corpus)
    assert weights["sputnik"] < weights["luchi"]


def test_token_score_is_one_for_same_words_and_zero_for_disjoint():
    assert nn.token_score(nn.Name("Gogol Park"), nn.Name("Gogol Park")) == pytest.approx(1.0)
    assert nn.token_score(nn.Name("Gogol Park"), nn.Name("Vodoley Slot")) == 0.0


def test_generic_shared_word_scores_below_specific_one():
    nn.set_corpus(["Спутник %d" % i for i in range(1, 41)] + ["Лучи", "Луче"])
    nn.set_scoring("token")
    generic = nn.similarity("Скай Спутник", "Спутник")[0]
    specific = nn.similarity("Лучи", "Луче")[0]
    assert generic < specific


def test_one_common_word_out_of_two_scores_below_letter_overlap():
    # «Спутник Скай» ↔ «Спутник Гора»: по словам это разные объекты (пересечение
    # одно из двух), а буквы награждают общий кусок «спутник» как схожесть.
    letters = _score("Спутник Скай", "Спутник Гора", "letter")[0]
    tokens = _score("Спутник Скай", "Спутник Гора", "token")[0]
    assert letters > tokens


def test_max_mode_never_below_letter():
    pairs = (("Скай Спутник", "Спутник"), ("Гоголь парк 3", "ГогольПарк"),
             ("ЖК Лучи", "Луче"), ("Водный", "Водники"))
    for a, b in pairs:
        assert _score(a, b, "max")[0] >= _score(a, b, "letter")[0]
