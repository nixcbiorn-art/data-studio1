"""
Русские подписи для полей базы.
=================================

Сгенерировано скриптом make_field_labels.py.
Правьте вручную: при следующем запуске скрипта ваши строки
сохранятся, а новые поля добавятся автоматически.

Поля, у которых стоит пометка «# проверить», переведены
не полностью — гляньте на них глазами.
"""

FIELD_LABELS: dict[str, str] = {

    # ── regulations ──
    'id': 'ID',
    'provider_id': 'ID провайдера',
    'provider_name': 'Провайдер',
    'housing_complex_id': 'ID ЖК',
    'housing_complex_name': 'Название ЖК',
    'date_from': 'Действует с',
    'date_to': 'Действует до',
    'status_name': 'Статус',

    # ── tariffs ──
    'id': 'ID',
    'uuid': 'UUID',
    'provider.id': 'ID провайдера',
    'provider.name': 'Провайдер',
    'deal_type': 'Тип сделки',
    'calculation_method': 'Метод расчёта',
    'calculation_indicator': 'Показатель расчёта',
    'calculation_month.id': 'ID расчётного месяца',
    'calculation_month.name': 'Название расчётного месяца',
    'advance': 'Аванс',
    'payment_term': 'Срок выплаты, мес.',
    'date_from': 'Действует с',
    'date_to': 'Действует до',
    'status': 'Статус',
    'status_name': 'Статус',
    'comment': 'Комментарий',
    'object_type.id': 'ID типа объекта',
    'object_type.name': 'Тип объекта',
    'payment_type': 'Тип платежа',
    'korpus': 'Корпус',
    'indicative_fee': 'Ориентировочный сбор',
    'min_percent': 'Мин. ставка, %',
    'max_percent': 'Макс. ставка, %',
    'rules_accrual': 'Правила начисления',
    'reason_refusal': 'Причина отказа',
    'rules_accrual_show': 'Показывать правила начисления',
    'reason_refusal_show': 'Показывать причину отказа',
    'housing_complex.id': 'ID ЖК',
    'housing_complex.name': 'Название ЖК',
    'developer.id': 'ID застройщика',
    'developer.name': 'Застройщик',
    'calculation_month': 'Расчётный месяц',

    # ── housing_complexes ──
    'id': 'ID',
    'uuid': 'UUID',
    'slug': 'Слаг',
    'name': 'Название',
    'address': 'Адрес',
    'deadline': 'Срок сдачи',
    'sales_start': 'Начало продаж',
    'min_price_apartments': 'Мин. цена квартиры, ₽',
    'min_price_apartments_formatted': 'Мин. цена квартиры (строка), ₽',
    'percent_max': 'Макс. процент, %',
    'price_delta_day': 'Изменение цены за день, ₽',
    'max_rise': 'Макс. рост',
    'max_discount': 'Макс. скидка',
    'developer_name': 'Застройщик',
    'image.id': 'ID фото',
    'image.generated_conversions.preview': 'Фото: превью',
    'image.generated_conversions.large': 'Фото: большое',
    'image.generated_conversions.thumb': 'Фото: миниатюра',
    'image.collection_name': 'Коллекция фото',
    'image.url': 'URL фото',
    'image.mime_type': 'MIME-тип фото',
    'image.size': 'Размер фото',
    'image.name': 'Название фото',
    'image.custom_properties.is_virtual': 'Фото: виртуальное',
    'image.conversions.original': 'Фото: оригинал',
    'image.conversions.preview': 'Фото: превью',
    'image.conversions.large': 'Фото: большое',
    'image.conversions.thumb': 'Фото: миниатюра',
    'decorations': 'Отделка',
    'categories': 'Категории',
    'hc_metros': 'Метро рядом с ЖК',
    'railways': 'Ж/д станции',
    'apartment_type_data': 'Данные типа квартиры',
    'image.generated_conversions.preview_home': 'Фото: превью на главной',
    'image.links.preview': 'Фото: ссылка превью',
    'image.links.large': 'Фото: ссылка большое',
    'image.links.thumb': 'Фото: ссылка миниатюра',
    'image.links.preview_home': 'Фото: ссылка превью на главной',
    'max_rise.current_price': 'Рост: текущая цена, ₽',
    'max_rise.current_price_formatted': 'Рост: текущая цена (строка), ₽',
    'max_rise.rise_rub': 'Рост: прирост, ₽',
    'max_rise.rise_rub_formatted': 'Рост: прирост (строка), ₽',
    'max_rise.price_change_percent': 'Рост: изменение цены, %',
    'max_rise.price_change_percent_formatted': 'Рост: изменение цены (строка), %',
    'max_discount.current_price': 'Скидка: текущая цена, ₽',
    'max_discount.current_price_formatted': 'Скидка: текущая цена (строка), ₽',
    'max_discount.benefit_rub': 'Скидка: выгода, ₽',
    'max_discount.benefit_rub_formatted': 'Скидка: выгода (строка), ₽',
    'max_discount.price_change_percent': 'Скидка: изменение цены, %',
    'max_discount.price_change_percent_formatted': 'Скидка: изменение цены (строка), %',

    # ── apartments_estates ──
    'estate_id': 'ID объекта',
    'housing_complex_id': 'ID ЖК',
    'dom_number': 'Номер дома',
    'korpus_number': 'Номер корпуса',
    'stroenie_number': 'Номер строения',
    'address': 'Адрес',
    'total_apartments': 'Всего квартир',
    'floor_min': 'Этаж Мин., эт.',
    'floor_max': 'Этаж Макс., эт.',
    'delivery_date': 'Сдача Дата',
    'delivery_date_formatted': 'Сдача Дата formatted',  # проверить

    # ── apartments ──
    'id': 'ID',
    'uuid': 'UUID',
    'is_euro': 'is_euro',  # проверить
    'level': 'level',  # проверить
    'total_area': 'Площадь общая, м²',
    'living_area': 'living Площадь, м²',  # проверить
    'kitchen_area': 'kitchen Площадь, м²',  # проверить
    'corridor_area': 'corridor Площадь, м²',  # проверить
    'bathroom_area': 'bathroom Площадь, м²',  # проверить
    'balcony_area': 'balcony Площадь, м²',  # проверить
    'price': 'Цена, ₽',
    'price_formatted': 'Цена (строка), ₽',
    'price_m2': 'Цена м², ₽',
    'price_m2_formatted': 'Цена м² formatted, ₽',  # проверить
    'base_price': 'Базовая цена, ₽',
    'base_price_formatted': 'Базовая цена (строка), ₽',
    'full_payment_price': 'full Платёж Цена, ₽',  # проверить
    'full_payment_price_formatted': 'full Платёж Цена formatted, ₽',  # проверить
    'entrance_id': 'ID entrance',  # проверить
    'entrance_number': 'entrance Номер',  # проверить
    'floor': 'Этаж',
    'total_floor': 'Этажей в доме',
    'number': 'Номер',
    'room_area': 'Комнат Площадь, м²',
    'land_area': 'Площадь участка, м²',
    'ceiling_height': 'ceiling height',  # проверить
    'flat_plan_image.generated_conversions.preview': 'Планировка: превью',
    'flat_plan_image.generated_conversions.large': 'Планировка: большое',
    'flat_plan_image.generated_conversions.thumb': 'Планировка: миниатюра',
    'flat_plan_image.collection_name': 'Планировка: коллекция',
    'flat_plan_image.links.preview': 'Планировка: ссылка превью',
    'flat_plan_image.links.large': 'Планировка: ссылка большое',
    'flat_plan_image.links.thumb': 'Планировка: ссылка миниатюра',
    'flat_plan_image.mime_type': 'Планировка: MIME-тип',
    'decoration_type.id': 'ID Тип decoration',  # проверить
    'decoration_type.name': 'Тип отделки',
    'decoration_type.images': 'decoration Тип images',  # проверить
    'window_view_type': 'window view Тип',  # проверить
    'object_type': 'Объект Тип',
    'type': 'Тип',
    'deal_types': 'deal types',  # проверить
    'delivery_date': 'Сдача Дата',
    'estate_id': 'ID объекта',
    'price_per_sqm': 'Цена за м², ₽',
    'housing_complex_id': 'ID ЖК',
    'housing_complex_name': 'Название ЖК',
    'developer_name': 'Застройщик',
    'decoration_type': 'Тип отделки',
    'flat_plan_image': 'Планировка',
    'window_view_type.id': 'ID Тип window view',  # проверить
    'window_view_type.name': 'window view Тип Название',  # проверить
    'window_view_type.active': 'window view Тип в продаже',  # проверить

    # ── прочие поля (не найдены в текущей схеме) ──
    'ID': 'ID',
    'apartment_type.name': 'Тип квартиры',
    'estate_delivery_date': 'Срок сдачи',
    'hc_id': 'ID ЖК',
    'housing_complex.slug': 'Слаг ЖК',
    'housing_complex.url_slug': 'URL-слаг ЖК',
    'housing_complex.uuid': 'UUID ЖК',
    'housing_complex_deadline': 'Срок сдачи ЖК',
    'image': 'Фото',
    'lot_price_dynamics': 'Динамика цены',
    'object_type_id': 'ID типа объекта',
    'price_m2_max': 'Макс. цена за м², ₽',
    'price_m2_min': 'Мин. цена за м², ₽',
    'price_max': 'Макс. цена, ₽',
    'price_min': 'Мин. цена, ₽',
    'run_id': 'Номер запуска',
    'total_apartments_estate': 'Квартир в объекте',
    'total_area_max': 'Макс. площадь, м²',
    'total_area_min': 'Мин. площадь, м²',
    'type_id': 'ID типа',
    'type_name': 'Название типа',
    'Было': 'Было',
    'Информация': 'Информация',
    'Категория': 'Тип изменения',
    'Название': 'Название',
    'Поле': 'Поле',
    'Стало': 'Стало',

}


def label_for(field: str) -> str:
    """Русская подпись для поля или исходное имя, если перевода нет."""
    return FIELD_LABELS.get(field, field)


def apply_to_columns(columns: list) -> list:
    """Добавляет каждому элементу columns ключ label."""
    for c in columns:
        c["label"] = label_for(c["name"])
    return columns
