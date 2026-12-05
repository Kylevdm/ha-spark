"""The Answer view's fixed limits-source labels, run under Node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCREEN = Path(__file__).parents[1] / "ha_spark" / "api" / "static" / "plan" / "why.js"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="Node is not installed")
def test_limits_source_words_never_echo_an_unknown_code():
    codes = ["legacy", "native", "preview", "other", "future-private-code", "__proto__",
             "constructor", "unavailable", None]
    script = (
        f"const {{limitsSourceWords}} = await import({json.dumps(SCREEN.as_uri())});"
        f"console.log(JSON.stringify({json.dumps(codes)}.map(limitsSourceWords)));"
    )
    result = subprocess.run(
        [NODE, "--input-type=module", "-e", script], capture_output=True, text=True, check=True,
        timeout=30,
    )
    assert json.loads(result.stdout) == [
        "Legacy settings", "Native limits", "Native preview", *["Other limits source"] * 6,
    ]
