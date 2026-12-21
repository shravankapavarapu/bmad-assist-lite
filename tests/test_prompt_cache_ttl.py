"""The prompt-cache lifetime switch (speed.prompt_cache_ttl).

A subscription session writes its cache with a one-hour lifetime at twice the
input price. ``speed.prompt_cache_ttl: "5m"`` asks the CLI for five-minute
writes at 1.25x by setting CLAUDE_CODE_PROMPT_CACHE_TTL on the session.
Absent, nothing is passed and the CLI's own default applies.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions

from bmad_assist_lite.core.config import Config, load_config
from bmad_assist_lite.core.exceptions import ConfigError, ProviderError
from bmad_assist_lite.providers.base import PROMPT_CACHE_TTL_ENV, prompt_cache_env
from bmad_assist_lite.providers.claude_sdk import ClaudeSDKProvider
from bmad_assist_lite.providers.result_collector import ResultCollector


def _cfg(ttl: str | None) -> Config:
    data: dict[str, Any] = {"providers": {"master": {"provider": "claude", "model": "opus"}}}
    if ttl is not None:
        data["speed"] = {"prompt_cache_ttl": ttl}
    return load_config(data)


def _captured_options(config: Config) -> ClaudeAgentOptions:
    """Build the SDK options the provider would use, without running the CLI."""
    captured: list[ClaudeAgentOptions] = []

    def _fake_query(*, prompt: str, options: ClaudeAgentOptions):  # type: ignore[no-untyped-def]
        captured.append(options)

        async def _empty():  # type: ignore[no-untyped-def]
            return
            yield  # pragma: no cover

        return _empty()

    with (
        patch("bmad_assist_lite.providers.claude_sdk.query", _fake_query),
        patch.object(ClaudeSDKProvider, "_resolve_cli_path", return_value=None),
        patch("bmad_assist_lite.core.config.get_config", return_value=config),
        contextlib.suppress(ProviderError),
    ):
        asyncio.run(
            ClaudeSDKProvider()._invoke_async_with_collector(
                prompt="hi", model="sonnet", settings=None, cwd=None, collector=ResultCollector()
            )
        )
    assert captured, "query() was never called"
    return captured[0]


@pytest.fixture(autouse=True)
def _no_operator_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(PROMPT_CACHE_TTL_ENV, raising=False)


class TestConfig:
    def test_neg_absent_by_default(self) -> None:
        assert _cfg(None).speed.prompt_cache_ttl is None

    @pytest.mark.parametrize("ttl", ["5m", "1h"])
    def test_both_documented_lifetimes_load(self, ttl: str) -> None:
        assert _cfg(ttl).speed.prompt_cache_ttl == ttl

    def test_neg_any_other_value_is_refused(self) -> None:
        with pytest.raises(ConfigError, match="prompt_cache_ttl"):
            _cfg("10m")


class TestWhatTheSessionReceives:
    def test_neg_absent_setting_passes_nothing(self) -> None:
        assert _captured_options(_cfg(None)).env == {}

    def test_five_minutes_reaches_the_session_environment(self) -> None:
        assert _captured_options(_cfg("5m")).env == {PROMPT_CACHE_TTL_ENV: "5m"}

    def test_one_hour_reaches_the_session_environment(self) -> None:
        assert _captured_options(_cfg("1h")).env == {PROMPT_CACHE_TTL_ENV: "1h"}

    def test_neg_a_value_the_operator_exported_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(PROMPT_CACHE_TTL_ENV, "1h")
        assert _captured_options(_cfg("5m")).env == {}

    def test_neg_never_raises_without_a_config(self) -> None:
        with patch(
            "bmad_assist_lite.core.config.get_config", side_effect=RuntimeError("no config")
        ):
            assert prompt_cache_env() == {}
