"""CI runs the browser tests when the ingress UI or their fixtures change (#1064)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "browser-tests.yml"


def _paths_blocks() -> list[set[str]]:
    """Each ``paths:`` filter as its own set, unquoted (one per trigger)."""
    blocks: list[set[str]] = []
    current: set[str] | None = None
    for line in WORKFLOW.read_text(encoding="utf-8").splitlines():
        if re.fullmatch(r"\s*paths:\s*", line):
            current = set()
            blocks.append(current)
        elif current is not None and (item := re.fullmatch(r"\s*-\s*(.+?)\s*", line)):
            current.add(item[1].strip("'\""))
        elif current is not None and line.strip():
            current = None
    return blocks


def _is_covered(path: str, pattern: str) -> bool:
    """GitHub's glob: ``**`` spans directories, ``*``/``?`` stay in one segment."""
    regex = (
        re.escape(pattern)
        .replace(r"\*\*", ".*")
        .replace(r"\*", "[^/]*")
        .replace(r"\?", "[^/]")
    )
    return re.fullmatch(regex, path) is not None


UI_MARK = re.compile(r"^pytestmark\s*=\s*pytest\.mark\.ui\b|^\s*@pytest\.mark\.ui\b", re.MULTILINE)


def _step_names() -> list[str]:
    text = WORKFLOW.read_text(encoding="utf-8")
    return re.findall(r"^\s*- name: (.+?)\s*$", text, re.MULTILINE)


def test_triggers_cover_the_static_assets_and_fixtures() -> None:
    blocks = _paths_blocks()
    assert blocks, "the workflow must have at least one paths filter"
    for paths in blocks:
        assert "ha_spark/api/static/**" in paths, "the ingress UI assets must trigger the job"
        assert "tests/fixtures/**" in paths, "the browser fixtures must trigger the job"
        assert "ha_spark/api/static_assets.py" in paths, "the asset list must trigger the job"
        assert "pyproject.toml" in paths, "a new Playwright version must trigger the job"


def test_every_ui_marked_module_triggers_the_job() -> None:
    blocks = _paths_blocks()
    assert blocks
    for module in sorted((ROOT / "tests").glob("test_*.py")):
        if not UI_MARK.search(module.read_text(encoding="utf-8")):
            continue
        rel = module.relative_to(ROOT).as_posix()
        for paths in blocks:
            assert any(_is_covered(rel, p) for p in paths), (
                f"{rel} carries the ui marker but no path filter matches it"
            )


def test_chromium_is_launched_before_pytest() -> None:
    steps = _step_names()
    assert "Launch Chromium" in steps, "a missing Playwright must fail the job, not skip"
    pytest_steps = [i for i, name in enumerate(steps) if name.startswith("Pytest")]
    assert pytest_steps, "the workflow must run pytest"
    assert steps.index("Launch Chromium") < pytest_steps[0]
