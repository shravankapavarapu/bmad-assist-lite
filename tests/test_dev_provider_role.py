"""The dedicated dev_story provider role (providers.dev).

A bake-off on 2026-12-15 found a cheaper model at a higher effort building as
well as the master at about half the cost. This role puts that model on the
build alone: the acceptance audit, the review fixers and every judging seat
keep the master. Absent, behaviour must be byte-identical to before.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from bmad_assist_lite.core.config import load_config, self_review_warning
from bmad_assist_lite.loop.handlers.dev_story import DevStoryHandler

BASE: dict[str, Any] = {
    "providers": {
        "master": {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"},
        "multi": [{"provider": "claude", "model": "claude-opus-5-5", "effort": "xhigh"}],
    },
}


def _with_dev(**seat: Any) -> dict[str, Any]:
    config = json.loads(json.dumps(BASE))
    config["providers"]["dev"] = {
        "provider": "claude",
        "model": "claude-sonnet-5-5",
        "effort": "xhigh",
        **seat,
    }
    return config


class _RecordingProvider:
    provider_name = "recording"
    default_model = None
    supports_system_prompt = False

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def invoke(self, prompt: str, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "result"


class TestDevRoleResolution:
    def test_neg_absent_role_resolves_the_master(self, tmp_path: Path) -> None:
        config = load_config(BASE)
        assert config.providers.dev is None
        handler = DevStoryHandler(config, tmp_path)
        assert handler.get_model() == "claude-opus-5-5"
        assert handler.get_provider().provider_name == "claude"

    def test_configured_role_resolves_its_own_model(self, tmp_path: Path) -> None:
        handler = DevStoryHandler(load_config(_with_dev()), tmp_path)
        assert handler.get_model() == "claude-sonnet-5-5"

    def test_configured_role_resolves_its_own_provider(self, tmp_path: Path) -> None:
        handler = DevStoryHandler(load_config(_with_dev(provider="codex", model="gpt-6")), tmp_path)
        assert handler.get_provider().provider_name == "codex"
        assert handler.get_model() == "gpt-6"

    def test_neg_a_retry_does_not_move_back_to_the_master(self, tmp_path: Path) -> None:
        handler = DevStoryHandler(load_config(_with_dev()), tmp_path)
        assert handler.get_model(attempt=2) == "claude-sonnet-5-5"

    def test_role_model_and_effort_reach_the_provider(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        provider = _RecordingProvider()
        handler = DevStoryHandler(load_config(_with_dev()), tmp_path)
        monkeypatch.setattr(handler, "get_provider", lambda: provider)
        handler.invoke_provider("build it")
        assert provider.calls[0]["model"] == "claude-sonnet-5-5"
        assert provider.calls[0]["effort"] == "xhigh"

    def test_call_site_effort_outranks_the_role(self, tmp_path: Path, monkeypatch: Any) -> None:
        provider = _RecordingProvider()
        handler = DevStoryHandler(load_config(_with_dev()), tmp_path)
        monkeypatch.setattr(handler, "get_provider", lambda: provider)
        handler.invoke_provider("build it", effort="low")
        assert provider.calls[0]["effort"] == "low"

    def test_neg_absent_role_sends_the_master_effort(
        self, tmp_path: Path, monkeypatch: Any
    ) -> None:
        provider = _RecordingProvider()
        handler = DevStoryHandler(load_config(BASE), tmp_path)
        monkeypatch.setattr(handler, "get_provider", lambda: provider)
        handler.invoke_provider("build it")
        assert provider.calls[0]["model"] == "claude-opus-5-5"
        assert provider.calls[0]["effort"] == "high"


class TestDevRoleReachesNoOtherPhase:
    def test_judging_and_fixing_seats_keep_the_master(self, tmp_path: Path) -> None:
        from bmad_assist_lite.loop.handlers.code_review_synthesis import (
            CodeReviewSynthesisHandler,
        )
        from bmad_assist_lite.loop.handlers.create_story import CreateStoryHandler
        from bmad_assist_lite.loop.handlers.fix_review import FixReviewHandler

        config = load_config(_with_dev())
        for handler_class in (CodeReviewSynthesisHandler, FixReviewHandler, CreateStoryHandler):
            handler = handler_class(config, tmp_path)
            assert handler.get_model() == "claude-opus-5-5", handler_class.__name__

    def test_the_acceptance_audit_seat_is_still_the_master(self) -> None:
        config = load_config(_with_dev())
        assert config.providers.master.model == "claude-opus-5-5"
        assert config.providers.master.effort == "high"


class TestSelfReviewWithADevRole:
    def test_master_model_reviewer_is_independent_of_a_different_builder(self) -> None:
        """Opus reviewing a Sonnet build is not self-review, though Opus is the master."""
        assert self_review_warning(load_config(_with_dev()), phase="code_review") is None

    def test_neg_reviewer_identical_to_the_builder_warns(self) -> None:
        config = _with_dev()
        config["providers"]["multi"] = [
            {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "high"}
        ]
        warning = self_review_warning(load_config(config), phase="code_review")
        assert warning is not None
        assert "providers.dev" in warning

    def test_one_independent_reviewer_is_enough(self) -> None:
        config = _with_dev()
        config["providers"]["multi"].append(
            {"provider": "claude", "model": "claude-sonnet-5-5", "effort": "high"}
        )
        assert self_review_warning(load_config(config), phase="code_review") is None

    def test_the_story_check_still_compares_with_the_master(self) -> None:
        """The master wrote the story, so a master-model validator is self-review."""
        assert self_review_warning(load_config(_with_dev()), phase="validate_story") is not None

    def test_neg_without_a_dev_role_the_warning_is_unchanged(self) -> None:
        assert self_review_warning(load_config(BASE), phase="code_review") is not None
