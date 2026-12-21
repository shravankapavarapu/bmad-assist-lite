"""Skipping a clean round's synthesis, and keeping runner records out of review.

``speed.skip_synthesis_when_clean`` closes a round on the reviewers' own
findings and writes them to the epic's deferred-findings file.
``review.ignore_runner_owned_records`` drops findings on the sprint-status row
and the verdict file, which the runner writes after the review.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from bmad_assist_lite.core.config import load_config
from bmad_assist_lite.core.paths import init_paths
from bmad_assist_lite.core.state import State
from bmad_assist_lite.loop.handlers.code_review import CodeReviewHandler
from bmad_assist_lite.loop.handlers.code_review_synthesis import (
    CodeReviewSynthesisHandler,
)
from bmad_assist_lite.loop.review_merge import (
    drop_runner_owned,
    is_runner_owned_record,
)
from bmad_assist_lite.providers.base import ProviderResult
from bmad_assist_lite.validation.findings import (
    Bucket,
    Finding,
    Severity,
    render_findings_block,
)

STORY = "3.1"
SPRINT = "_bmad-output/implementation-artifacts/sprint-status.yaml"


def _config(*, skip: bool, ignore_records: bool = True) -> Any:
    return load_config(
        {
            "providers": {
                "master": {"provider": "claude", "model": "opus"},
                "multi": [{"provider": "claude", "model": "fable"}],
            },
            "loop": {"review_max_iterations": 1},
            "speed": {"structured_review": True, "skip_synthesis_when_clean": skip},
            "review": {"ignore_runner_owned_records": ignore_records},
        }
    )


def _finding(
    file: str, title: str, severity: Severity, bucket: Bucket = Bucket.PATCH
) -> Finding:
    return Finding(file=file, title=title, severity=severity, bucket=bucket, anchor="x")


def _seed(
    project: Path,
    findings: list[Finding],
    *,
    verdict: str | None = "PASS",
    meta: dict[str, Any] | None = None,
) -> None:
    cache = project / ".bmad-assist-lite" / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    round_meta = {"story_id": STORY, "full_pass": True, **(meta or {})}
    (cache / "reviews.json").write_text(
        json.dumps(
            {
                "reviews": [
                    {
                        "reviewer": "Reviewer-1",
                        "response": "prose\n\n" + render_findings_block(findings),
                        "exit_code": 0,
                    }
                ],
                "evidence_score": {"verdict": verdict, "total_score": 0.5},
                "round_meta": round_meta,
            }
        ),
        encoding="utf-8",
    )


def _run(project: Path, cfg: Any) -> tuple[Any, list[str]]:
    """Execute the synthesis phase; return its result and the prompts it sent."""
    handler = CodeReviewSynthesisHandler(cfg, project)
    sent: list[str] = []

    def _fake_invoke(prompt: str, **kwargs: Any) -> ProviderResult:
        sent.append(prompt)
        return ProviderResult(
            stdout="fixed\n\n" + render_findings_block([]),
            stderr="", exit_code=0, duration_ms=9, model="opus", command=("claude",),
        )

    with patch.object(handler, "invoke_provider", side_effect=_fake_invoke), patch.object(
        CodeReviewSynthesisHandler, "render_prompt", return_value="P"
    ):
        result = handler.execute(State(current_epic=3, current_story=STORY))
    return result, sent


@pytest.fixture(autouse=True)
def _no_parallel_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BMAD_PARALLEL_LOGS_DIR", raising=False)


class TestSkipSynthesis:
    def test_off_by_default_and_the_synthesis_runs(self, tmp_path: Path) -> None:
        cfg = load_config({"providers": {"master": {"provider": "claude", "model": "opus"}}})
        assert cfg.speed.skip_synthesis_when_clean is False

        _seed(tmp_path, [_finding("a.py", "nit", Severity.LOW)])
        result, sent = _run(tmp_path, _config(skip=False))

        assert result.success and len(sent) == 1
        assert "synthesis_skipped" not in result.outputs

    def test_lows_only_skip_the_session_and_close_clean(self, tmp_path: Path) -> None:
        _seed(tmp_path, [_finding("a.py", "nit A", Severity.LOW), _finding("b.py", "nit B", Severity.LOW)])
        result, sent = _run(tmp_path, _config(skip=True))

        assert result.success and sent == []
        assert result.outputs["synthesis_skipped"] is True
        assert result.outputs["review_outcome"] == "clean"
        assert result.outputs["review_blocking_findings"] == 0
        assert result.outputs["merged_findings"] == 2
        artifact = tmp_path / ".bmad-assist-lite" / "cache" / f"review-findings-{STORY}.md"
        assert "nit A" in artifact.read_text(encoding="utf-8")

    def test_lows_go_to_the_epics_deferred_file(self, tmp_path: Path) -> None:
        _seed(tmp_path, [_finding("a.py", "nit A", Severity.LOW)])
        result, _ = _run(tmp_path, _config(skip=True))

        deferred = tmp_path / ".bmad-assist-lite" / "deferred-findings-epic-3.md"
        assert result.outputs["deferred_findings_file"] == str(deferred)
        text = deferred.read_text(encoding="utf-8")
        assert f"## Story {STORY}" in text
        assert "**low, patch** `a.py`" in text and "nit A" in text

    def test_a_second_story_appends_to_the_same_file(self, tmp_path: Path) -> None:
        cfg = _config(skip=True)
        _seed(tmp_path, [_finding("a.py", "nit A", Severity.LOW)])
        _run(tmp_path, cfg)
        _seed(tmp_path, [_finding("b.py", "nit B", Severity.LOW)])
        _run(tmp_path, cfg)

        text = (tmp_path / ".bmad-assist-lite" / "deferred-findings-epic-3.md").read_text(
            encoding="utf-8"
        )
        assert "nit A" in text and "nit B" in text

    def test_a_parallel_worker_writes_beside_the_parents_logs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        parent = tmp_path / "parent" / ".bmad-assist-lite"
        (parent / "logs").mkdir(parents=True)
        monkeypatch.setenv("BMAD_PARALLEL_LOGS_DIR", str(parent / "logs"))
        worktree = tmp_path / "worktree"
        _seed(worktree, [_finding("a.py", "nit A", Severity.LOW)])
        _run(worktree, _config(skip=True))

        assert (parent / "deferred-findings-epic-3.md").exists()
        assert not (worktree / ".bmad-assist-lite" / "deferred-findings-epic-3.md").exists()

    def test_a_clean_review_skips_and_writes_no_file(self, tmp_path: Path) -> None:
        _seed(tmp_path, [])
        result, sent = _run(tmp_path, _config(skip=True))

        assert sent == [] and result.outputs["synthesis_skipped"] is True
        assert result.outputs["deferred_findings_file"] is None
        assert not (tmp_path / ".bmad-assist-lite" / "deferred-findings-epic-3.md").exists()

    def _story_file(self, project: Path) -> Path:
        stories = project / "_bmad-output" / "implementation-artifacts"
        stories.mkdir(parents=True, exist_ok=True)
        epic, num = STORY.split(".")
        path = stories / f"{epic}-{num}-a-story.md"
        path.write_text("# Story\n\nStatus: review\n\nBody\n", encoding="utf-8")
        return path

    def test_a_promoting_skip_sets_the_story_file_to_done(self, tmp_path: Path) -> None:
        story = self._story_file(tmp_path)
        _seed(tmp_path, [_finding("a.py", "nit A", Severity.LOW)])
        result, sent = _run(tmp_path, _config(skip=True))

        assert sent == [] and result.outputs["synthesis_skipped"] is True
        assert story.read_text(encoding="utf-8") == "# Story\n\nStatus: done\n\nBody\n"

    def test_a_skip_whose_record_dissents_leaves_the_status(self, tmp_path: Path) -> None:
        story = self._story_file(tmp_path)
        _seed(tmp_path, [_finding("a.py", "nit A", Severity.LOW)], meta={"full_pass": False})
        _run(tmp_path, _config(skip=True))

        assert "Status: review" in story.read_text(encoding="utf-8")

    def test_a_medium_finding_still_gets_the_synthesis(self, tmp_path: Path) -> None:
        _seed(tmp_path, [_finding("a.py", "bug", Severity.MEDIUM), _finding("b.py", "nit", Severity.LOW)])
        result, sent = _run(tmp_path, _config(skip=True))

        assert len(sent) == 1
        assert "synthesis_skipped" not in result.outputs
        assert not (tmp_path / ".bmad-assist-lite" / "deferred-findings-epic-3.md").exists()

    def test_a_medium_the_reviewer_deferred_does_not_block_the_skip(
        self, tmp_path: Path
    ) -> None:
        _seed(tmp_path, [_finding("a.py", "later", Severity.MEDIUM, Bucket.DEFER)])
        result, sent = _run(tmp_path, _config(skip=True))

        assert sent == [] and result.outputs["synthesis_skipped"] is True

    @pytest.mark.parametrize("verdict", ["MAJOR_REWORK", "REJECT", "MAJOR REWORK"])
    def test_a_rework_verdict_still_gets_the_synthesis(
        self, tmp_path: Path, verdict: str
    ) -> None:
        _seed(tmp_path, [_finding("a.py", "nit", Severity.LOW)], verdict=verdict)
        _, sent = _run(tmp_path, _config(skip=True))

        assert len(sent) == 1

    def test_a_failed_audit_lane_still_gets_the_synthesis(self, tmp_path: Path) -> None:
        _seed(
            tmp_path,
            [_finding("a.py", "nit", Severity.LOW)],
            meta={"audit_required": True, "audit_ran": True, "audit_passed": False},
        )
        _, sent = _run(tmp_path, _config(skip=True))

        assert len(sent) == 1


class TestRunnerOwnedRecords:
    @pytest.mark.parametrize(
        "path",
        [
            SPRINT,
            "sprint-status.yaml",
            "./_bmad-output/implementation-artifacts/sprint-status.yaml",
            "_bmad-output/implementation-artifacts/verdicts/story-27-39.yaml",
            "verdicts/story-3-1.yml",
        ],
    )
    def test_runner_owned(self, path: str) -> None:
        assert is_runner_owned_record(path)

    @pytest.mark.parametrize(
        "path",
        [
            "_bmad-output/implementation-artifacts/27-39-the-cost-strip.md",
            "apps/studio/lib/sprint-status.ts",
            "docs/verdicts/notes.md",
            "apps/studio/verdicts/story-view.tsx",
        ],
    )
    def test_not_runner_owned(self, path: str) -> None:
        assert not is_runner_owned_record(path)

    def test_drop_keeps_the_rest_and_counts(self) -> None:
        keep = _finding("a.py", "real", Severity.MEDIUM)
        kept, dropped = drop_runner_owned(
            [keep, _finding(SPRINT, "tracker says ready-for-dev", Severity.MEDIUM)]
        )
        assert kept == [keep] and dropped == 1

    def test_on_by_default(self) -> None:
        cfg = load_config({"providers": {"master": {"provider": "claude", "model": "opus"}}})
        assert cfg.review.ignore_runner_owned_records is True

    def test_tracker_finding_never_reaches_the_synthesis(self, tmp_path: Path) -> None:
        _seed(
            tmp_path,
            [
                _finding("a.py", "real bug", Severity.MEDIUM),
                _finding(SPRINT, "tracker says ready-for-dev", Severity.MEDIUM),
            ],
        )
        result, sent = _run(tmp_path, _config(skip=False))

        assert result.outputs["merged_findings"] == 1
        assert "real bug" in sent[0] and "tracker says" not in sent[0]

    def test_switch_off_keeps_the_tracker_finding(self, tmp_path: Path) -> None:
        _seed(tmp_path, [_finding(SPRINT, "tracker says ready-for-dev", Severity.MEDIUM)])
        result, sent = _run(tmp_path, _config(skip=False, ignore_records=False))

        assert result.outputs["merged_findings"] == 1
        assert "tracker says" in sent[0]

    def test_a_round_whose_only_medium_is_the_tracker_is_skipped(
        self, tmp_path: Path
    ) -> None:
        _seed(tmp_path, [_finding(SPRINT, "tracker says ready-for-dev", Severity.MEDIUM)])
        result, sent = _run(tmp_path, _config(skip=True))

        assert sent == [] and result.outputs["synthesis_skipped"] is True
        assert result.outputs["merged_findings"] == 0

    def test_reviewer_is_told_which_records_are_the_runners(self, tmp_path: Path) -> None:
        init_paths(tmp_path)
        state = State(current_epic=3, current_story=STORY)
        with patch.object(CodeReviewHandler, "render_prompt", return_value="BASE"):
            on = CodeReviewHandler(_config(skip=False), tmp_path)._review_prompt(state)
            off = CodeReviewHandler(
                _config(skip=False, ignore_records=False), tmp_path
            )._review_prompt(state)

        assert "<runner-owned-records>" in on and "sprint-status.yaml" in on
        assert "<runner-owned-records>" not in off
