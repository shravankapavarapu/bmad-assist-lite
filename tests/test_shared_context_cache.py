"""The story-independent context files ride a cached system prompt.

``speed.shared_context_cache`` moves the architecture documents out of each
compiled prompt and into one block that names no path, so every story of an
epic sends the same bytes and the provider's prompt cache serves them.
"""

import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from bmad_assist_lite.compiler.output import generate_output, hoist_shared_context
from bmad_assist_lite.compiler.types import CompiledWorkflow
from bmad_assist_lite.core.config import load_config
from bmad_assist_lite.core.paths import init_paths
from bmad_assist_lite.providers.base import ProviderResult
from bmad_assist_lite.providers.claude_sdk import ClaudeSDKProvider
from bmad_assist_lite.providers.codex import CodexProvider

_MASTER = {"provider": "claude", "model": "opus"}
_ARCH = "# Port contract\n\nA table.\n\nA literal ]]> inside the text.\n"


def _prompt(root: Path, files: dict[str, str]) -> str:
    compiled = CompiledWorkflow(
        workflow_name="code-review",
        mission="Review the story.",
        context="",
        variables={},
        instructions="# Do the review",
        output_template="",
    )
    return generate_output(compiled, root, files).xml


def _files(root: Path, *, arch: str = _ARCH) -> dict[str, str]:
    return {
        str(root / "project_context"): "Project facts.",
        str(root / "architecture_file"): arch,
        str(root / "epic_file"): "Epic slice for this story.",
        str(root / "story_file"): "The story.",
    }


def _config(*, enabled: bool) -> Any:
    return load_config(
        {"providers": {"master": _MASTER}, "speed": {"shared_context_cache": enabled}}
    )


def _handler(cfg: Any, root: Path) -> Any:
    from bmad_assist_lite.loop.handlers.code_review import CodeReviewHandler

    return CodeReviewHandler(cfg, root)


class TestHoist:
    def test_moves_the_document_and_leaves_a_pointer(self, tmp_path: Path) -> None:
        prompt = _prompt(tmp_path, _files(tmp_path))
        lean, shared = hoist_shared_context(prompt)

        assert shared is not None
        assert "# Port contract" in shared
        assert "# Port contract" not in lean
        assert 'inside <shared-context name="architecture_file">' in lean
        assert "Epic slice for this story." in lean
        assert "The story." in lean

    def test_both_halves_stay_well_formed_and_keep_the_text(self, tmp_path: Path) -> None:
        prompt = _prompt(tmp_path, _files(tmp_path))
        lean, shared = hoist_shared_context(prompt)

        ET.fromstring(lean)
        assert shared is not None
        assert ET.fromstring(shared).text == _ARCH

    def test_block_is_identical_across_worktrees(self, tmp_path: Path) -> None:
        one, two = tmp_path / "story-1", tmp_path / "story-2"
        _, shared_one = hoist_shared_context(_prompt(one, _files(one)))
        _, shared_two = hoist_shared_context(_prompt(two, _files(two)))

        assert shared_one is not None
        assert shared_one == shared_two
        assert "story-1" not in shared_one

    def test_prompt_without_the_document_is_unchanged(self, tmp_path: Path) -> None:
        files = _files(tmp_path)
        del files[str(tmp_path / "architecture_file")]
        prompt = _prompt(tmp_path, files)

        assert hoist_shared_context(prompt) == (prompt, None)

    def test_a_second_copy_leaves_the_prompt_unchanged(self, tmp_path: Path) -> None:
        files = _files(tmp_path)
        files[str(tmp_path / "other" / "architecture_file")] = "A second copy."
        prompt = _prompt(tmp_path, files)

        assert hoist_shared_context(prompt) == (prompt, None)


class TestHandlerGate:
    def test_on_by_default(self, tmp_path: Path) -> None:
        cfg = load_config({"providers": {"master": _MASTER}})
        assert cfg.speed.shared_context_cache is True

    def test_flag_off_leaves_prompt_and_system_prompt(self, tmp_path: Path) -> None:
        init_paths(tmp_path)
        prompt = _prompt(tmp_path, _files(tmp_path))
        handler = _handler(_config(enabled=False), tmp_path)

        assert handler.with_shared_context(prompt, "brief", ClaudeSDKProvider()) == (
            prompt,
            "brief",
        )

    def test_provider_that_ignores_system_prompts_keeps_the_document(
        self, tmp_path: Path
    ) -> None:
        init_paths(tmp_path)
        prompt = _prompt(tmp_path, _files(tmp_path))
        handler = _handler(_config(enabled=True), tmp_path)

        assert handler.with_shared_context(prompt, None, CodexProvider()) == (prompt, None)
        # A mock answers any attribute with a truthy mock; only a real True counts.
        assert handler.with_shared_context(prompt, None, MagicMock()) == (prompt, None)

    def test_claude_gets_the_lean_prompt_and_the_block(self, tmp_path: Path) -> None:
        init_paths(tmp_path)
        prompt = _prompt(tmp_path, _files(tmp_path))
        handler = _handler(_config(enabled=True), tmp_path)

        lean, system = handler.with_shared_context(prompt, None, ClaudeSDKProvider())

        assert "# Port contract" not in lean
        assert system is not None and system.startswith(
            '<shared-context name="architecture_file">'
        )

    def test_shared_block_precedes_the_story_specific_system_prompt(
        self, tmp_path: Path
    ) -> None:
        init_paths(tmp_path)
        prompt = _prompt(tmp_path, _files(tmp_path))
        handler = _handler(_config(enabled=True), tmp_path)

        _, system = handler.with_shared_context(
            prompt, "<epic-knowledge>notes</epic-knowledge>", ClaudeSDKProvider()
        )

        assert system is not None
        assert system.index("<shared-context") < system.index("<epic-knowledge>")

    def test_master_call_sends_the_lean_prompt(self, tmp_path: Path) -> None:
        init_paths(tmp_path)
        prompt = _prompt(tmp_path, _files(tmp_path))
        handler = _handler(_config(enabled=True), tmp_path)
        provider = MagicMock()
        provider.provider_name = "claude"
        provider.default_model = "opus"
        provider.supports_system_prompt = True
        provider.invoke.return_value = ProviderResult(
            stdout="ok", stderr="", exit_code=0, duration_ms=1, model="opus", command=("claude",)
        )
        handler.get_provider = lambda: provider  # type: ignore[method-assign]

        handler.invoke_provider(prompt, allowed_tools=[])

        sent_prompt = provider.invoke.call_args.args[0]
        sent_system = provider.invoke.call_args.kwargs["system_prompt"]
        assert "# Port contract" not in sent_prompt
        assert "# Port contract" in sent_system
