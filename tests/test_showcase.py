"""Smoke test for the fake-repo showcase in examples/showcase/."""

from __future__ import annotations

import importlib.util
from pathlib import Path

SHOWCASE_PATH = Path(__file__).resolve().parent.parent / "examples" / "showcase" / "run_showcase.py"


def _load_showcase():
    spec = importlib.util.spec_from_file_location("glassbox_showcase", SHOWCASE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_fake_repo_showcase_detects_poisoning_bugs_diff_and_replay(tmp_path: Path) -> None:
    mod = _load_showcase()
    pages_dir = tmp_path / "pages"
    summary = mod.run_showcase(trace_dir=tmp_path / "traces", export_pages=pages_dir, quiet=True)

    assert summary["poisoned_check_exit"] == 1
    assert "lint_tool_poisoning" in summary["poisoned_check_output"]
    assert "lint_tool_drift" in summary["poisoned_check_output"]
    assert summary["probe_exit"] == 1
    assert "BUG" in summary["probe_output"]
    assert summary["clean_check_exit"] == 0
    assert summary["diff_exit"] == 0
    assert summary["replay_exit"] == 0
    assert summary["replay_responses"] == 2
    assert summary["bundle_exit"] == 0
    assert summary["secret_redacted"] is True
    for html_name in (
        "index.html",
        "security-private-key-demo.html",
        "probe-bug-finder-demo.html",
        "diff-before-after-demo.html",
        "hpc-flight-recorder-demo.html",
    ):
        assert (pages_dir / html_name).is_file()
