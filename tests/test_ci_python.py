"""CI runs the add-on gates on the Python the add-on image ships (#848)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_ci_runs_the_addon_image_python() -> None:
    dockerfile = (ROOT / "ha_spark_addon" / "Dockerfile").read_text(encoding="utf-8")
    image = re.search(r"^FROM python:(\d+\.\d+)", dockerfile, re.MULTILINE)
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    job = re.search(r"^  quality-gates-addon:\n(?:(?:    .*)?\n)+", workflow, re.MULTILINE)
    assert image and job
    assert f'python-version: "{image[1]}"' in job[0]
