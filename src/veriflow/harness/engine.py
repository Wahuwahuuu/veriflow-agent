"""Explicit State Machine Harness with Step-Level Checkpoint Resume & Idempotency."""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass

from veriflow.config import Settings
from veriflow.context.compressor import (
    compress_traceback,
    compute_unified_diff,
    diagnostic_stats,
    extract_python_code,
)
from veriflow.context.sanitizer import wrap_untrusted_output
from veriflow.context.selftest import check_self_test
from veriflow.eval.blind_verify import EvolutionScore, blind_verify
from veriflow.eval.catalog import TaskCatalog
from veriflow.harness.circuit_breaker import HarnessCircuitBreaker, trip
from veriflow.llm.budget import (
    BatchBudget,
    BudgetExceeded,
    estimate_cost_usd,
    estimated_request_tokens,
    request_cost_bound,
)
from veriflow.llm.prompts import (
    SELFTEST_MAX_TOKENS,
    build_initial_codegen_messages,
    build_repair_messages,
    build_selftest_messages,
)
from veriflow.observability.logging import run_id_var, task_id_var
from veriflow.observability.metrics import (
    DIAGNOSTIC_CHARS_TOTAL,
    INJECTION_DETECTIONS_TOTAL,
    REPAIR_REQUESTS_TOTAL,
    TASK_OUTCOMES_TOTAL,
)
from veriflow.protocols import (
    CheckpointConflict,
    CheckpointStore,
    LLMProvider,
    SandboxBackend,
    StateStore,
)
from veriflow.schemas import (
    BenchmarkTask,
    ExperienceRule,
    FailureCategory,
    RunMode,
    StepPhase,
    StepTrace,
    TaskRecord,
    TaskStatus,
)

logger = logging.getLogger("veriflow.harness")


def make_idempotency_key(
    run_id: str, task_id: str, step_idx: int, phase: StepPhase, payload: str
) -> str:
    payload_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    raw = f"{run_id}|{task_id}|{step_idx}|{phase.value}|{payload_hash}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class _Attempt:
    """One invocation, never shared between tasks running on the same engine."""

    store: StateStore
    record: TaskRecord
    epoch: int | None
    started: float
    prior_ms: float

    async def save(self, trace: StepTrace | None = None) -> None:
        self.record.total_latency_ms = round(
            self.prior_ms + (time.perf_counter() - self.started) * 1000, 2
        )
        if isinstance(self.store, CheckpointStore):
            self.record = await self.store.commit_checkpoint(self.record, trace, epoch=self.epoch)
            return
        # Legacy third-party inline stores only. Queued execution requires the subprotocol.
        if self.epoch is not None:
            raise TypeError("Fenced execution requires a checkpoint store")
        if trace is not None:
            await self.store.record_step(trace)
        await self.store.upsert_task(self.record)


def next_phase(
    steps: dict[tuple[int, StepPhase], StepTrace], mode: RunMode
) -> tuple[int, StepPhase]:
    """Resume from completed phase pairs. REPAIR includes the stop checks before sending."""
    if (0, StepPhase.GENERATE) not in steps:
        return 0, StepPhase.GENERATE
    if mode == RunMode.ZERO_SHOT:
        return 1, StepPhase.BLIND_VERIFY
    if (0, StepPhase.SELF_TEST) not in steps:
        return 0, StepPhase.SELF_TEST
    step = 1
    while (step, StepPhase.REPAIR) in steps:
        step += 1
    test = steps.get((step, StepPhase.SELF_TEST))
    if test is None:
        return step, StepPhase.SELF_TEST
    if test.passed:
        return step + 1, StepPhase.BLIND_VERIFY
    return step, StepPhase.REPAIR


class HarnessEngine:
    """Executes coding tasks with deterministic checkpoints, idempotency, and blind verify.

    State Machine Transitions:
        PENDING -> RUNNING -> VERIFYING -> SUCCEEDED | FAILED
        A circuit stop records its own reason and still advances to VERIFYING.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        store: StateStore,
        sandbox: SandboxBackend,
        llm: LLMProvider,
        worker_id: str = "inline",
        batch_budget: BatchBudget | None = None,
        catalog: TaskCatalog | None = None,
    ):
        self._catalog = catalog
        self._batch = batch_budget
        self._settings = settings
        self._store = store
        self._sandbox = sandbox
        self._llm = llm
        self._worker_id = worker_id

    async def execute_task(
        self,
        *,
        run_id: str,
        task: BenchmarkTask,
        mode: RunMode,
        max_steps: int | None = None,
        experiences: list[ExperienceRule] | None = None,
        crash_after_step: int | None = None,
        epoch: int | None = None,
    ) -> TaskRecord:
        """Run or resume a single benchmark task end-to-end.

        Args:
            epoch: Database fence assigned by the worker. Inline evaluations omit it.
            crash_after_step: Chaos-testing hook ONLY. Raises RuntimeError right after
                checkpointing the specified step so tests can verify lossless resume.
        """
        tok_run = run_id_var.set(run_id)
        tok_task = task_id_var.set(task.task_id)
        t_start = time.perf_counter()

        try:
            return await self._run_state_machine(
                run_id=run_id,
                task=task,
                mode=mode,
                max_steps=max_steps or self._settings.veriflow_max_steps,
                experiences=experiences or [],
                crash_after_step=crash_after_step,
                t_start=t_start,
                epoch=epoch,
            )
        finally:
            run_id_var.reset(tok_run)
            task_id_var.reset(tok_task)

    async def _run_state_machine(
        self,
        *,
        run_id: str,
        task: BenchmarkTask,
        mode: RunMode,
        max_steps: int,
        experiences: list[ExperienceRule],
        crash_after_step: int | None,
        t_start: float,
        epoch: int | None,
    ) -> TaskRecord:
        run = await self._store.get_run(run_id)
        if run is None or run.dataset_split != task.split:
            raise ValueError("Task and persisted run must have the same split")
        existing = await self._store.get_task(run_id, task.task_id)
        if existing and existing.status in (TaskStatus.SUCCEEDED, TaskStatus.FAILED):
            return existing
        record = existing or TaskRecord(
            task_exec_id=f"{run_id}:{task.task_id}",
            run_id=run_id,
            task_id=task.task_id,
            status=TaskStatus.PENDING,
            max_steps=max_steps,
            worker_id=self._worker_id,
        )
        if epoch is not None and not isinstance(self._store, CheckpointStore):
            raise TypeError("Fenced execution requires a checkpoint store")
        if epoch is None:
            record.worker_id = self._worker_id
        attempt = _Attempt(self._store, record, epoch, t_start, record.total_latency_ms)
        prior = await self._store.list_steps(run_id, task.task_id)
        blind = next((s for s in prior if s.phase == StepPhase.BLIND_VERIFY), None)
        online = [s for s in prior if s.phase != StepPhase.BLIND_VERIFY]
        if record.status != TaskStatus.VERIFYING and blind is None and not record.circuit_reason:
            record.status = TaskStatus.RUNNING
            await attempt.save()
            try:
                await self._solve(
                    attempt,
                    online,
                    task.instruct_prompt,
                    task.entry_point,
                    mode,
                    experiences,
                    crash_after_step,
                )
            except BudgetExceeded as exc:
                attempt.record.circuit_reason = trip(str(exc)).reason

        if attempt.record.status != TaskStatus.VERIFYING:
            attempt.record.status = TaskStatus.VERIFYING
            await attempt.save()
        record = attempt.record
        step = record.current_step + 1
        key = make_idempotency_key(
            run_id, task.task_id, step, StepPhase.BLIND_VERIFY, record.final_code
        )
        if blind is not None and blind.idempotency_key != key:
            raise CheckpointConflict("Blind checkpoint does not match the candidate")
        if blind is None:
            score = await blind_verify(
                task, record.final_code, self._sandbox, catalog=self._catalog
            )
            blind = StepTrace(
                run_id=run_id,
                task_id=task.task_id,
                step_idx=step,
                phase=StepPhase.BLIND_VERIFY,
                idempotency_key=key,
                code_snapshot="",
                exit_code=score.exit_code,
                passed=score.passed,
                error_category=score.error_category,
                error_signature=score.error_type if isinstance(score, EvolutionScore) else "",
                sandbox_ms=score.duration_ms,
            )
            new_trace: StepTrace | None = blind
        else:
            new_trace = None  # Legacy trace committed separately from its terminal summary.
        record.final_passed = blind.passed
        record.status = TaskStatus.SUCCEEDED if blind.passed else TaskStatus.FAILED
        record.failure_category = FailureCategory.NONE if blind.passed else blind.error_category
        await attempt.save(new_trace)
        TASK_OUTCOMES_TOTAL.labels(
            mode=mode.value,
            status=record.status.value,
            failure_category=record.failure_category.value,
        ).inc()
        return attempt.record

    async def _generate(
        self,
        attempt: _Attempt,
        step: int,
        phase: StepPhase,
        messages: list[dict[str, str]],
        *,
        model: str,
        max_tokens: int = 2048,
        thinking: bool = False,
        previous: str = "",
        entry_point: str = "",
    ) -> StepTrace:
        """One metered model request, shared by all three online phases."""
        record = attempt.record
        estimated = estimated_request_tokens(messages, max_tokens)
        quote = request_cost_bound(model, messages, max_tokens)
        used = record.total_prompt_tokens + record.total_completion_tokens
        if used + estimated > self._settings.veriflow_max_tokens_per_task:
            raise BudgetExceeded("token_budget:estimated_request")
        if round(record.total_cost_usd + quote, 6) > self._settings.veriflow_max_cost_usd_per_task:
            raise BudgetExceeded("cost_budget:estimated_request")
        key = f"{record.run_id}/{record.task_id}/{step}/{phase.value}"
        charge = self._batch.reserve(key, model, quote) if self._batch else None
        response = await self._llm.complete(
            messages,
            model=model,
            max_tokens=max_tokens,
            temperature=0.0,
            enable_thinking=thinking,
        )
        if self._batch and charge:
            self._batch.settle(charge, response)
        code = extract_python_code(response.content)
        if phase == StepPhase.SELF_TEST:
            checked = check_self_test(code, entry_point)
            code = checked.code
            logger.info(
                "Public suite validation",
                extra={
                    "extra_fields": {
                        "valid": bool(code),
                        "removed_defs": checked.removed_defs,
                        "removed_imports": checked.removed_imports,
                    }
                },
            )
        usage = response.usage
        trace = StepTrace(
            run_id=record.run_id,
            task_id=record.task_id,
            step_idx=step,
            phase=phase,
            idempotency_key=make_idempotency_key(record.run_id, record.task_id, step, phase, code),
            code_snapshot=code,
            code_diff=compute_unified_diff(previous, code),
            passed=phase == StepPhase.SELF_TEST and bool(code),
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            llm_ms=response.latency_ms,
            ttft_ms=response.ttft_ms,
            model_used=response.model,
        )
        record.total_prompt_tokens += usage.prompt_tokens
        record.total_completion_tokens += usage.completion_tokens
        record.total_cost_usd = round(record.total_cost_usd + usage.estimated_cost_usd, 6)
        if phase != StepPhase.SELF_TEST:
            record.final_code = code
        await attempt.save(trace)
        return trace

    async def _self_test(
        self, attempt: _Attempt, step: int, previous: str, tests: str
    ) -> StepTrace:
        record = attempt.record
        code = record.final_code
        key = make_idempotency_key(
            record.run_id, record.task_id, step, StepPhase.SELF_TEST, f"{code}\n---\n{tests}"
        )
        result = await self._sandbox.execute(code, tests)
        compact, signature = compress_traceback(result.stderr)
        trace = StepTrace(
            run_id=record.run_id,
            task_id=record.task_id,
            step_idx=step,
            phase=StepPhase.SELF_TEST,
            idempotency_key=key,
            code_snapshot=code,
            code_diff=compute_unified_diff(previous, code),
            exit_code=result.exit_code,
            passed=result.passed,
            error_category=result.error_category,
            error_signature=(
                signature
                if not result.passed and result.error_category != FailureCategory.SANDBOX_ERROR
                else ""
            ),
            stderr_raw=result.stderr,
            stderr_compact=compact,
            raw_stderr_chars=len(result.stderr),
            compact_stderr_chars=len(compact),
            sandbox_ms=result.duration_ms,
        )
        record.current_step = step
        await attempt.save(trace)
        return trace

    @staticmethod
    def _diagnostic(trace: StepTrace) -> str:
        wrapped, suspected = wrap_untrusted_output(trace.stderr_compact, raw_text=trace.stderr_raw)
        stats = diagnostic_stats(trace.stderr_raw, trace.stderr_compact, wrapped)
        for stage in ("raw", "compact", "wrapped"):
            DIAGNOSTIC_CHARS_TOTAL.labels(stage=stage).inc(int(stats[f"{stage}_chars"] or 0))
        if suspected:
            INJECTION_DETECTIONS_TOTAL.inc()
        logger.info(
            "Self-test diagnostic",
            extra={
                "extra_fields": {
                    "step": trace.step_idx,
                    "injection_suspected": suspected,
                    **stats,
                }
            },
        )
        return wrapped

    async def _solve(
        self,
        attempt: _Attempt,
        prior: list[StepTrace],
        instruct_prompt: str,
        entry_point: str,
        mode: RunMode,
        experiences: list[ExperienceRule],
        crash_after_step: int | None,
    ) -> None:
        record = attempt.record
        # Backfill legacy checkpoints written before atomic trace + task commits.
        logged_input = sum(s.prompt_tokens for s in prior)
        logged_output = sum(s.completion_tokens for s in prior)
        if (
            logged_input + logged_output
            > record.total_prompt_tokens + record.total_completion_tokens
        ):
            record.total_prompt_tokens = logged_input
            record.total_completion_tokens = logged_output
            record.total_cost_usd = round(
                sum(
                    estimate_cost_usd(s.model_used, s.prompt_tokens, s.completion_tokens)
                    for s in prior
                    if s.model_used
                ),
                6,
            )
        steps = {(s.step_idx, s.phase): s for s in prior}
        breaker = HarnessCircuitBreaker(
            max_tokens=self._settings.veriflow_max_tokens_per_task,
            max_cost_usd=self._settings.veriflow_max_cost_usd_per_task,
        )
        # A pending failure will enter REPAIR once. Step 0 only generated the suite.
        history = [
            s
            for s in prior
            if s.phase == StepPhase.SELF_TEST
            and s.step_idx > 0
            and not s.passed
            and (s.step_idx, StepPhase.REPAIR) in steps
        ]
        breaker.seed_from_history(
            [s.error_signature for s in history],
            last_code=history[-1].code_snapshot if history else "",
        )
        suite = steps.get((0, StepPhase.SELF_TEST))
        tests = check_self_test(suite.code_snapshot, entry_point).code if suite else ""
        for saved in prior:
            if saved.phase != StepPhase.SELF_TEST or saved.step_idx > 0:
                record.final_code = saved.code_snapshot
                record.current_step = saved.step_idx

        while True:
            step, phase = next_phase(steps, mode)
            record = attempt.record
            if phase == StepPhase.BLIND_VERIFY:
                return
            if phase == StepPhase.GENERATE:
                trace = await self._generate(
                    attempt,
                    0,
                    phase,
                    build_initial_codegen_messages(instruct_prompt, experiences),
                    model=self._settings.openai_model,
                )
                if crash_after_step == 0:
                    raise RuntimeError("CHAOS_INJECTED_CRASH_AFTER_STEP_0")
            elif step == 0:
                trace = await self._generate(
                    attempt,
                    0,
                    phase,
                    build_selftest_messages(instruct_prompt),
                    model=self._settings.openai_model,
                    max_tokens=SELFTEST_MAX_TOKENS,
                    entry_point=entry_point,
                )
                tests = trace.code_snapshot
            elif not tests:
                record.circuit_reason = trip("invalid_self_test").reason
                return
            elif phase == StepPhase.SELF_TEST:
                previous = steps[(step - 1, StepPhase.SELF_TEST)].code_snapshot if step > 1 else ""
                trace = await self._self_test(attempt, step, previous, tests)
                if not trace.passed and crash_after_step == step:
                    raise RuntimeError(f"CHAOS_INJECTED_CRASH_AFTER_STEP_{step}")
            else:
                failed = steps[(step, StepPhase.SELF_TEST)]
                if failed.error_category == FailureCategory.SANDBOX_ERROR:
                    record.circuit_reason = trip("sandbox_error").reason
                    return
                wrapped = self._diagnostic(failed)
                if failed.error_category == FailureCategory.SYNTAX and re.search(
                    r'^  File "tests\.py", line \d+$', failed.stderr_raw, re.MULTILINE
                ):
                    record.circuit_reason = trip("invalid_self_test").reason
                    return
                decision = breaker.check_budget(
                    record.total_prompt_tokens + record.total_completion_tokens,
                    record.total_cost_usd,
                )
                if not decision.tripped:
                    decision = breaker.check_step_progress(
                        failed.error_signature, failed.code_snapshot
                    )
                if decision.tripped:
                    record.circuit_reason = decision.reason
                    return
                if step >= record.max_steps:
                    return
                enhanced = bool(decision.diagnostic_hint)
                model = (
                    self._settings.reasoning_model if enhanced else ""
                ) or self._settings.openai_model
                messages = build_repair_messages(
                    instruct_prompt=instruct_prompt,
                    current_code=failed.code_snapshot,
                    code_diff=failed.code_diff,
                    wrapped_sandbox_error=wrapped,
                    self_test_code=tests,
                    experiences=experiences,
                    diagnostic_hint=decision.diagnostic_hint,
                )
                trace = await self._generate(
                    attempt,
                    step,
                    StepPhase.REPAIR,
                    messages,
                    model=model,
                    thinking=enhanced and self._settings.veriflow_enable_thinking_on_repair,
                    previous=failed.code_snapshot,
                )
                REPAIR_REQUESTS_TOTAL.labels(strategy="enhanced" if enhanced else "standard").inc()
            steps[(step, phase)] = trace
