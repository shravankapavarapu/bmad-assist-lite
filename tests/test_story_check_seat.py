"""The story check's own lanes (providers.validators).

The story is written by the master and the code by the builder. A code reviewer
that must differ from the builder can be the master's own model, and that model
then also checks the master's story. ``providers.validators`` gives the story
check lanes of its own. Absent, it uses ``providers.multi``, unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from bmad_assist_lite.core.config import load_config, self_review_warning
from bmad_assist_lite.core.state import State
from bmad_assist_lite.loop.handlers.code_review import CodeReviewHandler
from bmad_assist_lite.loop.handlers.validate_story import ValidateStoryHandler
from bmad_assist_lite.providers.base import ProviderResult

BASE: dict[str, Any] = {
    "providers": {
        "master": {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
        "multi": [{"provider": "claude", "model": "claude-opus-5-5", "effort": "high"}],
        "dev": {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "xhigh"},
    },
    "ac_audit": {"enabled": False, "auto": False},
}


def _with_validators(*lanes: dict[str, Any]) -> dict[str, Any]:
    config = json.loads(json.dumps(BASE))
    config["providers"]["validators"] = list(lanes)
    return config


SONNET = {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "xhigh"}


def _run_story_check(tmp_path: Path, config_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Run the story check with a recording provider; return each call's kwargs."""
    provider = MagicMock()
    provider.provider_name = "claude"
    provider.supports_system_prompt = False
    provider.invoke.return_value = ProviderResult(
        stdout="body", stderr="", exit_code=0, duration_ms=1, model="m", command=("claude",)
    )
    provider.parse_output.return_value = "body"
    handler = ValidateStoryHandler(load_config(config_data), tmp_path)
    with (
        patch("bmad_assist_lite.loop.handlers.validate_story.get_provider", return_value=provider),
        patch.object(ValidateStoryHandler, "render_prompt", return_value="PROMPT"),
    ):
        handler.execute(State(current_epic=1, current_story="1.1"))
    return [call.kwargs for call in provider.invoke.call_args_list]


class TestWhichLanesTheStoryCheckRuns:
    def test_neg_absent_seat_uses_the_shared_reviewer_list(self, tmp_path: Path) -> None:
        config = load_config(BASE)
        assert config.providers.validators is None
        assert config.providers.story_validators() == config.providers.multi
        calls = _run_story_check(tmp_path, BASE)
        assert [(c["model"], c["effort"]) for c in calls] == [("claude-opus-5-5", "high")]

    def test_configured_seat_runs_its_own_lanes(self, tmp_path: Path) -> None:
        calls = _run_story_check(tmp_path, _with_validators(SONNET))
        assert [(c["model"], c["effort"]) for c in calls] == [("claude-sonnet-5-5", "xhigh")]

    def test_the_code_review_keeps_the_shared_reviewer_list(self, tmp_path: Path) -> None:
        handler = CodeReviewHandler(load_config(_with_validators(SONNET)), tmp_path)
        with (
            patch.object(CodeReviewHandler, "render_prompt", return_value="WF:code-review"),
            patch("bmad_assist_lite.loop.handlers.code_review.git_diff", return_value="diff"),
        ):
            lanes = handler._build_lanes(State(current_epic=1, current_story="1.1"))
        assert [lane["model"] for lane in lanes] == ["claude-opus-5-5"]


class TestSelfReviewFollowsTheSeat:
    def test_a_different_model_on_the_story_check_is_independent(self) -> None:
        config = load_config(_with_validators(SONNET))
        assert self_review_warning(config, phase="validate_story") is None

    def test_neg_the_masters_model_on_the_story_check_warns(self) -> None:
        opus = {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"}
        warning = self_review_warning(load_config(_with_validators(opus)), phase="validate_story")
        assert warning is not None
        assert "providers.validators" in warning

    def test_neg_an_empty_seat_warns_that_the_master_checks_its_own_story(self) -> None:
        warning = self_review_warning(load_config(_with_validators()), phase="validate_story")
        assert warning is not None
        assert "providers.validators" in warning

    def test_load_time_check_is_quiet_when_both_checks_are_independent(self) -> None:
        """Opus reviews Sonnet's build, Sonnet checks Opus's story: nothing to warn about."""
        assert self_review_warning(load_config(_with_validators(SONNET))) is None

    def test_neg_load_time_check_still_warns_for_the_story_check(self) -> None:
        warning = self_review_warning(load_config(BASE))
        assert warning is not None
        assert "validate_story" in warning

    def test_neg_without_either_seat_the_load_time_warning_is_unchanged(self) -> None:
        legacy = {"providers": {k: v for k, v in BASE["providers"].items() if k != "dev"}}
        warning = self_review_warning(load_config(legacy))
        assert warning is not None
        assert warning.startswith("`providers.multi` contains a reviewer identical to the master")
