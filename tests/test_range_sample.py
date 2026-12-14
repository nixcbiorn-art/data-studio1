"""Range-выборка фида: доводка обрезанного образца и надёжный тег записи.

Сеть не нужна и не допускается: `repair_sample` работает со своими байтами,
`build_spec` вызывается с fetcher=None, а у `http_fetcher` подменяются только
`public_get_limited`/`public_get` — проверка, что нечинимый образец реально
дочищается целиком, а не превращается в пустой спек.
"""
import json
import xml.etree.ElementTree as ET

from redcat.sources import spec_autogen
from redcat.web import web_http_util

_URL = "https://feeds.example.ru/yandex_offer.xml"


def _feed(n=40):
    """YML-подобный фид: <shop><offers><offer>…</offer>…</offers></shop>."""
    body = "".join(
        "<offer id=\"%d\"><name>ЖК Беремена %d</name><price>%d</price>"
        "<area>%.1f</area></offer>" % (i, i, 6_000_000 + i * 1000, 40 + i / 10)
        for i in range(1, n + 1))
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            "<yandex_market_bulletin><version>2.0</version>"
            "<shop><name>Застройщик</name><offers>%s</offers></shop></yandex_market_bulletin>"
            % body).encode("utf-8")


def _spec(tag):
    return {"key": "probe", "format": "xml", "parse_strategy": "xml_tag",
            "xml_record_tag": tag, "data_path": [], "id_field": "id",
            "name_field": "name", "headers": {}}


# ──────────────────────────────────────────────────────────────
def test_whole_xml_sample_returns_unchanged():
    raw = _feed()
    assert spec_autogen.repair_sample(raw) == raw


def test_truncated_xml_is_repaired_into_whole_records():
    raw = _feed()
    fixed = spec_autogen.repair_sample(raw[:1200])
    assert fixed is not None
    root = ET.fromstring(fixed)                      # парсится — иначе не чинится
    assert len(root.findall(".//offer")) >= 2        # целые записи, не недобитая
    assert b"</yandex_market_bulletin>" in fixed     # предки закрыты


def test_truncated_json_is_repaired_into_parseable_list():
    data = [{"id": i, "name": "ЖК %d" % i, "price": 6_000_000 + i}
            for i in range(1, 301)]
    raw = json.dumps({"offers": data}, ensure_ascii=False).encode("utf-8")
    fixed = spec_autogen.repair_sample(raw[:2000])
    assert fixed is not None
    body = json.loads(fixed.decode("utf-8"))
    assert 2 <= len(body["offers"]) < 300


def test_xml_broken_inside_first_element_has_no_chances():
    # обрыв до первого закрытого тега: чинить не из чего, ждём None
    assert spec_autogen.repair_sample(b"<root><item><title>Kvartal") is None


def test_json_truncated_inside_first_value_returns_none():
    # обрыв до первой запятой/скобки: хвоста, по которому можно резать, нет
    assert spec_autogen.repair_sample(b'{"offers": [{"id"') is None


def test_json_drops_partial_key_and_closes_containers():
    fixed = spec_autogen.repair_sample(b'{"offers": [{"id": 1, "nam')
    assert json.loads(fixed.decode("utf-8")) == {"offers": [{"id": 1}]}


# ──────────────────────────────────────────────────────────────
def test_reliable_record_tag_fixes_wrong_guess_on_full_feed():
    raw = _feed()
    notes = []
    fixed = spec_autogen._reliable_record_tag(raw, _spec("version"), notes)
    assert fixed["xml_record_tag"] == "offer"
    assert notes and notes[0]["kind"] == "records"


def test_reliable_record_tag_leaves_working_guess_alone():
    raw = _feed()
    notes = []
    same = spec_autogen._reliable_record_tag(raw, _spec("offer"), notes)
    assert same["xml_record_tag"] == "offer"
    assert not notes


def _complex_feed(n=6):
    """Фид domclick/termodom: внутри `<complex>` список `<flats><flat>`.

    `<flat>`richer по числу разных детей, чем `<complex>`, и повторяется чаще —
    по одному «богатству» правка уводила запись с комплекса на лот и роняла
    уверенность (17 фидов, 0,6–0,7 → 0,2–0,35: у `flat` в образце нет id).
    """
    body = "".join(
        "<complex><id>%(i)d</id><name>ЖК %(i)d</name><address>ул. Строителей, "
        "%(i)d</address><city>Тверь</city><developer>СЗ-%(i)d</developer>"
        "<flats>" % {"i": i} +
        "".join("<flat><flat_id>%(i)d-%(f)d</flat_id><price>%(f)d00000</price>"
                "<rooms>2</rooms><area>4%(f)d</area><floor>%(f)d</floor>"
                "<balcon>1</balcon><bath>1</bath></flat>" % {"i": i, "f": f}
                for f in range(1, 4)) +
        "</flats></complex>" for i in range(1, n + 1))
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<catalog><listcomplex>%s</listcomplex></catalog>' % body).encode("utf-8")


def test_reliable_record_tag_keeps_shallower_working_record():
    raw = _complex_feed()
    notes = []
    same = spec_autogen._reliable_record_tag(raw, _spec("complex"), notes)
    assert same["xml_record_tag"] == "complex"
    assert not notes
    # провераем, что `<flat>` действительно богатче и многочисленнее: иначе
    # тест ничего не сторожит
    shapes = spec_autogen._tag_shapes(raw)
    assert shapes["flat"][3] > shapes["complex"][3]
    assert len(spec_autogen._records_from(raw, _spec("flat"))) > \
        len(spec_autogen._records_from(raw, _spec("complex")))


def test_reliable_record_tag_prefers_list_level_over_nested_guess():
    """Обратный случай: угадан вложенный лот, а записи фида — комплексы."""
    raw = _complex_feed()
    notes = []
    fixed = spec_autogen._reliable_record_tag(raw, _spec("balcon"), notes)
    assert fixed["xml_record_tag"] == "complex"
    assert notes and notes[0]["kind"] == "records"


def _one_complex_feed():
    """Фид domclick с ОДНИМ комплексом (кузов `kutuzov-city.ru/…/dom_click.xml`).

    Здесь ломается и «богатство», и «уровень»: `<complex>` один, поэтому он вообще
    не кандидат (`_record_like` отсекает встречающиеся меньше двух раз), а `<flat>`
    висит под единственным `<flats>` — уровень 0, детей 7 против 6 у комплекса.
    Держит запись только стопор по идентификатору: раз угаданный `<complex>` даёт
    записи со своим полем-id (`<id>`), уровень не меняется ни при каком богатстве
    лота. Переписать запись на `<flat>` значит получить парсер поквартирной
    выгрузки вместо комплекса — дедупликация и сопоставление запусков на нём
    держатся на `flat_id`, которого у комплекса нет.
    """
    flats = "".join("<flat><flat_id>77-%d</flat_id><price>%d</price><rooms>2</rooms>"
                    "<area>4%d</area><floor>%d</floor><balcon>1</balcon>"
                    "<bath>1</bath></flat>" % (i, 5_000_000 + i, i, i)
                    for i in range(1, 8))
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<catalog><complexes><complex><id>77</id><name>ЖК Один</name>'
            '<address>ул. Тестовая, 1</address><city>Сочи</city>'
            '<developer>СЗ Один</developer><flats>%s</flats>'
            '</complex></complexes></catalog>' % flats).encode("utf-8")


def test_reliable_record_tag_does_not_move_to_record_without_id():
    raw = _one_complex_feed()
    notes = []
    same = spec_autogen._reliable_record_tag(raw, _spec("complex"), notes)
    assert same["xml_record_tag"] == "complex"
    assert not notes
    # иначе тест ничего не сторожит: лот и многочисленнее, и богаче, и того же
    # уровня — без стопора по id он выигрывает
    shapes = spec_autogen._tag_shapes(raw)
    assert len(spec_autogen._records_from(raw, _spec("flat"))) > 1
    assert shapes["flat"][3] > shapes["complex"][3]
    assert shapes["flat"][2] == shapes["complex"][2] == 1
    assert not spec_autogen._field_present(
        spec_autogen._records_from(raw, _spec("flat")), "id")


def test_dig_resolves_flat_and_nested_paths():
    """`_dig` находит поле и как ключ развёрнутой строки, и как путь по вложенной.

    На расхождении этих двух представлений держалась ложная ошибка «поле
    «object.id» пустое в образце»: угадывается путь по `flatten_record`, а
    проверяется по исходному dict-у фида (26 фидов profitbase стояли на 0,35).
    """
    assert spec_autogen._dig({"object": {"id": "54512"}}, "object.id") == "54512"
    assert spec_autogen._dig({"object.id": "54512"}, "object.id") == "54512"
    assert spec_autogen._dig({"house": [{"id": 7}]}, "house.id") == 7
    assert spec_autogen._dig({"house": []}, "house.id") is None
    assert spec_autogen._dig({"internal-id": "9"}, "internal-id") == "9"


def test_unique_identifier_skips_a_group_id():
    """Номер комплекса — не идентификатор строки: 59 квартир у одного ЖК.

    Словарь полей выбирает вложенный «object.id» (высокий fill rate, категория
    id), и дедуп сбора схлопнул бы весь фид в одну запись. Из кандидатов-
    идентификаторов берётся тот, что уникален в образце, а верхнеуровневый —
    раньше вложенного.
    """
    flats = [{"internal-id": str(i), "object.id": "54512", "object.name": "Высота",
              "price": 5_000_000 + i} for i in range(1, 40)]
    assert not spec_autogen._unique_in(flats, "object.id")
    assert spec_autogen._unique_identifier(flats, "object.id") == "internal-id"
    spec = {"xml_record_tag": "offer"}
    notes = []
    spec_autogen._fill_missing_field_guesses(spec, flats, notes)
    assert spec["id_field"] == "internal-id"


def test_reliable_record_tag_keeps_working_guess_without_id_field():
    """Стопор работает и когда `id_field` ещё не угадан — как в настоящем фиде.

    `reg_suggest.suggest_spec` для байтового XML поля не угадывает (их дозаполняет
    `_fill_missing_field_guesses` уже по выбранным записям), поэтому проверка
    «у прежней записи есть `spec[\"id_field\"]`, у новой нет» не срабатывала НИ РАЗУ
    и 7 фидов domclick уехали с `<complex>` на `<flat>` (0,7 → 0,2–0,35). Теперь
    сравниваются сами записи (`_identifier_key`).
    """
    raw = _one_complex_feed()
    spec = _spec("complex")
    spec["id_field"] = ""
    notes = []
    same = spec_autogen._reliable_record_tag(raw, spec, notes)
    assert same["xml_record_tag"] == "complex" and not notes
    assert spec_autogen._identifier_key(
        spec_autogen._records_from(raw, spec)) == "id"
    assert spec_autogen._identifier_key(
        spec_autogen._records_from(raw, _spec("flat"))) == "flat_id"


def test_fill_missing_field_guesses_replaces_blind_id_with_real_one():
    """Угаданное вслепую «id» меняется на поле-идентификатор из записей.

    `field_semantics.suggest_spec_fields` не найдя распознанного id отдаёт литеру
    «id» — на фиде `<flat flat_id="…">` спек получал пустой идентификатор и
    терял дедупликацию (36 строк отчёта из 178 с ошибкой «поле «id» пустое»).
    """
    flats = [{"flat_id": "77-1", "price": 5_000_000, "area": 41},
             {"flat_id": "77-2", "price": 5_100_000, "area": 42}]
    spec = {"xml_record_tag": "flat"}
    notes = []
    spec_autogen._fill_missing_field_guesses(spec, flats, notes)
    assert spec["id_field"] == "flat_id"
    assert notes and notes[0]["kind"] == "id_field" and notes[0]["level"] == "info"


def test_fill_missing_field_guesses_leaves_id_empty_when_records_have_none():
    """Если идентификатора в образце нет вовсе — поле остаётся пустым.

    Пустое поле в hub видно, и оно требует руки человека; «id» из воздуха — это
    уверенный спек, по которому сбор идёт молча и теряет записи на дедупе.
    """
    flats = [{"price": 5_000_000, "area": 41, "rooms": 2},
             {"price": 5_100_000, "area": 42, "rooms": 3}]
    spec = {"xml_record_tag": "offer"}
    notes = []
    spec_autogen._fill_missing_field_guesses(spec, flats, notes)
    assert not spec.get("id_field")
    assert notes and notes[0]["level"] == "warn"


def test_tag_shapes_third_number_is_parent_frequency():
    """Третье число — частота САМОГО РОДИТЕЛЯ, а не число детей под ним.

    На этой путанице держался провал 17 фидов: `<offer>` внутри `<offers>` давал
    40 вместо 1, признак «дети единственного контейнера» не срабатывал никогда,
    и `_reliable_record_tag` не мог отличить запись фида от вложенного лота.
    """
    shapes = spec_autogen._tag_shapes(_feed())
    assert shapes["offer"][2] == 1          # <offers> в документе один
    assert shapes["name"][2] == 40          # <offer>/<shop>-родитель повторяется
    shapes = spec_autogen._tag_shapes(_complex_feed())
    assert shapes["complex"][2] == 1        # <listcomplex> один
    assert shapes["flat"][2] == 6           # <flats> — по одному на комплекс
    # порядок кандидатов = «сначала дети единственного контейнера», и только
    # потом богатство: `<flat>` полями богаче, но он внутри записи, а не запись
    assert spec_autogen._record_like(_complex_feed())[0] == ("complex", True, 6)


def test_build_spec_on_repaired_prefix_yields_records():
    raw = _feed()
    fixed = spec_autogen.repair_sample(raw[:1500])
    built = spec_autogen.build_spec(_URL, fixed, key="probe")
    assert built["spec"]["xml_record_tag"] == "offer"
    assert built["report"]["records_count"] >= 2
    assert built["report"]["confidence"] > 0.1


# ──────────────────────────────────────────────────────────────
class _Resp:
    def __init__(self, content, status=200, sampled=False):
        self.content = content
        self.status_code = status
        self.sampled = sampled

    def json(self):
        return json.loads(self.content.decode("utf-8"))


def test_fetcher_refalls_back_to_full_read_when_sample_is_unrepairable(monkeypatch):
    raw = _feed()
    calls = []

    def limited(url, headers=None, timeout=25, max_bytes=0):
        calls.append(("limited", max_bytes))
        return _Resp(raw[:12])                      # середина тега — не чинится

    def full(url, headers=None, timeout=25):
        calls.append(("full", None))
        return _Resp(raw)

    monkeypatch.setattr(web_http_util, "public_get_limited", limited)
    monkeypatch.setattr(web_http_util, "public_get", full)
    res = spec_autogen.http_fetcher(max_bytes=1_000)(_URL)
    assert [c[0] for c in calls] == ["limited", "full"]
    assert res["sampled"] is False
    assert res["content"] == raw


def test_fetcher_marks_sampled_and_repairs(monkeypatch):
    raw = _feed()

    def limited(url, headers=None, timeout=25, max_bytes=0):
        return _Resp(raw[:1200], sampled=True)

    monkeypatch.setattr(web_http_util, "public_get_limited", limited)
    res = spec_autogen.http_fetcher(max_bytes=1_000)(_URL)
    assert res["sampled"] is True
    assert isinstance(res["content"], bytes)
    built = spec_autogen.build_spec(_URL, res["content"], key="probe")
    assert built["report"]["records_count"] >= 2
