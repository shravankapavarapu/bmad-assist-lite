"""Configuration loading for bmad-assist-lite.

2-tier config hierarchy:
1. Global: ~/.bmad-assist-lite/config.yaml (base defaults)
2. Project: {project}/bmad-assist-lite.yaml (project overrides)
"""

import copy
import logging
import os
from enum import StrEnum
from pathlib import Path
from typing import Any, ClassVar, Literal

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from bmad_assist_lite.core.exceptions import ConfigError
from bmad_assist_lite.parallel.config import ParallelConfig
from bmad_assist_lite.validation.findings import Severity

logger = logging.getLogger(__name__)

GLOBAL_CONFIG_PATH: Path = Path.home() / ".bmad-assist-lite" / "config.yaml"
PROJECT_CONFIG_NAME: str = "bmad-assist-lite.yaml"
MAX_CONFIG_SIZE: int = 1_048_576  # 1MB


# ============================================================================
# Config Models
# ============================================================================


class MasterProviderConfig(BaseModel):
    """Configuration for Master LLM provider."""

    model_config = ConfigDict(frozen=True)

    provider: str = Field(..., description="Provider name: claude, codex, cursor, gemini")
    model: str = Field(..., description="Model identifier: sonnet, opus, gemini-2.5-flash, etc.")
    model_name: str | None = Field(None, description="Display name override")
    settings: str | None = Field(None, description="Path to provider settings JSON")
    effort: str | None = Field(
        None,
        description=(
            "Reasoning effort: low|medium|high|xhigh|max (Claude Opus 4.7+; "
            "Codex maps it to model_reasoning_effort, max->xhigh; ignored by "
            "Gemini and Cursor)"
        ),
    )

    @property
    def display_model(self) -> str:
        """Return the display name, falling back to model identifier."""
        return self.model_name or self.model

    @property
    def settings_path(self) -> Path | None:
        """Return the resolved settings file path, or None."""
        if self.settings is None:
            return None
        return Path(self.settings).expanduser()


class MultiProviderConfig(BaseModel):
    """Configuration for Multi LLM validator."""

    model_config = ConfigDict(frozen=True)

    provider: str = Field(..., description="Provider name: claude, codex, cursor, gemini")
    model: str = Field(..., description="Model identifier")
    model_name: str | None = Field(None, description="Display name override")
    settings: str | None = Field(None, description="Path to provider settings JSON")
    effort: str | None = Field(
        None,
        description=(
            "Reasoning effort: low|medium|high|xhigh|max (Claude Opus 4.7+; "
            "Codex maps it to model_reasoning_effort, max->xhigh; ignored by "
            "Gemini and Cursor)"
        ),
    )

    @property
    def display_model(self) -> str:
        """Return the display name, falling back to model identifier."""
        return self.model_name or self.model

    @property
    def settings_path(self) -> Path | None:
        """Return the resolved settings file path, or None."""
        if self.settings is None:
            return None
        return Path(self.settings).expanduser()


class CliPathsConfig(BaseModel):
    """Override paths for CLI-based provider binaries."""

    model_config = ConfigDict(frozen=True)

    claude: str | None = Field(None, description="Absolute path to claude binary")
    codex: str | None = Field(None, description="Absolute path to codex binary")
    cursor: str | None = Field(None, description="Absolute path to cursor/agent binary")
    gemini: str | None = Field(None, description="Absolute path to gemini binary")


# ============================================================================
# Per-phase model routing
# ============================================================================

# The phases whose master model may be overridden. This set is CLOSED: widening
# it requires an architecture decision record, because the excluded phases are
# excluded on doctrine, not on convenience.
#
# Review, validation and implementation phases are excluded to preserve model
# parity — BMAD-METHOD v6.11 mandates that review subagents run at the same
# model capability as the session that produced the work. Routing a cheaper
# model into any of them silently degrades the judgement the loop depends on.
#
# `providers.dev` is not a route. It is a named seat for dev_story alone, and it
# can hold a model cheaper than the master because every phase that judges or
# repairs the build stays on the master: parity is kept in the direction that
# matters, the judge at or above the builder.
ROUTABLE_PHASES: frozenset[str] = frozenset(
    {
        "create_story",
        "validate_story_synthesis",
        "retrospective",
    }
)

# LLM phases that resolve a model but must never route it: model parity.
NON_ROUTABLE_LLM_PHASES: frozenset[str] = frozenset(
    {
        "validate_story",
        "dev_story",
        "code_review",
        "code_review_synthesis",
        "fix_quality_gate",
        # The review fixer answers a review at model parity. Routing a cheaper
        # model here would have it fix findings it cannot fully understand.
        "fix_review",
    }
)
# Note: the L3 epic-knowledge writer (``write_epic_knowledge``) is intentionally
# absent from every set here. It is invoked from a story-completion hook, not the
# phase loop, so it is not a ``Phase`` enum member and must not appear in the
# classification that partitions that enum. It runs at master capability by
# construction (the hook uses ``providers.master.model`` directly).

# Deterministic phases that invoke no LLM at all, so there is no model to route.
NON_LLM_PHASES: frozenset[str] = frozenset(
    {
        "quality_gate",
        "dev_gate",
        "epic_quality_gate",
    }
)

# Every phase this module knows how to classify. A phase absent from this set is
# a typo in the config rather than a parity violation, and the two are reported
# differently.
CLASSIFIED_PHASES: frozenset[str] = ROUTABLE_PHASES | NON_ROUTABLE_LLM_PHASES | NON_LLM_PHASES

PHASE_MODEL_ENV_PREFIX: str = "BMAD_ASSIST_LITE_MODEL_"


class PhaseModelsConfig(BaseModel):
    """Per-phase overrides for the master model.

    One optional field per routable phase, mirroring :class:`TimeoutsConfig`.
    Omitted phases inherit ``providers.master.model``.
    """

    model_config = ConfigDict(frozen=True)

    create_story: str | None = None
    validate_story_synthesis: str | None = None
    retrospective: str | None = None

    def get_model(
        self,
        phase: str,
        *,
        override: str | None = None,
        env: dict[str, str] | None = None,
    ) -> str | None:
        """Resolve the routed model for a phase, or ``None`` to inherit master.

        This is the sole enforcement point for the routable-phase constraint:
        it returns ``None`` for every phase outside ``ROUTABLE_PHASES``, whatever
        this config holds and whoever calls it. Callers that never touch
        ``BaseHandler`` — plugin-supplied phase handlers among them — therefore
        inherit the constraint instead of escaping it.

        Args:
            phase: Phase name, with either underscores or hyphens.
            override: Per-invocation model, outranked only by the environment.
            env: Environment mapping to read; defaults to ``os.environ``.

        """
        phase_key = phase.replace("-", "_")
        if phase_key not in ROUTABLE_PHASES:
            return None

        environ = os.environ if env is None else env
        env_model = environ.get(f"{PHASE_MODEL_ENV_PREFIX}{phase_key.upper()}")
        if env_model:
            return env_model

        if override is not None:
            return override

        value: str | None = getattr(self, phase_key, None)
        return value


_EMPTY_PHASE_MODELS = PhaseModelsConfig()


class ProviderConfig(BaseModel):
    """Provider configuration section."""

    model_config = ConfigDict(frozen=True)

    master: MasterProviderConfig
    multi: list[MultiProviderConfig] = Field(default_factory=list)
    synthesis: MultiProviderConfig | None = Field(
        default=None,
        description=(
            "Dedicated provider for code_review_synthesis — the seat holding the "
            "review judgment (central severity, blocking threshold, reviewer "
            "arbitration). Meant for a model at or above the reviewer lanes' "
            "capability; a named role rather than phase routing, so the closed "
            "routable set still bars cheaper models from review phases. Absent, "
            "the master synthesizes, unchanged."
        ),
    )
    validators: list[MultiProviderConfig] | None = Field(
        default=None,
        description=(
            "Dedicated lanes for validate_story — the story check. The story is "
            "written by the master and the code by the builder, so the two checks "
            "can need different models to stay independent of what they judge: a "
            "reviewer that must differ from the builder may be the master's own "
            "model, which then checks the master's story. Absent, the story check "
            "uses `providers.multi`, unchanged. An empty list means no separate "
            "validator, so the master validates its own story."
        ),
    )
    dev: MultiProviderConfig | None = Field(
        default=None,
        description=(
            "Dedicated provider for dev_story — the seat that builds the story. A "
            "named role like `synthesis`, not phase routing, and it reaches no other "
            "phase: the acceptance audit, the review fixers, the gate fixer and every "
            "judging seat stay on the master, so a builder cheaper than the master is "
            "still judged at the master's capability. It applies to every dev_story "
            "attempt; a retry does not move back to the master. Absent, the master "
            "builds, unchanged."
        ),
    )
    cli_paths: CliPathsConfig = Field(default_factory=CliPathsConfig)
    codex_write_network: bool = Field(
        default=False,
        description=(
            "Let Codex WRITE phases (dev, synthesis, fixes) use the network, localhost "
            "included, by passing sandbox_workspace_write.network_access=true. Needed "
            "when a phase must start a local dev server (browser/design test tiers). "
            "Read-only reviewer lanes keep the read-only sandbox, network off. Defaults "
            "to False: the workspace-write sandbox blocks all network."
        ),
    )
    phase_models: PhaseModelsConfig | None = Field(
        default=None, description="Per-phase master-model overrides (routable phases only)"
    )
    hermetic: bool = Field(
        default=False,
        description=(
            "Run without the target project's MCP servers. bmad-assist-lite uses no MCP "
            "itself, but it invokes provider CLIs in the target project's working "
            "directory, so the CLI starts whatever that project's .mcp.json declares — "
            "the documented source of un-reaped server pile-ups and host contention "
            "during long runs. On Claude this maps to the SDK's strict_mcp_config "
            "(CLI flag --strict-mcp-config); since mcp_servers is never populated, the "
            "result is no MCP servers at all. Other providers accept and ignore it. "
            "Defaults to False: a run that needs MCP tools during dev_story must keep "
            "today's behaviour unless the operator opts out."
        ),
    )

    def story_validators(self) -> list[MultiProviderConfig]:
        """The lanes validate_story runs: ``validators`` when set, else ``multi``."""
        return self.multi if self.validators is None else self.validators


class TimeoutsConfig(BaseModel):
    """Per-phase timeout configuration."""

    model_config = ConfigDict(frozen=True)

    default: int = Field(default=300, description="Default timeout in seconds")
    create_story: int | None = None
    validate_story: int | None = None
    validate_story_synthesis: int | None = None
    dev_story: int | None = None
    dev_gate: int | None = None
    code_review: int | None = None
    code_review_synthesis: int | None = None
    quality_gate: int | None = None
    fix_quality_gate: int | None = None
    fix_review: int | None = None
    epic_quality_gate: int | None = None
    retrospective: int | None = None
    write_epic_knowledge: int | None = None

    # Phases that need longer timeouts than default (300s)
    _PHASE_DEFAULTS: ClassVar[dict[str, int]] = {
        "create_story": 900,
        "validate_story": 900,
        "validate_story_synthesis": 900,
        "dev_story": 1800,
        "dev_gate": 1800,
        "code_review": 1200,
        "code_review_synthesis": 1200,
        "quality_gate": 300,
        "fix_quality_gate": 900,
        "fix_review": 900,
        "epic_quality_gate": 600,
        "retrospective": 600,
        "write_epic_knowledge": 600,
    }

    def get_timeout(self, phase: str) -> int:
        """Get timeout for a specific phase.

        Priority: explicit per-phase config > phase-specific default > global default.
        """
        phase_key = phase.replace("-", "_")
        value: int | None = getattr(self, phase_key, None)
        if value is not None:
            return value
        return self._PHASE_DEFAULTS.get(phase_key, self.default)


class ProjectPathsConfig(BaseModel):
    """Configurable project paths."""

    model_config = ConfigDict(frozen=True)

    output_folder: str | None = None
    planning_artifacts: str | None = None
    implementation_artifacts: str | None = None
    project_knowledge: str | None = None


class ContextDocsConfig(BaseModel):
    """Configuration for Context7 library documentation fetching."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(default=True, description="Enable library doc fetching")
    max_libs: int = Field(default=8, description="Maximum libraries to fetch docs for")
    max_tokens_per_lib: int = Field(
        default=5000, description="Max tokens of docs per library from Context7"
    )


class DevGateCommand(BaseModel):
    """One named command in the real dev gate (SP-A0).

    ``command`` runs in the story worktree; a zero exit code is a pass. The name
    is what the recorded verdict and the console line report on failure.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    command: str


class QualityGateConfig(BaseModel):
    """Fallback commands for quality gate checks."""

    model_config = ConfigDict(frozen=True)

    lint: str | None = None
    typecheck: str | None = None
    build: str | None = None
    test: str | None = None
    test_unit: str | None = None
    command_timeout: int = Field(default=120, description="Timeout per command in seconds")
    max_retries: int = Field(default=2, description="Max LLM fix attempts before skipping story")
    real_dev_gate: bool = Field(
        default=True,
        description=(
            "SP-A0: run a real per-story dev gate (typecheck + the story's own "
            "tests) in the story worktree immediately after dev_story, recording "
            "an objective pass/fail verdict in run state — the run7 offline-replay "
            "method moved in-chain. ON by default (goal-run8): the dev_gate phase "
            "runs after dev_story. Commands come from real_dev_gate_commands, or "
            "fall back to the typecheck + test/test_unit fields; with none resolved "
            "the gate is a no-op pass. Set false to leave the chain byte-identical."
        ),
    )
    real_dev_gate_commands: list[DevGateCommand] = Field(
        default_factory=list,
        description=(
            "Ordered named commands the real dev gate runs (each must exit 0 to "
            "pass). Empty falls back to typecheck + test/test_unit."
        ),
    )
    real_dev_gate_command_timeout: int = Field(
        default=900,
        description=(
            "Per-command timeout in seconds for the real dev gate. Separate from "
            "command_timeout (the quick post-review fallback checks) because the "
            "dev gate typically runs a FULL test suite: a 120s ceiling there "
            "produces spurious timeout failures, and under lean_dev_adaptive a "
            "spurious failure burns a full lean-off dev re-run."
        ),
    )
    real_dev_gate_hollow_guard: bool = Field(
        default=True,
        description=(
            "Fail the real dev gate when a story's working-tree changes are "
            "confined to the run's own bookkeeping artifacts (its story doc + "
            "sprint-status, which live under the implementation-artifacts dir) — "
            "i.e. dev_story implemented nothing. An empty/near-empty diff passes "
            "typecheck+tests trivially, so without this guard a hollow story (0 "
            "implementation) reads as a clean pass (the goal-run11 story-6.5 "
            "false-completion). On a confirmed-hollow story the gate fails the "
            "phase (after the one lean-off adaptive retry, if enabled) so the run "
            "stops/parks the story rather than committing empty work. "
            "Positive-evidence only: if the changed-file set cannot be determined "
            "(git unavailable) or the tree is completely clean, the gate proceeds "
            "unchanged. Set false to restore the pre-goal-run11 behaviour."
        ),
    )

    def resolves_dev_gate_commands(self) -> bool:
        """True if the real dev gate would actually run at least one command.

        Mirrors DevGateHandler._commands() resolution. Used to keep the on-by-
        default adaptive lever safe: lean-first only engages when a real gate
        backs it, so a project with no gate configured never silently becomes
        backstop-less blanket lean.
        """
        if not self.real_dev_gate:
            return False
        if self.real_dev_gate_commands:
            return True
        return bool(self.typecheck or self.test or self.test_unit)


class AutoCommitConfig(BaseModel):
    """Configuration for auto-committing story changes after code review synthesis."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(default=True, description="Auto-commit after code_review_synthesis")


class SolutionsConfig(BaseModel):
    """The compounding solutions store: off by default, bounded when on.

    Opt-in because it changes what reaches a prompt, and because an empty store
    would otherwise cost every phase a directory scan for nothing.
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        default=False, description="Consult docs/solutions/ during dev and synthesis phases"
    )
    max_records: int = Field(
        default=200, ge=1, description="Cap on stored records; oldest evicted beyond it"
    )
    max_injected: int = Field(
        default=5, ge=0, description="Cap on records injected into a single phase"
    )
    max_injected_chars: int = Field(
        default=4000, ge=0, description="Hard character cap on the injected block"
    )


class EpicKnowledgeConfig(BaseModel):
    """A curated, bounded epic-knowledge brief carried across an epic's stories (L3).

    Off by default. When enabled, at each story's completion the master writes /
    updates a small ``epic-knowledge-<epic>.md`` brief (architectural decisions,
    gotchas, file-map deltas, conventions). Subsequent stories in the epic load
    it as a dedicated, cached system prompt (see
    ``loop/handlers/base.py::BaseHandler.build_system_prompt``), so later stories
    start "smart" without recompiling prior story transcripts.

    Bounded on purpose: an unbounded accumulation would defeat the whole point of
    context economy. ``max_chars`` hard-caps the written brief; a naive
    epic-scoped transcript resume is explicitly rejected in favour of this
    curated artifact.
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        default=False,
        description="Write and inject a curated epic-knowledge brief across the epic's stories",
    )
    max_chars: int = Field(
        default=8000,
        ge=0,
        description="Hard character cap on the written brief (~2k tokens); excess is truncated",
    )


class LeanDev(StrEnum):
    """Dev-story output-economy addendum mode (SP-D1 / SP-D1b).

    - ``off``: no addendum; the base prompt is byte-identical to pre-lean_dev.
    - ``full``: the run7 whole-phase economy addendum (no between-tool
      narration, no restatement, Write-over-Edit, minimal Edit context, and a
      findings-only final report). Byte-identical to the legacy ``lean_dev:
      true``.
    - ``report_only``: economy applied to the FINAL REPORT only; the working
      phase is untouched. The decoupling probe — does opus's thinking recover
      toward the OFF anchor when only the report is trimmed?
    """

    OFF = "off"
    FULL = "full"
    REPORT_ONLY = "report_only"


class SpeedConfig(BaseModel):
    """Wall-clock speed pack (goal-run6 review pipeline + goal-run7 dev economy).

    The four goal-run6 review-pipeline levers (structured_review, delta_round2,
    lean_review, remove_stagger) are ON by default (operator sign-off
    2026-08-16): shipped on the run6 n=3 A/B (review pipeline -56%, no quality
    regression, zero parse failures) and live-validated as a set by the
    goal-run8 Epic-4 run. Set any of them ``False`` to opt out; with every flag
    off the chain is byte-identical to the pre-speed-pack behaviour. The dev
    levers keep their own defaults (adaptive on, blanket lean_dev off). The
    measured physics is that every
    single-lane phase is 100% API time at a fixed output-tokens/sec, so
    ``wall ~= critical-path output tokens / tps``. Each flag removes
    critical-path output tokens from a distinct phase family:

    - ``structured_review`` (SP-1): reviewer/validator lanes additionally emit a
      strict machine findings block; ``code_review_synthesis`` and
      ``validate_story_synthesis`` are then fed a deterministic code-side
      merge/dedup of those findings plus a terse-output directive, instead of
      every lane's full prose to re-derive. The synthesis REMAINS the fixer,
      with full tools at master effort. If any lane's block fails to parse, the
      phase falls back to the legacy prose path so no finding can be lost.
    - ``delta_round2`` (SP-2): the round-2 re-review gets a fresh session scoped
      to round-1 findings + the handler-inlined fix ``git diff`` + the story
      file -- not the full artifact set, not a resumed transcript. Targets the
      round-2 ``code_review`` phase; falls back to a full (still fresh)
      re-review when the round-1 findings are unavailable.
    - ``lean_review`` (SP-3): REVIEWER lanes run one effort notch lower, with
      findings-only output and diff-scoped reading ("review the inlined diff;
      open files only when it is insufficient"). Synthesis effort is
      deliberately NOT lowered -- the n=1 refinement showed the central
      severity re-judgment needs full effort (under-escalation otherwise).
    - ``remove_stagger`` (SP-4): drop the reviewer fan-out stagger. The stagger
      only ever fired to let the first lane warm a shared cached system prompt
      before the others begin (and is already 0 when no system prompt is in
      play); SP-4 drops it unconditionally.
    - ``lean_dev`` (SP-D1, goal-run7): append an output-economy addendum to the
      ``dev_story`` prompt -- no between-tool narration, no restating the
      story/plan, one Write per new file over incremental Edit chains, minimal
      Edit context, and a findings-only final report that does not re-print code.
      It trims how the work is DESCRIBED, never the work: it does not lower dev
      effort, skip tests, or reduce delivered code. Guarded in the A/B by
      tokens-per-delivered-line + the SP-D0 stream decomposition (thinking share
      must not drop -- an effort notch in disguise) + the offline replay/AC layers.

    Quality is guarded in the A/B, not here: the deterministic merge must drop no
    round-1 finding of severity >= high, and the final severity mix must stay
    within +/-1 of the all-off anchor.
    """

    model_config = ConfigDict(frozen=True)

    structured_review: bool = Field(
        default=True,
        description=(
            "SP-1: reviewer/validator lanes emit structured findings; the "
            "synthesis (still the fixer, full effort) is fed a deterministic "
            "merged candidate set + terse-output directive; legacy fallback on "
            "any lane parse failure"
        ),
    )
    delta_round2: bool = Field(
        default=True,
        description=(
            "SP-2: round-2 re-review runs a fresh session scoped to round-1 "
            "findings + inlined fix diff + story (no full artifacts, no resume; "
            "full fresh re-review if round-1 findings are unavailable)"
        ),
    )
    lean_review: bool = Field(
        default=True,
        description=(
            "SP-3: reviewer lanes one effort notch down (synthesis effort "
            "unchanged), findings-only output, diff-scoped reading"
        ),
    )
    prompt_cache_ttl: Literal["5m", "1h"] | None = Field(
        default=None,
        description=(
            "Prompt-cache lifetime for this tool's Claude sessions, passed to the "
            "CLI as CLAUDE_CODE_PROMPT_CACHE_TTL. A subscription session writes its "
            "cache with a one-hour lifetime at 2x the input price; '5m' writes at "
            "1.25x. Measured 2026-12-15: a review cost 26% less and a build 13% "
            "less at '5m' by price alone, and no build's cache expired mid-session. "
            "A cache entry unused for five minutes is written again, so leave this "
            "unset for sessions that idle longer than that. Absent, the CLI's own "
            "default applies. A value already in the environment wins."
        ),
    )
    lean_review_effort_notch: bool = Field(
        default=True,
        description=(
            "The effort half of SP-3. On, a code-review lane runs one notch below "
            "the effort its `providers.multi` entry names (xhigh runs at high). "
            "Off, the lane runs at the effort the config names, and lean_review "
            "keeps its findings-only output and diff-scoped reading. No effect "
            "when lean_review is off, which never lowers effort."
        ),
    )
    remove_stagger: bool = Field(
        default=True,
        description="SP-4: drop the reviewer fan-out stagger (only ever warmed a cached system prompt)",
    )
    skip_synthesis_when_clean: bool = Field(
        default=False,
        description=(
            "Skip the code_review_synthesis session when no reviewer rated a "
            "finding at or above review.blocking_severity in an actionable "
            "bucket, the round's verdict is not a rework verdict and no audit "
            "lane failed. The reviewers' findings are then recorded as the "
            "round's findings without a central re-judgment, nothing is fixed, "
            "and the findings are appended to deferred-findings-epic-<N>.md in "
            "the project's .bmad-assist-lite directory for the whole-epic "
            "review. Measured on 74 rounds: 42 qualified and the synthesis "
            "raised none of them to blocking. Off by default, because it "
            "removes the synthesis's fix of low findings and its second look "
            "at severity on those rounds. Needs structured_review."
        ),
    )
    shared_context_cache: bool = Field(
        default=True,
        description=(
            "Send the story-independent context files (the architecture "
            "documents an epic's Context Requirements table loads) as a cached "
            "system prompt instead of inside each prompt. The block is "
            "byte-identical for every story of an epic, so it is written to the "
            "prompt cache once and read cheaply by every later spec check, "
            "review and story authoring call on the same model. Applies only to "
            "providers that act on a system prompt; others get the prompt "
            "unchanged. On by default (measured on three replayed reviews: the "
            "first load's cache write halves, the call costs 24 to 33 percent "
            "less, findings unchanged). Set false to leave every prompt "
            "byte-identical to before."
        ),
    )
    lean_dev: LeanDev = Field(
        default=LeanDev.OFF,
        description=(
            "SP-D1/D1b dev output-economy addendum mode: 'off' (default, base "
            "prompt byte-identical), 'full' (the run7 whole-phase addendum: no "
            "narration, no restating the story, Write-over-Edit, minimal Edit "
            "context, findings-only final report), or 'report_only' (economy on "
            "the FINAL REPORT only, working phase untouched — the decoupling "
            "probe). Trims how the work is DESCRIBED, never the work. Legacy "
            "bool true/false coerces to full/off."
        ),
    )
    lean_dev_adaptive: bool = Field(
        default=True,
        description=(
            "SP-A1: lean-first with an automatic quality-gated fallback. dev_story "
            "runs with the lean addendum ON (full); if the real dev gate then "
            "FAILS, the story is re-run ONCE with lean OFF from the pre-dev "
            "worktree state, and the retry's result stands. Requires "
            "quality_gate.real_dev_gate (the gate is the tripwire). ON by default "
            "(goal-run8 Epic-4 validation): lean-first engages only when the gate "
            "actually resolves commands (see QualityGateConfig.resolves_dev_gate_"
            "commands) — with no gate it degrades to plain full dev, never "
            "backstop-less blanket lean. Set false to leave dev_story byte-identical."
        ),
    )

    @field_validator("lean_dev", mode="before")
    @classmethod
    def _coerce_lean_dev(cls, value: object) -> object:
        """Accept the legacy bool (true→full, false→off) and case-insensitive strings."""
        if isinstance(value, bool):
            return LeanDev.FULL if value else LeanDev.OFF
        if value is None:
            return LeanDev.OFF
        if isinstance(value, str):
            return value.lower()
        return value


class SignoffConfig(BaseModel):
    """Whether a recorded architect sign-off is a precondition of ``done``.

    Defaults to off. The postcondition is real, but requiring an artifact that
    no existing project has produced yet would stop every upgraded run at its
    first story, and it keys the "was anything implemented?" half on this tool's
    own auto-commit subject line, which a project committing by hand will not
    match. REQ-08.6's reversibility clause names exactly this posture —
    advisory by default, enforcing by flag.
    """

    model_config = ConfigDict(frozen=True)

    required: bool = Field(
        default=False,
        description=(
            "Refuse to mark a story done unless a sign-off artifact exists whose "
            "tree SHA matches the current tree (guards incident I-01)"
        ),
    )


class ForensicsConfig(BaseModel):
    """Retention policy for story-scoped forensic artifacts.

    ``synthesis-diff-*`` patches and ``qa-failures-*`` reports are the evidence
    a data-gated decision about the validation phases needs, but they are
    written into the story-scoped cache that is wiped on every story
    transition. When enabled, the transition archives them under
    ``.bmad-assist-lite/cache/forensics/<story_id>/`` instead of deleting them,
    keeping at most ``max_stories`` stories' worth.
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        default=True, description="Archive forensic artifacts across story transitions"
    )
    max_stories: int = Field(
        default=20,
        ge=1,
        description="Retention cap — number of stories kept, oldest evicted first",
    )
    capture_stream: bool = Field(
        default=False,
        description=(
            "Capture the dev_story call's turn-by-turn stream "
            "(text/thinking/tool_use/tool_result) as a forensic JSONL for "
            "overhead decomposition"
        ),
    )
    capture_stream_phases: list[str] = Field(
        default_factory=list,
        description=(
            "SP-A2: extra phases whose turn-by-turn stream is captured, beyond "
            "the dev_story capture that `capture_stream` enables (e.g. "
            "['create_story'] to seed the run9 create_story decomposition). "
            "Empty (default) leaves capture scoped exactly as `capture_stream` "
            "dictates. Each phase's artifact is `<phase>-stream-<story>.jsonl` "
            "(dev_story keeps its historical `dev-stream-<story>.jsonl` name)."
        ),
    )


class LoopConfig(BaseModel):
    """Loop phase ordering and run-level budget configuration.

    Both budgets are optional and default to ``None`` = unlimited, so an
    existing config keeps today's unbounded behaviour on upgrade. They exist
    because an unbounded run is expensive: a run that stops on a budget exits
    with its own code and can be continued with ``--resume``.
    """

    model_config = ConfigDict(frozen=True)

    max_stories: int | None = Field(
        default=None,
        ge=1,
        description="Stop the run after this many stories (None = unlimited)",
    )
    max_runtime: float | None = Field(
        default=None,
        gt=0,
        description="Stop the run after this many wall-clock seconds (None = unlimited)",
    )
    max_cost_usd: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Stop the run once this many US dollars of provider spend have been "
            "recorded for it (None = unlimited). Measured from the persisted "
            "per-phase metrics, and counted per run so --resume starts fresh."
        ),
    )
    review_max_iterations: int = Field(
        default=2,
        ge=0,
        description=(
            "Cap on review -> fix -> re-review iterations per story. 0 disables "
            "the loop entirely (the kill switch). The final round is never a "
            "delta review and is the only round whose verdict can promote a "
            "story to done, so 2 is the smallest cap where the cheap "
            "fix-verification delta round still exists (full review, fix, "
            "delta re-review, fix, full promoting review). 3 is the "
            "recommended quality setting; 1 trades the delta round away for "
            "cost. Deliberately NOT named code_review_max_iterations: that key "
            "belongs to the BMAD job's own cycle, and a grep for either name "
            "should land in exactly one world."
        ),
    )
    story: list[str] = Field(
        default_factory=lambda: [
            "create_story",
            "validate_story",
            "validate_story_synthesis",
            "dev_story",
            "code_review",
            "code_review_synthesis",
            "quality_gate",
        ]
    )
    epic_teardown: list[str] = Field(default_factory=lambda: ["epic_quality_gate", "retrospective"])


DEFAULT_LOOP_CONFIG = LoopConfig()


class ReviewConfig(BaseModel):
    """Which findings block, and whether a follow-up pass is worth paying for.

    The follow-up formula is harvested from upstream's unattended review step;
    its constants are not portable — they were tuned against a different
    finding distribution — so they are configuration, with the upstream values
    as the starting point rather than as a target.
    """

    model_config = ConfigDict(frozen=True)

    blocking_severity: Severity = Field(
        default=Severity.MEDIUM,
        description=(
            "Lowest severity that can drive a fix iteration. Findings below it "
            "are still recorded; they are culled from the loop, not the record."
        ),
    )
    ignore_runner_owned_records: bool = Field(
        default=True,
        description=(
            "Keep the runner's own records out of code review. The story's row "
            "in sprint-status.yaml and its verdict file are written by the "
            "runner when the story closes, so during review they always lag "
            "the story file. Reviewers are told not to report them, and a "
            "finding anchored to either file is dropped before the merge. "
            "Measured on 70 reviews: 52 of 337 findings were this one "
            "disagreement. Set false to keep them."
        ),
    )
    followup_medium_weight: int = Field(
        default=3, ge=0, description="Weight of a medium finding in the follow-up score"
    )
    followup_low_weight: int = Field(
        default=1, ge=0, description="Weight of a low finding in the follow-up score"
    )
    followup_threshold: int = Field(
        default=5,
        ge=0,
        description="Score at or above which another review pass is recommended",
    )

    @field_validator("blocking_severity", mode="before")
    @classmethod
    def _coerce_blocking_severity(cls, value: object) -> object:
        if isinstance(value, str):
            return Severity.parse(value)
        return value


class AcAuditConfig(BaseModel):
    """Dedicated acceptance-criteria completeness audit lane in code_review.

    Motivated by goal-run9 Phase 2 (L3, story 5.2): a story doc that omitted a
    cross-screen dependency led dev to ship an AC half-built, and the gap passed
    the automated gate (typecheck + suite) AND the multi-reviewer code review —
    general-purpose reviewers spread attention across security/perf/tests and
    review the diff, so a file that SHOULD have changed but didn't is invisible.

    When enabled, code_review runs one extra read-only lane whose only job is
    per-AC end-to-end tracing against the EPIC's acceptance criteria (required
    input — the phase fails loudly if the epic file cannot be resolved, rather
    than silently auditing nothing). Its findings enter the normal structured
    merge, so a PARTIAL/MISSING AC becomes a blocking finding in the existing
    triage/fix loop.

    Three states, resolved per story at ``CodeReviewHandler._build_lanes`` by
    :func:`bmad_assist_lite.loop.handlers.ac_audit_trigger.resolve_ac_audit_enabled`
    (goal-run11 auto-trigger, SP-A1 pattern — cf.
    :func:`~bmad_assist_lite.loop.handlers.dev_story.resolve_dev_lean_mode`):

    * ``enabled: true``  — force-ON for every story (run10 behaviour, unchanged).
    * ``auto: true``     — the tool decides per story from worktree-local
      structural risk signals (diff spread, epic AC load + cross-boundary AC
      markers, story-doc discovery markers, and dev/review escalation), biased
      to FIRE when uncertain. Every decision is recorded.
    * both false (default) — OFF, and OFF is byte-identical to the pre-lever
      review phase (same lanes, same prompts, no signal gathering, no record).

    ``enabled`` wins over ``auto`` (force-ON short-circuits the resolver).
    """

    model_config = ConfigDict(frozen=True)

    enabled: bool = Field(
        default=False,
        description=(
            "Force the AC-completeness audit lane ON for every story during "
            "code_review (requires providers.multi; uses the master provider). "
            "Wins over ``auto``."
        ),
    )
    auto: bool = Field(
        default=False,
        description=(
            "Let the tool decide per story whether to run the audit lane, from "
            "worktree-local structural risk signals (goal-run11 auto-trigger). "
            "Ignored when ``enabled`` is true. Byte-identical-off when both false."
        ),
    )


class Config(BaseModel):
    """Main bmad-assist-lite configuration model."""

    model_config = ConfigDict(frozen=True)

    providers: ProviderConfig
    timeout: int = Field(default=300, description="Global timeout in seconds")
    timeouts: TimeoutsConfig | None = None
    paths: ProjectPathsConfig = Field(default_factory=ProjectPathsConfig)
    loop: LoopConfig = Field(default_factory=LoopConfig)
    parallel_delay: float = Field(default=1.0, description="Delay between parallel LLM calls")
    context_docs: ContextDocsConfig | None = Field(
        default=None, description="Context7 library documentation fetching"
    )
    quality_gate: QualityGateConfig | None = Field(
        default=None, description="Fallback quality gate commands"
    )
    auto_commit: AutoCommitConfig = Field(default_factory=AutoCommitConfig)
    signoff: SignoffConfig = Field(default_factory=SignoffConfig)
    solutions: SolutionsConfig = Field(default_factory=SolutionsConfig)
    epic_knowledge: EpicKnowledgeConfig = Field(default_factory=EpicKnowledgeConfig)
    speed: SpeedConfig = Field(default_factory=SpeedConfig)
    forensics: ForensicsConfig = Field(default_factory=ForensicsConfig)
    review: ReviewConfig = Field(default_factory=ReviewConfig)
    ac_audit: AcAuditConfig = Field(default_factory=AcAuditConfig)
    parallel: ParallelConfig | None = Field(
        default=None, description="Parallel story execution configuration"
    )

    # NOTE (goal-run8): speed.lean_dev_adaptive + quality_gate.real_dev_gate are ON
    # by default. Adaptive no longer HARD-REQUIRES a configured gate at config time:
    # when the gate resolves no commands, resolve_dev_lean_mode() degrades the story
    # to full dev (never backstop-less blanket lean). That runtime guard is a stronger
    # guarantee than a config-time rejection, and a config-time error here would break
    # every gateless config now that adaptive defaults on — so the old validator was
    # removed. Explicitly set speed.lean_dev_adaptive=false to disable the lever.


# ============================================================================
# Config Loading
# ============================================================================

_config: Config | None = None


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge override into base dictionary."""
    result = copy.deepcopy(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _load_yaml_file(path: Path) -> dict[str, Any]:
    """Load and parse a YAML file with safety checks."""
    try:
        with path.open("r", encoding="utf-8") as f:
            content = f.read(MAX_CONFIG_SIZE + 1)

        if len(content) > MAX_CONFIG_SIZE:
            raise ConfigError(f"Config file {path} exceeds 1MB limit.")

        parsed = yaml.safe_load(content)

        if parsed is None:
            raise ConfigError(f"Config file {path} is empty.")

        if not isinstance(parsed, dict):
            raise ConfigError(
                f"Config file {path} must contain a YAML mapping, got {type(parsed).__name__}."
            )

        return parsed
    except yaml.YAMLError as e:
        raise ConfigError(f"Invalid YAML in {path}: {e}") from e
    except IsADirectoryError as e:
        raise ConfigError(f"{path} is a directory, not a config file.") from e
    except PermissionError as e:
        raise ConfigError(f"Permission denied reading {path}: {e}") from e
    except OSError as e:
        raise ConfigError(f"Cannot read config file {path}: {e}") from e


_SELF_REVIEW_REMEDY = (
    "Fix: add at least one reviewer under `providers.multi` in bmad-assist-lite.yaml "
    "that differs from `providers.master`, e.g.\n"
    "  providers:\n"
    "    multi:\n"
    "      - provider: claude\n"
    "        model: sonnet"
)


def self_review_warning(config: Config, phase: str | None = None) -> str | None:
    """Return a warning when review phases would be judged by the master itself.

    Two conditions qualify: an empty ``providers.multi`` (the master is the only
    reviewer available, so the model that wrote the code reviews it), and a
    ``providers.multi`` entry identical to the master on both provider and
    model. Returns ``None`` when an independent reviewer is configured.

    Args:
        config: The loaded configuration.
        phase: Optional phase name, included in the message when the warning is
            emitted at the point the affected phase runs.

    """
    # With a seat of its own for the build or the story check, the two checks
    # no longer share one answer: ask each phase its own question.
    if phase is None and (
        config.providers.dev is not None or config.providers.validators is not None
    ):
        return self_review_warning(config, "validate_story") or self_review_warning(
            config, "code_review"
        )

    master = config.providers.master
    where = f"Phase `{phase}`: " if phase else ""
    own_validators = phase == "validate_story" and config.providers.validators is not None
    lanes = config.providers.story_validators() if own_validators else config.providers.multi
    seat = "providers.validators" if own_validators else "providers.multi"

    # The code under review was written by the dev seat when one is configured.
    # The story a validator reads was still written by the master.
    builder = config.providers.dev if phase == "code_review" else None
    if builder is not None and config.providers.multi:
        if all(
            mc.provider == builder.provider and mc.model == builder.model
            for mc in config.providers.multi
        ):
            return (
                f"{where}every `providers.multi` reviewer is identical to the builder in "
                f"`providers.dev` ({builder.provider}/{builder.model}), so the model that wrote "
                f"the work is also its only judge. This violates the no-self-verification "
                f"principle.\n{_SELF_REVIEW_REMEDY}"
            )
        return None

    if not lanes:
        return (
            f"{where}`{seat}` is empty, so review and validation fall back to the "
            f"master provider ({master.provider}/{master.model}) — the model that wrote the "
            f"work also judges it. This violates the no-self-verification principle and makes "
            f"the resulting review unreliable.\n{_SELF_REVIEW_REMEDY}"
        )

    duplicates = [mc for mc in lanes if mc.provider == master.provider and mc.model == master.model]
    # A duplicate is only a self-verification problem when NO independent reviewer exists.
    # If at least one reviewer differs from the master, the independent check is present and
    # the duplicate is deliberate model parity (BMAD-METHOD v6.11 asks review subagents to run
    # at the session's capability) — warning there is alarm fatigue, and a warning that fires
    # on a good config trains operators to ignore the one that matters. This matches the
    # docstring's stated contract, which the previous implementation did not honour.
    independents = [
        mc for mc in lanes if not (mc.provider == master.provider and mc.model == master.model)
    ]
    if duplicates and not independents:
        return (
            f"{where}`{seat}` contains a reviewer identical to the master "
            f"({master.provider}/{master.model}), so the model that wrote the work is also "
            f"one of its judges. This violates the no-self-verification principle.\n"
            f"{_SELF_REVIEW_REMEDY}"
        )

    return None


def _inspect_phase_model_keys(config_data: dict[str, Any]) -> None:
    """Classify raw ``providers.phase_models`` keys before the model is built.

    Pydantic drops unknown keys silently, and a key naming a real phase is
    indistinguishable from a typo once it has been dropped. Reading the raw
    mapping first keeps the two apart: a key that names no phase at all is a
    mistake and raises, while a key that names a non-routable phase is a parity
    violation that warns and is ignored — the resolution point is what enforces
    the constraint, so a load-time raise would only duplicate it, and it could
    never see a plugin-registered phase anyway.
    """
    providers = config_data.get("providers")
    if not isinstance(providers, dict):
        return
    phase_models = providers.get("phase_models")
    if not isinstance(phase_models, dict):
        return

    unknown = [key for key in phase_models if str(key).replace("-", "_") not in CLASSIFIED_PHASES]
    if unknown:
        raise ConfigError(
            f"Unknown phase(s) in providers.phase_models: {', '.join(sorted(map(str, unknown)))}. "
            f"Valid phases: {', '.join(sorted(CLASSIFIED_PHASES))}."
        )

    for key in phase_models:
        phase_key = str(key).replace("-", "_")
        if phase_key in ROUTABLE_PHASES:
            continue
        reason = (
            "it runs no LLM, so there is no model to route"
            if phase_key in NON_LLM_PHASES
            else "a cheaper model there would degrade the judgement the loop depends on"
        )
        logger.warning(
            "providers.phase_models.%s is ignored: `%s` is not routable — %s. It will use "
            "providers.master.model. The routable set is closed to preserve model parity "
            "(BMAD-METHOD v6.11); routable phases: %s.",
            phase_key,
            phase_key,
            reason,
            ", ".join(sorted(ROUTABLE_PHASES)),
        )


def load_config(config_data: dict[str, Any]) -> Config:
    """Load and validate configuration from a dictionary."""
    global _config
    if not isinstance(config_data, dict):
        raise ConfigError(f"config_data must be a dict, got {type(config_data).__name__}")
    try:
        _inspect_phase_model_keys(config_data)
        _config = Config.model_validate(config_data)
    except ValidationError as e:
        _config = None
        raise ConfigError(f"Configuration validation failed: {e}") from e
    except ConfigError:
        _config = None
        raise

    warning = self_review_warning(_config)
    if warning is not None:
        logger.warning("%s", warning)
    return _config


def get_config() -> Config:
    """Get the loaded configuration singleton."""
    if _config is None:
        raise ConfigError("Config not loaded. Call load_config() first.")
    return _config


def _reset_config() -> None:
    """Reset config singleton for testing."""
    global _config
    _config = None


# Tool's package source root — where bmad-assist-lite's own code lives.
# .env with API keys lives here, separate from any target project.
# core/config.py -> core/ -> bmad_assist_lite/ -> src/ -> repo root
_TOOL_SOURCE_ROOT: Path = Path(__file__).resolve().parent.parent.parent.parent


def load_config_with_project(
    project_path: str | Path | None = None,
    *,
    global_config_path: str | Path | None = None,
) -> Config:
    """Load configuration with 2-tier hierarchy.

    Merges: global (~/.bmad-assist-lite/config.yaml) <- project (bmad-assist-lite.yaml)
    """
    global _config

    resolved_project = Path.cwd() if project_path is None else Path(project_path).expanduser()
    resolved_global = (
        GLOBAL_CONFIG_PATH if global_config_path is None else Path(global_config_path).expanduser()
    )

    # Load .env from the tool's own source root (API keys belong to the tool, not the target)
    env_file = _TOOL_SOURCE_ROOT / ".env"
    if env_file.exists():
        try:
            from dotenv import load_dotenv

            load_dotenv(env_file)
            logger.debug("Loaded .env from %s", env_file)
        except ImportError:
            logger.debug(".env found but python-dotenv not installed")

    global_exists = resolved_global.exists() and resolved_global.is_file()
    project_config_path = resolved_project / PROJECT_CONFIG_NAME
    project_exists = project_config_path.exists() and project_config_path.is_file()

    if not global_exists and not project_exists:
        raise ConfigError("No configuration found. Run 'bmad-assist-lite init' to create config.")

    global_data: dict[str, Any] = {}
    project_data: dict[str, Any] | None = None

    if global_exists:
        try:
            global_data = _load_yaml_file(resolved_global)
        except ConfigError:
            _config = None
            raise

    if project_exists:
        try:
            project_data = _load_yaml_file(project_config_path)
        except ConfigError:
            _config = None
            raise

    merged_data = global_data
    if project_data is not None:
        merged_data = _deep_merge(merged_data, project_data)

    try:
        return load_config(merged_data)
    except ConfigError as e:
        sources = []
        if global_exists:
            sources.append(f"global ({resolved_global})")
        if project_exists:
            sources.append(f"project ({project_config_path})")
        merged_str = " + ".join(sources)
        raise ConfigError(f"Invalid configuration (from {merged_str}): {e}") from e


#: The Claude effort ladder, low -> high. An unset effort is treated as the
#: ``medium`` the master runs at, so a notch-down is a single, defined step.
_EFFORT_LADDER: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


def notch_down_effort(effort: str | None) -> str:
    """Return the effort one notch below ``effort`` (SP-3 lean review).

    ``None`` (provider default) is read as ``medium`` — the level the master
    runs at — so lowering it yields ``low``. An unrecognised value floors to
    ``low``. Never goes below ``low``.
    """
    current = (effort or "medium").strip().lower()
    try:
        index = _EFFORT_LADDER.index(current)
    except ValueError:
        return "low"
    return _EFFORT_LADDER[max(0, index - 1)]


def get_phase_timeout(config: Config, phase: str) -> int:
    """Get timeout for a specific workflow phase."""
    if config.timeouts is not None:
        return config.timeouts.get_timeout(phase)
    return config.timeout


def resolve_phase_model(
    config: Config,
    phase: str,
    *,
    override: str | None = None,
    attempt: int = 1,
    env: dict[str, str] | None = None,
) -> str:
    """Resolve the master model to use for a phase.

    Four tiers, highest first: environment override, per-invocation argument,
    per-phase config, inherited master model. The first three are gated on the
    routable-phase membership test inside
    :meth:`PhaseModelsConfig.get_model`, which is the only place that test
    decides a model.

    A retry escalates back to the master model, so a route that turns out to be
    too cheap costs one attempt rather than a stuck phase.

    Args:
        config: The loaded configuration.
        phase: Phase name, with either underscores or hyphens.
        override: Per-invocation model override.
        attempt: 1-based attempt number; anything above 1 escalates to master.
        env: Environment mapping to read; defaults to ``os.environ``.

    """
    master = config.providers.master.model
    phase_models = config.providers.phase_models or _EMPTY_PHASE_MODELS

    routed = phase_models.get_model(phase, override=override, env=env)
    if routed is None or routed == master:
        return master

    if attempt > 1:
        logger.info(
            "Phase %s: escalating from routed model %s to master model %s on attempt %d",
            phase,
            routed,
            master,
            attempt,
        )
        return master

    return routed


def get_loop_config(config: Config | None = None) -> LoopConfig:
    """Get loop configuration from config or default."""
    if config is not None:
        return config.loop
    try:
        return get_config().loop
    except ConfigError:
        return DEFAULT_LOOP_CONFIG
