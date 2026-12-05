"""Whole-app wording guard used by each screenshot render."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from playwright.sync_api import Page


# Mode's existing dumps are removed by #856. Its header and nav are still checked.
SCREEN_DUMP_EXEMPTIONS = {"mode"}
JSON_DUMP = re.compile(
    r'\{\s*(?:"[^"\n]*"\s*:|\})|'
    r'\[\s*(?:[\[{\]]|"|(?:null|true|false|-?\d+(?:\.\d+)?(?:e[+-]?\d+)?)\s*[,\]])', re.I,
)


def assert_no_dumps(page: Page, screen: str) -> None:
    scope = page.locator("body")
    if screen in SCREEN_DUMP_EXEMPTIONS:
        # Ignore only the screen content, not the shared UI.
        assert not scope.locator("pre:not(main pre)").count()
        text = scope.evaluate("body => { const copy = body.cloneNode(true); "
                              "copy.querySelector('main').remove(); return copy.textContent; }")
    else:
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
