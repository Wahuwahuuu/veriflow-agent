"""Offline ReasoningBank trajectory distiller (strictly restricted to EVOLUTION split)."""

from __future__ import annotations

import uuid

from veriflow.config import Settings
from veriflow.context.sanitizer import wrap_untrusted_output
from veriflow.eval.blind_verify import safe_error_type
from veriflow.llm.prompts import SYSTEM_DISTILL_PROMPT
from veriflow.protocols import EmbeddingProvider, LLMProvider, StateStore
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    ExperienceRule,
    PatternType,
    StepPhase,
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
        if task.split != DatasetSplit.EVOLUTION or not traces:
            raise ValueError("Anti-leakage violation: only EVOLUTION trajectories are eligible")
        run = await self._store.get_run(traces[0].run_id)
        if (
            run is None
            or run.dataset_split != DatasetSplit.EVOLUTION
            or any(t.task_id != task.task_id or t.run_id != run.run_id for t in traces)
        ):
            raise ValueError("Anti-leakage violation: inconsistent trajectory provenance")

        online = next(
            (t for t in reversed(traces) if t.phase == StepPhase.SELF_TEST and not t.passed), None
        )
        blind = next(
            (t for t in reversed(traces) if t.phase == StepPhase.BLIND_VERIFY and not t.passed),
            None,
        )
        failure = blind or online
        if failure is None:
            raise ValueError("No eligible failure in trajectory")
        error_category = failure.error_category
        # Older blind records may contain raw diagnostics. Only allow known type names.
        error_summary = safe_error_type(blind.error_signature) if blind else ""
        if online:
            diagnostic, _ = wrap_untrusted_output(online.stderr_compact or online.stderr_raw)
            error_summary += f"\nOnline self-test ({online.error_category.value})\n{diagnostic}"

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
