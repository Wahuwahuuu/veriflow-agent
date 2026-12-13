"""Offline ReasoningBank trajectory distiller (strictly restricted to EVOLUTION split)."""

from __future__ import annotations

import uuid

from veriflow.config import Settings
from veriflow.llm.prompts import SYSTEM_DISTILL_PROMPT
from veriflow.protocols import EmbeddingProvider, LLMProvider, StateStore
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    ExperienceRule,
    FailureCategory,
    PatternType,
    StepTrace,
)


class ExperienceDistiller:
    """Distills failed/recovered trajectories into concise, cross-task reusable rules."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: StateStore,
        llm: LLMProvider,
        embedding: EmbeddingProvider | None = None,
    ):
        self._settings = settings
        self._store = store
        self._llm = llm
        self._embedding = embedding

    async def distill_from_failure(
        self,
        *,
        task: BenchmarkTask,
        traces: list[StepTrace],
        candidate_version: str = "candidate",
    ) -> ExperienceRule:
        # HARD ANTI-LEAKAGE INVARIANT: Never distill from HELD_OUT test split!
        if task.split == DatasetSplit.HELD_OUT:
            raise ValueError(
                f"Anti-leakage violation: refusing to distill experience from HELD_OUT task {task.task_id}"
            )

        last_err = next(
            (t for t in reversed(traces) if not t.passed and (t.stderr_compact or t.stderr_raw)),
            None,
        )
        error_summary = last_err.stderr_compact if last_err else "Unknown failure"
        error_category = last_err.error_category if last_err else FailureCategory.RUNTIME

        user_prompt = (
            f"Libraries: {', '.join(task.libs) or 'stdlib'}\n"
            f"Failure Category: {error_category.value}\n"
            f"Compact Diagnostic:\n{error_summary}\n\n"
            "Write ONE concise, generalizable Python engineering rule that prevents this bug class "
            "on unseen tasks (do NOT mention problem-specific names or literals)."
        )
        resp = await self._llm.complete(
            [
                {"role": "system", "content": SYSTEM_DISTILL_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            model=self._settings.judge_model,
            temperature=0.0,
            max_tokens=160,
        )
        rule_text = " ".join(resp.content.strip().split())[:300]

        vector: list[float] | None = None
        if self._embedding is not None:
            vecs = await self._embedding.embed([rule_text])
            vector = vecs[0] if vecs else None

        rule = ExperienceRule(
            exp_id=f"exp-{uuid.uuid4().hex[:10]}",
            version_tag=candidate_version,
            pattern_type=PatternType.ANTI_PATTERN,
            lib_tags=list(task.libs),
            error_category=error_category,
            rule_text=rule_text,
            source_task_id=task.task_id,
            embedding=vector,
            active=True,
        )
        await self._store.save_experience(rule)
        return rule
