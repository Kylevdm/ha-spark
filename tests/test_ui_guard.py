"""Whole-app wording guard used by each screenshot render."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from playwright.sync_api import Page


JSON_DUMP = re.compile(
    r'\{\s*(?:"[^"\n]*"\s*:|\})|'
    r'\[\s*(?:[\[{\]]|"|(?:null|true|false|-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)\s*[,\]])', re.I,
)


def assert_no_dumps(page: Page, screen: str) -> None:
    scope = page.locator("body")
    assert not scope.locator("pre").count()
    text = scope.text_content()
    assert not JSON_DUMP.search(text), f"{screen} renders JSON"
    assert "Model:" not in text and "Strategy:" not in text


@pytest.mark.parametrize("text", [
    'Fallback: {"active":true}', '{\n "nested": {}}', '["observe","protect"]',
    "[12,34]", "{}", "[]",
])
def test_dump_pattern_catches_structured_json(text: str) -> None:
    assert JSON_DUMP.search(text)
