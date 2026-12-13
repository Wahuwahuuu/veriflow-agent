"""Explicit State Machine Harness with Step-Level Checkpoint Resume & Idempotency."""

from __future__ import annotations

import hashlib
import logging
import re
import time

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
from veriflow.harness.circuit_breaker import HarnessCircuitBreaker, trip
from veriflow.llm.budget import (
    BatchBudget,
    BudgetExceeded,
    estimate_cost_usd,
    estimated_request_tokens,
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
from veriflow.protocols import LLMProvider, SandboxBackend, StateStore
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
    ):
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
    ) -> TaskRecord:
        """Run or resume a single benchmark task end-to-end.

        Args:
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
        record.status = TaskStatus.RUNNING
        record.worker_id = self._worker_id
        await self._store.upsert_task(record)
        if not record.circuit_reason:
            try:
                # Keep the online loop structurally independent of the private suite and solution.
                await self._solve(
                    record,
                    task.instruct_prompt,
                    task.entry_point,
                    mode,
                    experiences,
                    crash_after_step,
                )
            except BudgetExceeded as exc:
                record.circuit_reason = trip(str(exc)).reason

        record.status = TaskStatus.VERIFYING
        await self._store.upsert_task(record)
        verify_step_idx = record.current_step + 1
        verify_idem_key = make_idempotency_key(
            run_id, task.task_id, verify_step_idx, StepPhase.BLIND_VERIFY, record.final_code
        )
        verify_trace = await self._store.get_step_by_idempotency_key(verify_idem_key)
        if verify_trace is None:
            score = await blind_verify(task, record.final_code, self._sandbox)
            verify_trace = StepTrace(
                run_id=run_id,
                task_id=task.task_id,
                step_idx=verify_step_idx,
                phase=StepPhase.BLIND_VERIFY,
                idempotency_key=verify_idem_key,
                code_snapshot="",
                exit_code=score.exit_code,
                passed=score.passed,
                error_category=score.error_category,
                error_signature=score.error_type if isinstance(score, EvolutionScore) else "",
                sandbox_ms=score.duration_ms,
            )
            await self._store.record_step(verify_trace)

        record.final_passed = verify_trace.passed
        record.total_latency_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        record.status = TaskStatus.SUCCEEDED if verify_trace.passed else TaskStatus.FAILED
        record.failure_category = (
            FailureCategory.NONE if verify_trace.passed else verify_trace.error_category
        )
        await self._store.upsert_task(record)
        TASK_OUTCOMES_TOTAL.labels(
            mode=mode.value,
            status=record.status.value,
            failure_category=record.failure_category.value,
        ).inc()
        return record

    async def _generate(
        self,
        record: TaskRecord,
        step: int,
        phase: StepPhase,
        messages: list[dict[str, str]],
        *,
        model: str,
        max_tokens: int = 2048,
        thinking: bool = False,
        previous: str = "",
        entry_point: str = "",
    ) -> str:
        """One metered model request, shared by all three online phases."""
        estimated = estimated_request_tokens(messages, max_tokens)
        quote = estimate_cost_usd(model, estimated - max_tokens, max_tokens)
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
        await self._store.record_step(trace)
        record.total_prompt_tokens += usage.prompt_tokens
        record.total_completion_tokens += usage.completion_tokens
        record.total_cost_usd = round(record.total_cost_usd + usage.estimated_cost_usd, 6)
        if phase != StepPhase.SELF_TEST:
            record.final_code = code
        await self._store.upsert_task(record)
        return code

    async def _self_test(
        self, record: TaskRecord, step: int, code: str, previous: str, tests: str
    ) -> StepTrace:
        key = make_idempotency_key(
            record.run_id, record.task_id, step, StepPhase.SELF_TEST, f"{code}\n---\n{tests}"
        )
        cached = await self._store.get_step_by_idempotency_key(key)
        if cached is not None:
            return cached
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
        await self._store.record_step(trace)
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
        record: TaskRecord,
        instruct_prompt: str,
        entry_point: str,
        mode: RunMode,
        experiences: list[ExperienceRule],
        crash_after_step: int | None,
    ) -> None:
        prior = await self._store.list_steps(record.run_id, record.task_id)
        # Step and task summary writes are separate. A worker can stop after the
        # usage-bearing trace commits but before it updates the task totals.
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
        checkpoints = {(s.step_idx, s.phase): s for s in prior}
        generated = checkpoints.get((0, StepPhase.GENERATE))
        if generated:
            code = generated.code_snapshot
        else:
            code = await self._generate(
                record,
                0,
                StepPhase.GENERATE,
                build_initial_codegen_messages(instruct_prompt, experiences),
                model=self._settings.openai_model,
            )
        record.final_code = code
        if crash_after_step == 0:
            raise RuntimeError("CHAOS_INJECTED_CRASH_AFTER_STEP_0")
        if mode == RunMode.ZERO_SHOT:
            return

        suite = checkpoints.get((0, StepPhase.SELF_TEST))
        tests = (
            check_self_test(suite.code_snapshot, entry_point).code
            if suite
            else await self._generate(
                record,
                0,
                StepPhase.SELF_TEST,
                build_selftest_messages(instruct_prompt),
                model=self._settings.openai_model,
                max_tokens=SELFTEST_MAX_TOKENS,
                entry_point=entry_point,
            )
        )
        if not tests:
            record.circuit_reason = trip("invalid_self_test").reason
            return

        breaker = HarnessCircuitBreaker(
            max_tokens=self._settings.veriflow_max_tokens_per_task,
            max_cost_usd=self._settings.veriflow_max_cost_usd_per_task,
        )
        # Only completed repair pairs seed the history. A pending failure is
        # evaluated once below. Step zero created tests and never executed them.
        history = [
            s
            for s in prior
            if s.phase == StepPhase.SELF_TEST
            and s.step_idx > 0
            and not s.passed
            and (s.step_idx, StepPhase.REPAIR) in checkpoints
        ]
        history.sort(key=lambda s: s.step_idx)
        breaker.seed_from_history(
            [s.error_signature for s in history],
            last_code=history[-1].code_snapshot if history else "",
        )
        previous = ""
        for step in range(1, record.max_steps + 1):
            repaired = checkpoints.get((step, StepPhase.REPAIR))
            if repaired:
                previous, code = code, repaired.code_snapshot
                record.final_code = code
                continue
            trace = checkpoints.get((step, StepPhase.SELF_TEST))
            if trace is None:
                trace = await self._self_test(record, step, code, previous, tests)
            record.current_step = step
            record.final_code = code = trace.code_snapshot
            await self._store.upsert_task(record)
            if trace.passed:
                break
            if crash_after_step == step:
                raise RuntimeError(f"CHAOS_INJECTED_CRASH_AFTER_STEP_{step}")

            if trace.error_category == FailureCategory.SANDBOX_ERROR:
                record.circuit_reason = trip("sandbox_error").reason
                break
            wrapped = self._diagnostic(trace)
            # A broken test module cannot be repaired by rewriting the candidate.
            # The sandbox compiles it separately from candidate.py.
            if trace.error_category == FailureCategory.SYNTAX and re.search(
                r'^  File "tests\.py", line \d+$', trace.stderr_raw, re.MULTILINE
            ):
                record.circuit_reason = trip("invalid_self_test").reason
                break
            decision = breaker.check_budget(
                record.total_prompt_tokens + record.total_completion_tokens, record.total_cost_usd
            )
            if not decision.tripped:
                decision = breaker.check_step_progress(trace.error_signature, code)
            if decision.tripped:
                record.circuit_reason = decision.reason
                break
            if step >= record.max_steps:
                break

            enhanced = bool(decision.diagnostic_hint)
            thinking = enhanced and self._settings.veriflow_enable_thinking_on_repair
            model = (
                self._settings.reasoning_model if enhanced else ""
            ) or self._settings.openai_model
            messages = build_repair_messages(
                instruct_prompt=instruct_prompt,
                current_code=code,
                code_diff=trace.code_diff,
                wrapped_sandbox_error=wrapped,
                self_test_code=tests,
                experiences=experiences,
                diagnostic_hint=decision.diagnostic_hint,
            )
            previous, code = (
                code,
                await self._generate(
                    record,
                    step,
                    StepPhase.REPAIR,
                    messages,
                    model=model,
                    thinking=thinking,
                    previous=code,
                ),
            )
            REPAIR_REQUESTS_TOTAL.labels(strategy="enhanced" if enhanced else "standard").inc()
