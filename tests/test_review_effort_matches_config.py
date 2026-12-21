"""Reviewer lanes run at the effort the config names when the notch is off.

``speed.lean_review`` lowers a code-review lane one effort notch, so a seat
configured at xhigh runs at high. ``speed.lean_review_effort_notch`` turns the
lowering off alone and keeps the rest of lean review.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from bmad_assist_lite.core.config import load_config
from bmad_assist_lite.core.state import State
from bmad_assist_lite.loop.handlers.code_review import CodeReviewHandler


def _config(**speed: Any) -> Any:
    return load_config(
        {
            "providers": {
                "master": {"provider": "claude", "model": "opus", "effort": "high"},
                "multi": [
                    {"provider": "claude", "model": "sonnet", "effort": "xhigh"},
                    {"provider": "codex", "model": "gpt", "effort": "high"},
                ],
            },
            "ac_audit": {"enabled": False, "auto": False},
            "speed": speed,
        }
    )


def _lanes(config: Any, tmp_path: Path) -> list[dict[str, Any]]:
    handler = CodeReviewHandler(config, tmp_path)
    with (
        patch.object(CodeReviewHandler, "render_prompt", return_value="WF:code-review"),
        patch("bmad_assist_lite.loop.handlers.code_review.git_diff", return_value="diff"),
    ):
        return handler._build_lanes(State(current_epic=5, current_story="5.2"))


def test_neg_by_default_a_lane_runs_one_notch_below_its_config(tmp_path: Path) -> None:
    config = _config()
    assert config.speed.lean_review_effort_notch is True
    assert [lane["effort"] for lane in _lanes(config, tmp_path)] == ["high", "medium"]


def test_notch_off_runs_each_lane_at_its_configured_effort(tmp_path: Path) -> None:
    lanes = _lanes(_config(lean_review_effort_notch=False), tmp_path)
    assert [lane["effort"] for lane in lanes] == ["xhigh", "high"]


def test_notch_off_keeps_the_lean_review_prompt(tmp_path: Path) -> None:
    with_notch = _lanes(_config(), tmp_path)
    without_notch = _lanes(_config(lean_review_effort_notch=False), tmp_path)
    assert without_notch[0]["prompt"] == with_notch[0]["prompt"]
    assert "<lean-review>" in without_notch[0]["prompt"]


def test_lean_review_off_never_lowers_effort(tmp_path: Path) -> None:
    lanes = _lanes(_config(lean_review=False), tmp_path)
    assert [lane["effort"] for lane in lanes] == ["xhigh", "high"]
