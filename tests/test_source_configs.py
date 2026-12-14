"""Все описания источников в config/ проходят новый check_spec без ошибок.

Регрессии цикла правок 2026-10: unknown-preprocess и derived-формулы на
пре-mapping имена (fsk_apartments `areaTotal`) молча ломали сбор; теперь это
ловит валидатор, а тест не даёт конфигам снова разъехаться.
"""
import json
import math
import re
import urllib.parse
from pathlib import Path

import pytest

from redcat.sources.reg_core import _spec_from_dict, env_params
from redcat.sources.spec_validator import check_spec

CONFIG_DIRS = ("config/sources", "config/sources_external")


def _specs():
    root = Path(__file__).resolve().parent.parent
    for d in CONFIG_DIRS:
        for f in sorted((root / d).glob("*.json")):
            raw = json.loads(f.read_text(encoding="utf-8"))
            # встречаются файлы-списки нескольких спеков (redcat_estate.json)
            items = raw if isinstance(raw, list) else [raw]
            for i, item in enumerate(items):
                yield f.name if len(items) == 1 else f"{f.name}#{i}", item


@pytest.mark.parametrize("name,raw", list(_specs()),
                         ids=[n for n, _ in _specs()])
def test_source_spec_valid(name, raw):
    spec = _spec_from_dict(raw)
    errors = [msg for level, msg in check_spec(spec) if level == "error"]
    assert not errors, f"{name}: {errors}"


def test_external_feed_url_credentials_are_environment_placeholders(monkeypatch):
    root = Path(__file__).resolve().parent.parent
    config = json.loads(
        (root / "config/sources_external/parsing_feeds.json").read_text(
            encoding="utf-8"
        )
    )
    env_example = (root / ".env.example").read_text(encoding="utf-8")
    protected_query_keys = {
        "token", "access_token", "api_key", "apikey", "password", "secret", "auth"
    }

    def opaque_path_segment(segment):
        candidate = segment
        if "." in segment:
            base, extension = segment.rsplit(".", 1)
            if extension.lower() in {"xml", "json", "csv", "gz"}:
                candidate = base
        if (
            len(candidate) < 20
            or not re.fullmatch(r"[A-Za-z0-9_-]+", candidate)
            or len(set(candidate)) <= 12
        ):
            return False
        entropy = -sum(
            (candidate.count(char) / len(candidate))
            * math.log2(candidate.count(char) / len(candidate))
            for char in set(candidate)
        )
        return entropy >= 3.4

    for raw in config:
        spec = _spec_from_dict(raw)
        parsed = urllib.parse.urlsplit(spec.url)
        placeholder = f"{{{spec.key}_token}}"
        variable = f"REDCAT_{spec.key.upper()}_TOKEN"
        query_credentials = [
            value
            for key, value in urllib.parse.parse_qsl(parsed.query)
            if key.lower() in protected_query_keys and value
        ]
        opaque_segments = [
            segment
            for segment in parsed.path.split("/")
            if "{" not in segment and opaque_path_segment(segment)
        ]

        if placeholder in spec.url:
            assert variable + "=" in env_example, spec.key
            monkeypatch.delenv(variable, raising=False)
            with pytest.raises(ValueError, match="в URL не подставлены плейсхолдеры"):
                spec.resolved_url(env_params())
            monkeypatch.setenv(variable, "test-feed-token")
            assert spec.resolved_url(env_params()) == spec.url.replace(
                placeholder, "test-feed-token"
            )
        else:
            assert not query_credentials and not opaque_segments, spec.key
