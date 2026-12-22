"""Checks the ADR tree: unique numbers, links, citations, status and index."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
ADR_DIR = ROOT / "docs" / "adr"

_NUMBER_PREFIX = re.compile(r"^(\d{4})")
_CITATION = re.compile(r"\bADR[- ](\d{4})\b")
_LINK = re.compile(r"!?\[[^\]]*\]\(([^)\n]+)\)")
_STATUS = re.compile(r"^Status:", re.MULTILINE)
_INDEX_ROW = re.compile(r"^\s*\|\s*\[[^\]]+\]\(([^)]+)\)")
_EXTERNAL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:|^//")

_SKIP_PARTS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "node_modules",
}


def _adr_files() -> list[Path]:
    return sorted(p for p in ADR_DIR.glob("*.md") if p.name != "README.md")


def _repo_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        parts = path.relative_to(root).parts
        if any(part in _SKIP_PARTS or part.startswith(".pytest-") for part in parts):
            continue
        files.append(path)
    return files


def duplicate_numbers(names: list[str]) -> dict[str, list[str]]:
    """Return four-digit prefixes claimed by more than one filename."""
    by_number: dict[str, list[str]] = defaultdict(list)
    for name in names:
        match = _NUMBER_PREFIX.match(name)
        if match:
            by_number[match.group(1)].append(name)
    return {number: files for number, files in by_number.items() if len(files) > 1}


def has_status_line(text: str) -> bool:
    """Whether the ADR text has a line starting with ``Status:``."""
    return bool(_STATUS.search(text))


def cited_numbers(text: str) -> set[str]:
    """Return every four-digit number cited as ``ADR-NNNN`` or ``ADR NNNN``."""
    return set(_CITATION.findall(text))


def _link_target(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("<"):
        end = raw.find(">")
        if end != -1:
            return raw[1:end]
    parts = raw.split()
    return parts[0] if parts else ""


def _markdown_links(text: str) -> list[str]:
    return [_link_target(match.group(1)) for match in _LINK.finditer(text)]


def _slug(heading: str) -> str:
    heading = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "")
    slug = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return slug.replace(" ", "-")


def _heading_slugs(text: str) -> set[str]:
    slugs: set[str] = set()
    counts: Counter[str] = Counter()
    for line in text.splitlines():
        match = re.match(r"^#{1,6}\s+(.*)$", line)
        if not match:
            continue
        heading = re.sub(r"\s+#+\s*$", "", match.group(1))
        base = _slug(heading)
        count = counts[base]
        counts[base] += 1
        slugs.add(base if count == 0 else f"{base}-{count}")
    return slugs


def _broken_link_problem(source: Path, raw: str) -> str | None:
    if not raw or _EXTERNAL.match(raw):
        return None
    path_part, _, anchor = raw.partition("#")
    path_part = unquote(path_part)
    target = source if not path_part else (source.parent / path_part).resolve()
    if not target.is_file():
        return f"{source}: link does not resolve: {raw}"
    if anchor and target.suffix == ".md":
        text = target.read_text(encoding="utf-8")
        if unquote(anchor) not in _heading_slugs(text):
            return f"{source}: missing heading #{anchor} in {raw}"
    return None


def broken_links(source: Path, text: str) -> list[str]:
    """Return relative Markdown links in ``text`` whose target is missing."""
    problems: list[str] = []
    for raw in _markdown_links(text):
        problem = _broken_link_problem(source, raw)
        if problem:
            problems.append(problem)
    return problems


def adr_link_problems(root: Path, adr_dir: Path) -> list[str]:
    """Check links inside ADRs and links to ``adr_dir`` from other Markdown files."""
    adr_dir = adr_dir.resolve()
    problems: list[str] = []
    for source in sorted(root.rglob("*.md")):
        if not source.is_file():
            continue
        if any(
            part in _SKIP_PARTS or part.startswith(".pytest-")
            for part in source.relative_to(root).parts
        ):
            continue
        text = source.read_text(encoding="utf-8")
        inside_adr = adr_dir in source.resolve().parents
        for raw in _markdown_links(text):
            if not raw or _EXTERNAL.match(raw):
                continue
            path_part = unquote(raw.partition("#")[0])
            target = (
                source.resolve() if not path_part else (source.parent / path_part).resolve()
            )
            if inside_adr or target == adr_dir or adr_dir in target.parents:
                problem = _broken_link_problem(source, raw)
                if problem:
                    problems.append(problem)
    return problems


def citation_problems(root: Path, existing_numbers: set[str]) -> list[str]:
    """Return repo citations whose ADR file is missing."""
    problems: list[str] = []
    for path in _repo_files(root):
        data = path.read_bytes()
        if b"\x00" in data:
            continue
        text = data.decode("utf-8", errors="ignore")
        for number in sorted(cited_numbers(text)):
            if number not in existing_numbers:
                problems.append(f"{path}: cites ADR-{number}, no matching file")
    return problems


def index_problems(index_text: str, adr_names: set[str]) -> list[str]:
    """Return missing, duplicate and dangling rows in the ADR index."""
    rows: list[str] = []
    for line in index_text.splitlines():
        match = _INDEX_ROW.match(line)
        if not match:
            continue
        raw = _link_target(match.group(1))
        if not raw or _EXTERNAL.match(raw):
            continue
        path_part = unquote(raw.partition("#")[0])
        if path_part.startswith("./"):
            path_part = path_part[2:]
        rows.append(path_part)
    counts = Counter(rows)
    problems: list[str] = []
    for name in sorted(adr_names):
        if counts[name] == 0:
            problems.append(f"index is missing {name}")
        elif counts[name] > 1:
            problems.append(f"index has {counts[name]} rows for {name}")
    for name in sorted(counts):
        if name not in adr_names:
            problems.append(f"index lists {name}, which is not an ADR file")
    return problems


def test_adr_numbers_are_unique() -> None:
    names = [p.name for p in sorted(ADR_DIR.glob("*.md"))]
    assert duplicate_numbers(names) == {}


def test_duplicate_numbers_are_reported() -> None:
    names = ["0019-first.md", "0019-second.md", "0020-other.md"]
    assert duplicate_numbers(names) == {"0019": ["0019-first.md", "0019-second.md"]}


def test_adr_links_resolve() -> None:
    assert adr_link_problems(ROOT, ADR_DIR) == []


def test_broken_links_are_reported(tmp_path: Path) -> None:
    adr_dir = tmp_path / "docs" / "adr"
    adr_dir.mkdir(parents=True)
    adr = adr_dir / "0001-sample.md"
    adr.write_text("# Sample\n\nStatus: Accepted\n\n[dead](missing.md)\n")
    other = tmp_path / "README.md"
    other.write_text(
        "[adr](docs/adr/0001-sample.md)\n[gone](docs/adr/0099-missing.md)\n"
    )
    problems = adr_link_problems(tmp_path, adr_dir)
    assert len(problems) == 2
    assert any(p.endswith("missing.md") for p in problems)
    assert any(p.endswith("0099-missing.md") for p in problems)

    assert broken_links(adr, "[dead](missing.md)\n") == [
        f"{adr}: link does not resolve: missing.md"
    ]


def test_every_adr_has_a_status_line() -> None:
    missing = [
        p.name for p in _adr_files() if not has_status_line(p.read_text(encoding="utf-8"))
    ]
    assert missing == []


def test_missing_status_line_is_reported() -> None:
    assert not has_status_line("# Sample\n\n## Context\n")
    assert has_status_line("# Sample\n\nStatus: Accepted\n")


def test_every_cited_adr_exists() -> None:
    existing = {p.name[:4] for p in _adr_files()}
    assert citation_problems(ROOT, existing) == []


def test_missing_cited_adr_is_reported(tmp_path: Path) -> None:
    missing = 4242
    doc = tmp_path / "note.md"
    doc.write_text(f"See ADR-{missing:04d} and ADR {missing + 1:04d}.\n")
    problems = citation_problems(tmp_path, {"0001"})
    assert len(problems) == 2
    assert all("no matching file" in p for p in problems)


def test_index_lists_every_adr_once() -> None:
    text = (ADR_DIR / "README.md").read_text(encoding="utf-8")
    assert index_problems(text, {p.name for p in _adr_files()}) == []


def test_index_problems_are_reported() -> None:
    adr_names = {"0001-one.md", "0002-two.md"}
    text = (
        "| ADR | What |\n"
        "|---|---|\n"
        "| [0001](0001-one.md) | one |\n"
        "| [0001 again](0001-one.md) | duplicate |\n"
        "| [0099](0099-missing.md) | missing |\n"
    )
    problems = index_problems(text, adr_names)
    assert any("0002-two.md" in p and "missing" in p for p in problems)
    assert any("0001-one.md" in p and "2 rows" in p for p in problems)
    assert any("0099-missing.md" in p for p in problems)
