"""Claude Agent SDK-based provider implementation.

Implements the BaseProvider Template Method contract (Story 7.3):
- _do_invoke() feeds a ResultCollector during async streaming
- _cleanup() terminates orphan claude processes on timeout
- invoke() is inherited from BaseProvider (not overridden)
"""

import asyncio
import contextlib
import json
import logging
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any

import claude_agent_sdk as _claude_agent_sdk
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    CLINotFoundError,
    ProcessError,
    ResultMessage,
    TextBlock,
    query,
)

from bmad_assist_lite.core.exceptions import ProviderError, ProviderExitCodeError
from bmad_assist_lite.providers._windows import is_pid_alive, terminate_process
from bmad_assist_lite.providers.base import (
    MIN_USEFUL_RESPONSE_CHARS,
    BaseProvider,
    ExitStatus,
    ProviderResult,
    is_hermetic,
    prompt_cache_env,
    resolve_cli_path,
    validate_settings_file,
)
from bmad_assist_lite.providers.result_collector import CallMetrics, ResultCollector

logger = logging.getLogger(__name__)

# Optional SDK content-block types, used only by the forensic dev-stream capture
# (forensics.capture_stream). Resolved defensively via getattr so a future SDK
# that drops one leaves a None sentinel — whose isinstance check is then skipped
# — rather than breaking import of this module, which every provider call needs.
_ThinkingBlock: Any = getattr(_claude_agent_sdk, "ThinkingBlock", None)
_ToolUseBlock: Any = getattr(_claude_agent_sdk, "ToolUseBlock", None)
_ToolResultBlock: Any = getattr(_claude_agent_sdk, "ToolResultBlock", None)
_UserMessage: Any = getattr(_claude_agent_sdk, "UserMessage", None)
_HookMatcher: Any = getattr(_claude_agent_sdk, "HookMatcher", None)

# One stream message per tool result, and the SDK refuses a message larger than
# its buffer. An image read with the Read tool travels base64-encoded and the
# result line carries it twice, so a 390 KB screenshot already makes a line over
# 1 MB (webdozo-studio epic 20, 2026-11-19: two phases died reading full-page
# screenshot baselines). Three guards follow from that incident:
#   - the buffer is raised to 32 MB, as a ceiling only;
#   - a Read of an image file above _IMAGE_READ_CAP_BYTES is refused before it
#     runs, with a reason that tells the agent what to do instead;
#   - any tool result whose content passes _TOOL_RESULT_WARN_CHARS is logged, so
#     the next oversized source is named in the run log, not found by a crash.
# The warn threshold is half of 1 MB because the line holds the content twice.
_STREAM_BUFFER_BYTES = 32 * 1024 * 1024
_IMAGE_READ_CAP_BYTES = 300 * 1024
_TOOL_RESULT_WARN_CHARS = 512 * 1024
_IMAGE_SUFFIXES: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
)

SUPPORTED_MODELS: frozenset[str] = frozenset({"opus", "sonnet", "haiku"})

# claude-agent-sdk >= 0.2.x escalation quirk: when the CLI emits a result with
# is_error=true but subtype="success" and an empty errors array, then exits
# non-zero, the SDK builds the message
# f"Claude Code returned an error result: {subtype}" and re-raises it as a bare
# Exception (claude_agent_sdk/_internal/query.py:340-344, 851-852). The turn
# actually succeeded; the non-zero process exit is ancillary. Genuine failures
# carry a different subtype (e.g. error_max_turns) or joined error messages, so
# matching the prefix AND requiring the subtype to be exactly "success" keeps
# this narrow and lets real errors propagate.
_SDK_ERROR_RESULT_PREFIX = "Claude Code returned an error result:"
_SDK_BENIGN_SUCCESS_SUBTYPE = "success"


async def _refuse_oversized_image_read(
    input_data: Any, tool_use_id: str | None, context: Any
) -> dict[str, Any]:
    """PreToolUse hook: deny a Read of an image file above the size cap.

    Returns an empty dict (no opinion, the read proceeds) for every other call
    and whenever the file cannot be measured: this guard must never be the
    reason a normal read fails.
    """
    try:
        if input_data.get("tool_name") != "Read":
            return {}
        raw_path = (input_data.get("tool_input") or {}).get("file_path")
        if not isinstance(raw_path, str) or not raw_path:
            return {}
        path = Path(raw_path)
        if not path.is_absolute():
            path = Path(input_data.get("cwd") or ".") / path
        if path.suffix.lower() not in _IMAGE_SUFFIXES:
            return {}
        size = path.stat().st_size
    except Exception as e:
        logger.debug("Image read guard could not measure the file (%s); allowing.", e)
        return {}
    if size <= _IMAGE_READ_CAP_BYTES:
        return {}
    logger.warning(
        "Refused a Read of %s (%d KB): an image over %d KB makes a stream message "
        "large enough to end the phase.",
        path,
        size // 1024,
        _IMAGE_READ_CAP_BYTES // 1024,
    )
    reason = (
        f"{path.name} is {size // 1024} KB. Reading an image over "
        f"{_IMAGE_READ_CAP_BYTES // 1024} KB can end this session, so the read was "
        "refused. To look at it, write a downscaled or cropped copy under that size "
        "to a temporary path and read the copy. To compare it with another image, "
        "use a command that reports the difference instead of reading either file."
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _image_read_hooks() -> dict[Any, Any] | None:
    """Hook table that installs the image read guard, or None on an SDK without hooks."""
    if _HookMatcher is None:
        return None
    return {"PreToolUse": [_HookMatcher(matcher="Read", hooks=[_refuse_oversized_image_read])]}


def _warn_on_large_tool_results(message: Any) -> None:
    """Log each tool result on a user message whose content is large enough to matter.

    Best-effort instrumentation: any unexpected message shape is ignored.
    """
    if _ToolResultBlock is None:
        return
    try:
        content = getattr(message, "content", None)
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, _ToolResultBlock):
                continue
            body = getattr(block, "content", None)
            chars = len(body) if isinstance(body, str) else len(json.dumps(body))
            if chars > _TOOL_RESULT_WARN_CHARS:
                logger.warning(
                    "Tool result %s carried %d KB of content; its stream message is "
                    "likely over 1 MB. Find what produced it before the next run.",
                    getattr(block, "tool_use_id", "?"),
                    chars // 1024,
                )
    except Exception as e:
        logger.debug("Could not size a tool result (%s).", e)


def _is_benign_success_error(exc: Exception) -> bool:
    """Return True if exc is the SDK's benign "error result: success" escalation.

    Only matches when the trailing subtype is exactly "success"; any other
    subtype (real error) or joined error message does not match, so genuine
    failures are never swallowed.
    """
    message = str(exc).strip()
    if not message.startswith(_SDK_ERROR_RESULT_PREFIX):
        return False
    subtype = message[len(_SDK_ERROR_RESULT_PREFIX) :].strip()
    return subtype == _SDK_BENIGN_SUCCESS_SUBTYPE


# ============================================================================
# Per-call metric capture
# ============================================================================


# Token keys read out of the raw ``usage`` dict, in lookup order. The CLI passes
# ``usage`` through verbatim from the API, which is snake_case; the camelCase
# spellings mirror the SDK's ``ModelUsage`` TypedDict and are accepted
# defensively in case the CLI ever forwards that shape here instead.
_USAGE_TOKEN_KEYS: dict[str, tuple[str, ...]] = {
    "input_tokens": ("input_tokens", "inputTokens"),
    "output_tokens": ("output_tokens", "outputTokens"),
    "cache_read_tokens": ("cache_read_input_tokens", "cacheReadInputTokens"),
    "cache_creation_tokens": ("cache_creation_input_tokens", "cacheCreationInputTokens"),
}


def _empty_tokens() -> dict[str, int | None]:
    """Return the token map with every entry unavailable."""
    return dict.fromkeys(_USAGE_TOKEN_KEYS, None)


def _read_attr(message: ResultMessage, name: str) -> object:
    """Return ``message.name``, degrading to None and a WARNING if access raises.

    Attribute access is the one step that can fail before any type check runs
    (a hostile or incompatible envelope may raise from a property), so it is
    isolated per field: one unreadable attribute must not cost the others.

    Args:
        message: The SDK result envelope.
        name: The attribute to read.

    Returns:
        The attribute value, or None if it could not be read.

    """
    try:
        return getattr(message, name)
    except Exception as e:
        logger.warning(
            "Claude SDK result field %r could not be read (%s); that metric is "
            "unavailable for this call.",
            name,
            e,
        )
        return None


def _as_int(value: object, field: str) -> int | None:
    """Return value as an int, or None with a WARNING if it is not a plain integer.

    Args:
        value: The candidate value, of unknown type.
        field: The field name, for the warning.

    Returns:
        The integer value, or None. Booleans are rejected — ``True`` is not a
        token count. A value of None means "not supplied" and is not warned
        about; any other unusable shape is a coercion failure and is warned
        about, so a dropped metric is never silent.

    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        logger.warning(
            "Claude SDK metric %r is %s, not an integer; it is unavailable for this call.",
            field,
            type(value).__name__,
        )
        return None
    return value


def _as_float(value: object, field: str) -> float | None:
    """Return value as a finite float, or None with a WARNING otherwise.

    Args:
        value: The candidate value, of unknown type.
        field: The field name, for the warning.

    Returns:
        The float value, or None. Booleans, non-numerics, values too large to
        convert, and non-finite results (``inf`` / ``nan``) are all rejected —
        a non-finite value corrupts an aggregate worse than the ``0`` that the
        None-never-zero rule exists to prevent. Only None passes silently.

    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        logger.warning(
            "Claude SDK metric %r is %s, not numeric; it is unavailable for this call.",
            field,
            type(value).__name__,
        )
        return None
    try:
        coerced = float(value)
    except Exception as e:
        logger.warning(
            "Claude SDK metric %r could not be converted to a float (%s); it is "
            "unavailable for this call.",
            field,
            e,
        )
        return None
    if not math.isfinite(coerced):
        logger.warning(
            "Claude SDK metric %r is non-finite (%r); it is unavailable for this call.",
            field,
            coerced,
        )
        return None
    return coerced


def _as_str(value: object, field: str) -> str | None:
    """Return value as a str, or None with a WARNING if it is not one.

    Args:
        value: The candidate value, of unknown type.
        field: The field name, for the warning.

    Returns:
        The string value, or None. Only None passes silently.

    """
    if value is None:
        return None
    if not isinstance(value, str):
        logger.warning(
            "Claude SDK metric %r is %s, not a string; it is unavailable for this call.",
            field,
            type(value).__name__,
        )
        return None
    return value


def _describe_keys(usage: dict[Any, Any]) -> list[str]:
    """Return the payload's keys as sorted reprs.

    Sorting the keys directly raises ``TypeError`` on a payload with mixed key
    types, which would abort the extraction the warning exists to describe.
    Sorting their reprs is total.

    Args:
        usage: The usage payload.

    Returns:
        The keys, rendered and sorted.

    """
    return sorted(repr(key) for key in usage)


def _extract_usage_tokens(usage: object) -> dict[str, int | None]:
    """Read every known token count out of a raw ``usage`` payload.

    Args:
        usage: The ``ResultMessage.usage`` value, of unknown shape.

    Returns:
        A map of ``_USAGE_TOKEN_KEYS`` names to counts, None where unavailable.
        Each key is read independently: one unusable count never discards the
        others.

    """
    tokens = _empty_tokens()
    if usage is None:
        return tokens
    if not isinstance(usage, dict):
        logger.warning(
            "Claude SDK usage payload is %s, not a dict; token metrics for this "
            "call are unavailable.",
            type(usage).__name__,
        )
        return tokens

    for field, aliases in _USAGE_TOKEN_KEYS.items():
        for alias in aliases:
            if alias in usage:
                tokens[field] = _as_int(usage[alias], alias)
                break

    if tokens["input_tokens"] is None or tokens["output_tokens"] is None:
        logger.warning(
            "Claude SDK usage payload lacks usable prompt/completion token counts "
            "(keys=%s); those token metrics for this call are unavailable.",
            _describe_keys(usage),
        )
    return tokens


def _extract_usage_tokens_safe(usage: object) -> dict[str, int | None]:
    """Call :func:`_extract_usage_tokens`, degrading to an empty map on any error.

    Last-resort backstop for a payload hostile enough to raise from ``in`` or
    iteration. Losing the token counts is acceptable; failing the invocation is
    not.

    Args:
        usage: The ``ResultMessage.usage`` value, of unknown shape.

    Returns:
        The token map, all-None if extraction raised.

    """
    try:
        return _extract_usage_tokens(usage)
    except Exception as e:
        logger.warning("Failed to extract Claude SDK usage tokens: %s", e)
        return _empty_tokens()


def _extract_metrics(message: ResultMessage | None) -> CallMetrics:
    """Extract per-call metrics from a ``ResultMessage`` without ever raising.

    Instrumentation must not be able to fail a real invocation, so every
    unexpected shape — an attribute that raises, a non-dict ``usage``, absent or
    non-numeric token keys, an unconvertible or non-finite cost — degrades to
    ``None`` **and** a WARNING rather than propagating. A value the provider
    simply did not supply (``None``) is not a failure and is not warned about.

    Every field is read independently, so one malformed value costs only itself:
    a bad ``total_cost_usd`` must not take the token counts down with it.

    The guarantee is made structural by a top-level ``except``. Every input
    reachable today is already caught by an inner guard (``_read_attr`` per
    attribute, ``_extract_usage_tokens_safe`` around the token path), so the
    backstop is unreachable on current code. It exists for the next field read
    added here: a read placed outside those helpers would otherwise propagate and
    fail a real invocation, contradicting the guarantee above. Fields gathered
    before such a raise are still returned — a partial metric set beats none.

    When a stream carries more than one ``ResultMessage``, the **first** is the
    one extracted here — see :meth:`_invoke_async_with_collector`.

    Args:
        message: The terminal result message from the SDK stream, or None when
            the stream carried no result envelope.

    Returns:
        The extracted metrics, with None for anything unavailable.

    """
    if message is None:
        return CallMetrics()

    tokens = _empty_tokens()
    api_duration_ms: int | None = None
    total_cost_usd: float | None = None
    session_id: str | None = None

    try:
        tokens = _extract_usage_tokens_safe(_read_attr(message, "usage"))
        api_duration_ms = _as_int(_read_attr(message, "duration_api_ms"), "duration_api_ms")
        total_cost_usd = _as_float(_read_attr(message, "total_cost_usd"), "total_cost_usd")
        session_id = _as_str(_read_attr(message, "session_id"), "session_id")
    except Exception as e:
        logger.warning(
            "Claude SDK metric extraction raised past its inner guards (%s); "
            "reporting only the metrics gathered before the failure. This means a "
            "field is being read outside a guarded helper — fix that read.",
            e,
        )

    return CallMetrics(
        api_duration_ms=api_duration_ms,
        input_tokens=tokens["input_tokens"],
        output_tokens=tokens["output_tokens"],
        cache_read_tokens=tokens["cache_read_tokens"],
        cache_creation_tokens=tokens["cache_creation_tokens"],
        total_cost_usd=total_cost_usd,
        session_id=session_id,
    )


def _format_metric_suffix(metrics: CallMetrics) -> str:
    """Render the available metrics as a log suffix.

    Args:
        metrics: The captured metrics.

    Returns:
        A leading-comma suffix such as ``", input_tokens=10"``, or an empty
        string when no metric was captured.

    """
    parts: list[str] = []
    if metrics.api_duration_ms is not None:
        parts.append(f"api_duration={metrics.api_duration_ms}ms")
    if metrics.input_tokens is not None:
        parts.append(f"input_tokens={metrics.input_tokens}")
    if metrics.output_tokens is not None:
        parts.append(f"output_tokens={metrics.output_tokens}")
    if metrics.cache_read_tokens is not None:
        parts.append(f"cache_read_tokens={metrics.cache_read_tokens}")
    if metrics.cache_creation_tokens is not None:
        parts.append(f"cache_creation_tokens={metrics.cache_creation_tokens}")
    if metrics.total_cost_usd is not None:
        parts.append(f"cost_usd={metrics.total_cost_usd:.6f}")
    return ", " + ", ".join(parts) if parts else ""


class _StreamCapture:
    """Best-effort forensic capture of a provider call's turn-by-turn stream.

    Writes one JSONL line per content block — assistant ``text`` / ``thinking`` /
    ``tool_use`` blocks and user ``tool_result`` blocks — flushing per line so a
    call cancelled by the timeout still leaves a partial artifact on disk.

    Capture is purely additive instrumentation and MUST never fail or slow the
    provider call it observes, so every operation swallows its own exceptions.
    A file that cannot be opened disables capture silently (all methods no-op).
    ``tool_result`` content is *not* stored — it is model input (often huge Read
    output), so only its character count and error flag are recorded.
    """

    def __init__(self, path: Path) -> None:
        """Open ``path`` for capture, truncating it (artifact = last attempt)."""
        self._fh: Any = None
        self._seq = 0
        self._turn = 0
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = path.open("w", encoding="utf-8")
        except Exception as e:
            logger.warning(
                "Dev-stream forensic capture disabled: could not open %s (%s).", path, e
            )
            self._fh = None

    def _emit(self, record: dict[str, Any]) -> None:
        """Write one JSONL line and flush; disable capture on any write failure."""
        fh = self._fh
        if fh is None:
            return
        try:
            fh.write(json.dumps(record, ensure_ascii=False))
            fh.write("\n")
            fh.flush()
        except Exception as e:
            logger.warning(
                "Dev-stream forensic capture write failed (%s); disabling capture.", e
            )
            self.close()

    def record_assistant(self, message: Any) -> None:
        """Append the assistant turn's text/thinking/tool_use blocks, in order."""
        if self._fh is None:
            return
        self._turn += 1
        try:
            blocks = list(getattr(message, "content", None) or [])
        except Exception as e:  # pragma: no cover - hostile content attribute
            logger.debug("Dev-stream capture could not read assistant content (%s).", e)
            return
        for block in blocks:
            try:
                record = self._assistant_record(block)
            except Exception as e:  # pragma: no cover - hostile block shape
                logger.debug("Dev-stream capture skipped an assistant block (%s).", e)
                continue
            if record is not None:
                self._emit(record)
                self._seq += 1

    def _assistant_record(self, block: Any) -> dict[str, Any] | None:
        """Build the JSONL record for one assistant block, or None to skip it."""
        if isinstance(block, TextBlock):
            text = block.text
            return {
                "seq": self._seq,
                "turn": self._turn,
                "role": "assistant",
                "kind": "text",
                "chars": len(text),
                "text": text,
            }
        if _ThinkingBlock is not None and isinstance(block, _ThinkingBlock):
            thinking = block.thinking
            return {
                "seq": self._seq,
                "turn": self._turn,
                "role": "assistant",
                "kind": "thinking",
                "chars": len(thinking),
                "text": thinking,
            }
        if _ToolUseBlock is not None and isinstance(block, _ToolUseBlock):
            payload = json.dumps(block.input)
            return {
                "seq": self._seq,
                "turn": self._turn,
                "role": "assistant",
                "kind": "tool_use",
                "name": block.name,
                "chars": len(payload),
                "input": block.input,
            }
        return None

    def record_user(self, message: Any) -> None:
        """Append the user turn's tool_result blocks (char count + is_error only)."""
        if self._fh is None or _ToolResultBlock is None:
            return
        try:
            content = getattr(message, "content", None)
        except Exception as e:  # pragma: no cover - hostile content attribute
            logger.debug("Dev-stream capture could not read user content (%s).", e)
            return
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, _ToolResultBlock):
                continue
            try:
                record = self._tool_result_record(block)
            except Exception as e:  # pragma: no cover - hostile block shape
                logger.debug("Dev-stream capture skipped a tool_result block (%s).", e)
                continue
            self._emit(record)
            self._seq += 1

    def _tool_result_record(self, block: Any) -> dict[str, Any]:
        """Build the JSONL record for one tool_result block (no content stored)."""
        content = getattr(block, "content", None)
        chars = len(content) if isinstance(content, str) else len(json.dumps(content))
        is_error = getattr(block, "is_error", None)
        return {
            "seq": self._seq,
            "turn": self._turn,
            "role": "user",
            "kind": "tool_result",
            "chars": chars,
            "is_error": is_error if isinstance(is_error, bool) else None,
        }

    def close(self) -> None:
        """Close the capture file, swallowing any error. Idempotent."""
        fh = self._fh
        self._fh = None
        if fh is not None:
            with contextlib.suppress(Exception):  # best-effort close
                fh.close()


class ClaudeSDKProvider(BaseProvider):
    """Claude Code SDK-based provider implementation.

    Uses the BaseProvider Template Method: invoke() is inherited and drives the
    full lifecycle (create collector -> _do_invoke() -> handle timeout -> _cleanup()).
    This class only implements the hooks: _do_invoke(), _cleanup(), parse_output(),
    and supports_model().
    """

    supports_system_prompt = True

    def __init__(self) -> None:
        """Initialize provider with PID tracking for orphan cleanup."""
        super().__init__()
        self._current_pid: int | None = None

    @property
    def provider_name(self) -> str:
        """Return the provider identifier string."""
        return "claude"

    @property
    def default_model(self) -> str | None:
        """Return the default model identifier."""
        return "sonnet"

    def supports_model(self, model: str) -> bool:
        """Return True if the model is a known Claude model."""
        return model in SUPPORTED_MODELS or model.startswith("claude-")

    def _resolve_cli_path(self) -> str | None:
        """Resolve the system Claude Code CLI path, best-effort.

        Pointing the SDK at the system ``claude`` CLI (via
        ``ClaudeAgentOptions.cli_path``) avoids the older ``claude.exe`` the SDK
        ships in its ``_bundled`` directory, which has exhibited long-turn
        output truncation. Resolution is best-effort: if no system CLI is found,
        returns ``None`` so the SDK falls back to its bundled binary rather than
        failing the invocation.
        """
        try:
            cli_path = resolve_cli_path(self.provider_name)
            logger.debug("Using system Claude CLI for SDK: %s", cli_path)
            return cli_path
        except ProviderError:
            logger.debug("No system 'claude' CLI resolved; SDK will use its bundled binary.")
            return None

    async def _invoke_async_with_collector(
        self,
        prompt: str,
        model: str,
        settings: Path | None,
        cwd: Path | None,
        collector: ResultCollector,
        allowed_tools: list[str] | None = None,
        effort: str | None = None,
        system_prompt: str | None = None,
        resume: str | None = None,
        stream_capture_path: Path | None = None,
    ) -> str:
        """Stream the SDK query, returning the collected text.

        Metrics are not returned; they are recorded onto ``collector`` the moment
        the terminal envelope arrives, so that a call cancelled by the timeout
        still reports whatever it had learned.

        A well-formed stream carries exactly one ``ResultMessage``. If more than
        one arrives, the **first** is kept and each subsequent one is logged as a
        WARNING naming both: a second envelope is far more likely to be a
        protocol anomaly than a correction, and silently last-wins would swap a
        populated metric set for an empty one.

        Returns:
            The accumulated response text.

        """
        extra_args: dict[str, str | None] = {}
        if effort:
            extra_args["effort"] = effort

        # Hermetic runs decline the *target project's* MCP servers. The SDK
        # turns strict_mcp_config into the CLI's --strict-mcp-config, which
        # admits only servers passed via mcp_servers; that is never populated
        # here, so the flag resolves to "no MCP servers at all". Left False,
        # the CLI loads the target's .mcp.json exactly as it does today.
        hermetic = is_hermetic()

        # Carry the stable context as an *appended* system prompt via a FILE.
        # The SDK maps append to --append-system-prompt (a CLI *argument*), which
        # overflows ARG_MAX for a large block (measured: "[Errno 7] Argument list
        # too long"). --append-system-prompt-file keeps append mode -- Claude
        # Code's default system prompt, and with it the agent/tool behaviour, is
        # preserved -- while the block is read from disk. Cross-call prompt-cache
        # reuse hits on the block's *content* (byte-identical across phases and
        # stories), not on a user-message prefix (measured: a shared user-message
        # prefix with any differing tail misses entirely) and not on the temp
        # path. None => the CLI's default system prompt, unchanged.
        sys_prompt_file: str | None = None
        if system_prompt:
            fd, sys_prompt_file = tempfile.mkstemp(prefix="bmad-sysprompt-", suffix=".txt")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(system_prompt)
            extra_args["append-system-prompt-file"] = sys_prompt_file

        options = ClaudeAgentOptions(
            model=model,
            permission_mode="acceptEdits",
            settings=str(settings) if settings is not None else None,
            cwd=cwd,
            tools=allowed_tools if allowed_tools is not None else None,
            extra_args=extra_args,
            cli_path=self._resolve_cli_path(),
            strict_mcp_config=hermetic,
            resume=resume,
            max_buffer_size=_STREAM_BUFFER_BYTES,
            hooks=_image_read_hooks(),
            env=prompt_cache_env(),
        )
        if hermetic:
            logger.debug("Hermetic run: strict_mcp_config=True, project MCP servers not loaded.")
        if resume:
            logger.info("Claude SDK resuming session %s (reviewer self-resume).", resume)

        result_message: ResultMessage | None = None

        # Forensic dev-stream capture (forensics.capture_stream). None keeps the
        # path below byte-identical to before; capture is additive and never
        # touches the collector or the returned text.
        capture = _StreamCapture(stream_capture_path) if stream_capture_path is not None else None

        try:
            async for message in query(prompt=prompt, options=options):
                if isinstance(message, AssistantMessage):
                    if capture is not None:
                        capture.record_assistant(message)
                    for block in message.content:
                        if isinstance(block, TextBlock):
                            collector.add(block.text)
                elif isinstance(message, ResultMessage):
                    if result_message is None:
                        result_message = message
                        # Record immediately rather than after the loop: if the
                        # stream hangs during teardown (an un-reaped subprocess
                        # is the observed case), wait_for cancels this coroutine
                        # and the local is lost. Only what is on the collector
                        # survives into _handle_timeout().
                        collector.record_metrics(_extract_metrics(message))
                    else:
                        logger.warning(
                            "Claude SDK stream carried more than one ResultMessage "
                            "(keeping session_id=%r, ignoring session_id=%r); a second "
                            "envelope is more likely a protocol anomaly than a "
                            "correction, so the first is kept.",
                            _read_attr(result_message, "session_id"),
                            _read_attr(message, "session_id"),
                        )
                elif _UserMessage is not None and isinstance(message, _UserMessage):
                    # tool_result blocks travel on UserMessage; sized and
                    # captured only, never fed to the collector (they are
                    # model input).
                    _warn_on_large_tool_results(message)
                    if capture is not None:
                        capture.record_user(message)
        except Exception as e:
            # Swallow only the benign "error result: success" escalation, and
            # only when the turn produced a *useful* amount of output. A benign
            # non-zero exit paired with sub-floor output is NOT the 0.2.x
            # completed-turn quirk: it is a starved/truncated turn — a usage- or
            # rate-limit reply (~47 chars in the goal-run11 story-6.5 incident)
            # that must fail loud (→ retry/park) instead of being blessed as a
            # success and committed as if work had happened. The floor is the
            # same MIN_USEFUL_RESPONSE_CHARS the timeout path already uses to
            # separate a useful partial result from noise. Everything else (real
            # SDK errors, CLINotFoundError, empty-output benign quirk) re-raises
            # to the typed handlers in _do_invoke().
            if _is_benign_success_error(e):
                collected = collector.text.strip()
                if len(collected) >= MIN_USEFUL_RESPONSE_CHARS:
                    logger.warning(
                        "Claude SDK reported a non-zero exit with subtype 'success' "
                        "after a completed turn (known CLI/SDK 0.2.x quirk); treating "
                        "%d chars of collected output as success.",
                        len(collector.text),
                    )
                else:
                    logger.error(
                        "Claude SDK reported a non-zero exit with subtype 'success' "
                        "but only %d chars were collected (below the %d-char "
                        "useful-response floor): a starved/truncated turn (likely a "
                        "usage or rate limit), not the 0.2.x completed-turn quirk — "
                        "failing loud instead of treating it as success.",
                        len(collected),
                        MIN_USEFUL_RESPONSE_CHARS,
                    )
                    raise ProviderError(
                        f"Claude SDK returned a truncated turn: {len(collected)} "
                        f"chars, below the {MIN_USEFUL_RESPONSE_CHARS}-char "
                        "useful-response floor (likely a usage or rate limit); "
                        "refusing to treat a starved turn as success."
                    ) from e
            else:
                raise
        finally:
            if capture is not None:
                capture.close()
            if sys_prompt_file:
                try:
                    os.unlink(sys_prompt_file)
                except OSError:
                    logger.debug(
                        "Could not remove temp system-prompt file %s", sys_prompt_file
                    )

        if collector.is_empty:
            raise ProviderError("No response received from SDK")

        return collector.text

    def _do_invoke(
        self,
        prompt: str,
        *,
        collector: ResultCollector,
        model: str | None = None,
        timeout: int = 300,
        settings_file: Path | None = None,
        cwd: Path | None = None,
        allowed_tools: list[str] | None = None,
        effort: str | None = None,
        color_index: int | None = None,
        system_prompt: str | None = None,
        resume: str | None = None,
        stream_capture_path: Path | None = None,
    ) -> ProviderResult:
        """Execute Claude SDK with the given prompt and return the result.

        When ``resume`` is a session id, the SDK continues that conversation
        (``ClaudeAgentOptions.resume``) instead of cold-starting a fresh session,
        so context is not recompiled. The returned result then carries
        ``resumed_session_id``/``session_reused`` for L4 attribution. None
        (default) is the fresh-session path.
        """
        _ = color_index

        if timeout <= 0:
            raise ValueError(f"timeout must be positive, got {timeout}")

        effective_model = model or self.default_model or "sonnet"

        if not self.supports_model(effective_model):
            raise ProviderError(
                f"Unsupported model '{effective_model}' for Claude provider. "
                f"Supported: {', '.join(sorted(SUPPORTED_MODELS))} or claude-* identifiers"
            )

        validated_settings = (
            validate_settings_file(settings_file, self.provider_name, effective_model)
            if settings_file
            else None
        )

        logger.debug(
            "Invoking Claude SDK: model=%s, timeout=%ds, prompt_len=%d",
            effective_model,
            timeout,
            len(prompt),
        )

        start_time = time.monotonic()

        try:
            from bmad_assist_lite.core.async_utils import run_async_in_thread

            response_text = run_async_in_thread(
                asyncio.wait_for(
                    self._invoke_async_with_collector(
                        prompt,
                        effective_model,
                        validated_settings,
                        cwd,
                        collector,
                        allowed_tools,
                        effort,
                        system_prompt,
                        resume,
                        stream_capture_path,
                    ),
                    timeout=timeout,
                )
            )
        except CLINotFoundError as e:
            raise ProviderError("Claude Code not found. Is 'claude' installed and in PATH?") from e
        except ProcessError as e:
            exit_code = e.exit_code if e.exit_code is not None else 1
            stderr = e.stderr or ""
            raise ProviderExitCodeError(
                f"Claude SDK failed with exit code {exit_code}: {stderr[:200]}",
                exit_code=exit_code,
                exit_status=ExitStatus.from_code(exit_code),
                stderr=stderr,
                command=(self.provider_name, model or "default"),
            ) from e
        except (TimeoutError, ProviderError):
            raise
        except Exception as e:
            raise ProviderError(f"Unexpected SDK error: {e}") from e

        duration_ms = int((time.monotonic() - start_time) * 1000)
        # Extracted once, when the envelope arrived. None here means the stream
        # carried no result envelope, which is unavailable — not zero.
        metrics = collector.metrics or CallMetrics()

        logger.info(
            "Claude SDK completed: duration=%dms, response_len=%d%s",
            duration_ms,
            len(response_text),
            _format_metric_suffix(metrics),
        )

        return ProviderResult(
            stdout=response_text,
            stderr="",
            exit_code=0,
            duration_ms=duration_ms,
            model=effective_model,
            command=(self.provider_name, model or "default"),
            provider_session_id=metrics.session_id,
            resumed_session_id=resume,
            session_reused=bool(resume),
            api_duration_ms=metrics.api_duration_ms,
            input_tokens=metrics.input_tokens,
            output_tokens=metrics.output_tokens,
            cache_read_tokens=metrics.cache_read_tokens,
            cache_creation_tokens=metrics.cache_creation_tokens,
            total_cost_usd=metrics.total_cost_usd,
        )

    def _cleanup(self) -> None:
        """Terminate orphan claude process if PID is tracked and alive.

        Best-effort cleanup: if PID cannot be determined or termination fails,
        logs a warning but does not raise. The base class wraps this in try/except
        so exceptions from _cleanup() never mask the original error.
        """
        pid = self._current_pid
        self._current_pid = None

        if pid is None:
            logger.debug(
                "No PID tracked for cleanup — claude process may be orphaned. "
                "The SDK does not expose subprocess PIDs directly."
            )
            return

        if not is_pid_alive(pid):
            logger.debug("Tracked PID %d already terminated, no cleanup needed", pid)
            return

        logger.warning("Terminating orphan claude process PID %d", pid)
        success = terminate_process(pid)
        if not success:
            logger.warning("Failed to terminate claude process PID %d — may be orphaned", pid)

    def parse_output(self, result: ProviderResult) -> str:
        """Extract response text from provider result."""
        return result.stdout.strip()
