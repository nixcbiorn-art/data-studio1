"""reg_files — чтение, запись и удаление файлов описаний источников."""
from __future__ import annotations

import json
from pathlib import Path


def list_source_files(directory) -> list:
    directory = Path(directory)
    out = []
    if not directory.exists():
        return out
    for path in sorted(directory.glob("*.json")):
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        except (json.JSONDecodeError, OSError):
            out.append((path, "⚠️ ошибка чтения", "", str(path)))
            continue
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            out.append((path, item.get("key", "?"), item.get("title", ""),
                        item.get("url", "")))
    return out


def validate_for_save(spec_dict: dict) -> tuple:
    """(errors, warnings) — статическая проверка черновика ДО записи на диск.

    Раньше сохранённый спек проверялся только при следующей загрузке
    (load_from_dir), и битое описание лежало в папке, молча портя сбор.
    Проверка на входе стоит дороже в одном месте, чем расследование потом:
    здесь она есть и у save_source_file (для программных вызовов), и у
    маршрута source_save (для интерфейса, где нужен список ошибок).
    """
    from redcat.sources import spec_validator
    if not isinstance(spec_dict, dict):
        return ([f"описание должно быть объектом, а не "
                 f"{type(spec_dict).__name__}"], [])
    if not spec_dict.get("key") or not spec_dict.get("url"):
        # to_spec подставляет значения по умолчанию — строгость регистратора
        # (key=url=обязательны) надо проверять до неё, иначе в папке
        # заведётся «probe» вместо источника.
        return (["обязательны поля 'key' и 'url'"], [])
    # Форма полей раньше не проверялась: «data_path»: 123 доезжал до диска и
    # молча ломал сбор. dataclass типы не сторожит — сторож здесь.
    shape = spec_validator.shape_errors(spec_dict)
    if shape:
        return (shape, [])
    spec, err = spec_validator.to_spec(spec_dict)
    if spec is None:
        return ([err], [])
    problems = spec_validator.check_spec(spec)
    errors = [msg for level, msg in problems if level == "error"]
    warnings = [msg for level, msg in problems if level != "error"]
    return errors, warnings


def save_source_file(directory, spec_dict: dict):
    directory = Path(directory)
    directory.mkdir(exist_ok=True)
    key = spec_dict.get("key") or "new_source"
    errors, _ = validate_for_save(spec_dict)
    if errors:
        # ValueError, а не запись «как есть»: вызывающий обязан показать
        # причины человеку, а не получить рабочий файл-и-не-рабочий-сбор.
        raise ValueError("; ".join(errors))
    path = directory / f"{key}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(spec_dict, f, ensure_ascii=False, indent=2)
    return path


def delete_source_file(path) -> None:
    Path(path).unlink(missing_ok=True)
