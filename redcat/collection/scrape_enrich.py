"""scrape_enrich — обогащение квартир данными ЖК."""
from __future__ import annotations



# ──────────────────────────────────────────────────────────────
#  MAIN
# ──────────────────────────────────────────────────────────────
def _enrich_apartments_with_hc(normalized):
    """Дописывает apartments поля housing_complex_id, housing_complex_name
    и developer_name.

    /apartments/fast отдаёт estate_id (id корпуса). Зная estate_id,
    можно найти housing_complex_id в apartments_estates, а название ЖК и
    застройщика — в housing_complexes. Оба источника уже собраны в
    normalized. Застройщик справа нужен для coverage-расчёта (redcat.quality
    .coverage): фильтры cross_check вида «developer_name contains ФСК»
    работают по полям самой таблицы, без JOIN.
    """
    apts = normalized.get("apartments")
    estates = normalized.get("apartments_estates") or []
    hcs = normalized.get("housing_complexes") or []

    if not apts:
        return
    if not estates:
        # Раньше это было «всё, выходим»: без корпуса добрать комплекс было
        # нечем. Теперь у шлюза строка приходит уже с uuid ЖК, и name с
        # developer всё равно надо заполнить — иначе колонки пропадают из
        # таблицы молча, а студия на это падает с HTTP 400.
        print("  ⚠️ apartments: нет apartments_estates — привязку беру только "
              "из uuid комплекса в самих лотах.")

    # {estate_id: housing_complex_id}
    est_to_hc = {}
    for e in estates:
        eid = e.get("estate_id")
        hcid = e.get("housing_complex_id")
        if eid is not None and hcid is not None:
            est_to_hc[eid] = hcid
            est_to_hc[str(eid)] = hcid

    # {housing_complex_id: housing_complex_name} / : developer_name
    hc_to_name = {}
    hc_to_dev = {}
    for hc in hcs:
        hcid = hc.get("id")
        name = hc.get("name")
        # На портале застройщик называется developer_name, на шлюзе кабинета —
        # просто developer. Квартирная таблица обязана остаться с developer_name:
        # на этом поле держатся coverage-расчёт, отчёты по застройщикам и
        # фильтры витрины, а не на том, как его назвал конкретный фид.
        dev = hc.get("developer_name") or hc.get("developer")
        if hcid is not None:
            hc_to_name[hcid] = name
            hc_to_name[str(hcid)] = name
            hc_to_dev[hcid] = dev
            hc_to_dev[str(hcid)] = dev

    filled_id = 0
    filled_name = 0
    filled_by_hc = 0
    missing = 0
    for row in apts:
        # До ЖК ведут две дороги. Портал дробил ленту по корпусу: строка
        # приходила с estate_id, и комплекс искался в apartments_estates.
        # Шлюз в лоте корпуса не отдаёт вообще (ни estate_id, ни
        # housing_complex_id в ответе), зато значение дробления — UUID
        # комплекса — вклеивает preprocess. Терять из-за этого название ЖК и
        # застройщика нельзя: на этих колонках держатся связь в студии,
        # отчёты по застройщикам и фильтры витрины.
        hcid = est_to_hc.get(row.get("estate_id")) if row.get("estate_id") is not None else None
        if hcid is not None:
            row["housing_complex_id"] = hcid
            filled_id += 1
        else:
            hcid = row.get("housing_complex_id")
            if hcid is None or (hcid not in hc_to_name and str(hcid) not in hc_to_name):
                missing += 1
                continue
            filled_by_hc += 1
        name = hc_to_name.get(hcid)
        if name:
            row["housing_complex_name"] = name
            filled_name += 1
        dev = hc_to_dev.get(hcid)
        if dev and not row.get("developer_name"):
            row["developer_name"] = dev

    print(f"  🔗 apartments: привязано к ЖК {filled_id + filled_by_hc} из "
          f"{len(apts)} записей (по корпусу: {filled_id}, уже с uuid ЖК: "
          f"{filled_by_hc}; название ЖК: {filled_name}, без привязки: {missing})")
