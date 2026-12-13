"""Explicit State Machine Harness with Step-Level Checkpoint Resume & Idempotency."""

from __future__ import annotations

import hashlib
import logging
import time

from veriflow.config import Settings
from veriflow.context.compressor import (
    compress_traceback,
    compute_unified_diff,
    extract_python_code,
)
from veriflow.context.sanitizer import wrap_untrusted_output
from veriflow.eval.blind_verify import EvolutionScore, blind_verify
from veriflow.harness.circuit_breaker import HarnessCircuitBreaker
from veriflow.llm.prompts import (
    build_initial_codegen_messages,
    build_repair_messages,
    build_selftest_messages,
)
from veriflow.observability.logging import run_id_var, task_id_var
from veriflow.observability.metrics import TASK_OUTCOMES_TOTAL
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
                           -> CIRCUIT_OPEN -> VERIFYING -> SUCCEEDED | FAILED | CIRCUIT_OPEN
    """

    def __init__(
        self,
        *,
        settings: Settings,
        store: StateStore,
        sandbox: SandboxBackend,
        llm: LLMProvider,
        worker_id: str = "inline",
    ):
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
        exec_id = f"{run_id}:{task.task_id}"
        existing_task = await self._store.get_task(run_id, task.task_id)
        if existing_task and existing_task.status in (
            TaskStatus.SUCCEEDED,
            TaskStatus.FAILED,
            TaskStatus.CIRCUIT_OPEN,
        ):
            logger.info("Task already in terminal state; skipping replay")
            return existing_task

        record = existing_task or TaskRecord(
            task_exec_id=exec_id,
            run_id=run_id,
            task_id=task.task_id,
            status=TaskStatus.PENDING,
            max_steps=max_steps,
            worker_id=self._worker_id,
        )
        record.status = TaskStatus.RUNNING
        record.worker_id = self._worker_id
        await self._store.upsert_task(record)

        # Restore checkpointed steps if resuming after a worker crash
        prior_steps = await self._store.list_steps(run_id, task.task_id)
        step_by_key = {(s.step_idx, s.phase): s for s in prior_steps}

        breaker = HarnessCircuitBreaker(
            max_tokens=self._settings.veriflow_max_tokens_per_task,
            max_cost_usd=self._settings.veriflow_max_cost_usd_per_task,
        )
        breaker.seed_from_history(
            [s.error_signature for s in prior_steps if s.phase == StepPhase.SELF_TEST],
            last_code="",
        )

        # --- Step 0: Initial Code Generation (shared across Zero-shot & Harness) ---
        if (0, StepPhase.GENERATE) in step_by_key:
            gen_trace = step_by_key[(0, StepPhase.GENERATE)]
            current_code = gen_trace.code_snapshot
            logger.info("Restored Step 0 codegen from checkpoint")
        else:
            messages = build_initial_codegen_messages(task.instruct_prompt, experiences)
            llm_resp = await self._llm.complete(messages, temperature=0.0)
            current_code = extract_python_code(llm_resp.content)

            gen_trace = StepTrace(
                run_id=run_id,
                task_id=task.task_id,
                step_idx=0,
                phase=StepPhase.GENERATE,
                idempotency_key=make_idempotency_key(
                    run_id, task.task_id, 0, StepPhase.GENERATE, current_code
                ),
                code_snapshot=current_code,
                prompt_tokens=llm_resp.usage.prompt_tokens,
                completion_tokens=llm_resp.usage.completion_tokens,
                llm_ms=llm_resp.latency_ms,
                ttft_ms=llm_resp.ttft_ms,
                model_used=llm_resp.model,
            )
            await self._store.record_step(gen_trace)
            record.total_prompt_tokens += llm_resp.usage.prompt_tokens
            record.total_completion_tokens += llm_resp.usage.completion_tokens
            record.total_cost_usd = round(
                record.total_cost_usd + llm_resp.usage.estimated_cost_usd, 6
            )
            record.current_step = 0
            record.final_code = current_code
            await self._store.upsert_task(record)

        if crash_after_step == 0:
            raise RuntimeError("CHAOS_INJECTED_CRASH_AFTER_STEP_0")

        # --- Steps 1..K: Self-Test + Sandboxed Repair Loop (NEVER sees hidden_test!) ---
        circuit_tripped = False
        if mode != RunMode.ZERO_SHOT:
            self_test_code = await self._get_or_create_selftest(
                run_id=run_id,
                instruct_prompt=task.instruct_prompt,
                candidate_code=current_code,
                record=record,
                step_by_key=step_by_key,
            )

            prev_code = ""
            for step_idx in range(1, max_steps + 1):
                if (step_idx, StepPhase.SELF_TEST) in step_by_key:
                    st_trace = step_by_key[(step_idx, StepPhase.SELF_TEST)]
                    current_code = st_trace.code_snapshot
                    if st_trace.passed:
                        break
                    if (step_idx, StepPhase.REPAIR) in step_by_key:
                        prev_code = current_code
                        current_code = step_by_key[(step_idx, StepPhase.REPAIR)].code_snapshot
                    continue

                # Execute self-test with idempotency check
                idem_key = make_idempotency_key(
                    run_id,
                    task.task_id,
                    step_idx,
                    StepPhase.SELF_TEST,
                    f"{current_code}\n---\n{self_test_code}",
                )
                cached = await self._store.get_step_by_idempotency_key(idem_key)
                if cached is not None:
                    st_trace = cached
                else:
                    sb_res = await self._sandbox.execute(current_code, self_test_code)
                    compact_err, err_sig = compress_traceback(sb_res.stderr)
                    st_trace = StepTrace(
                        run_id=run_id,
                        task_id=task.task_id,
                        step_idx=step_idx,
                        phase=StepPhase.SELF_TEST,
                        idempotency_key=idem_key,
                        code_snapshot=current_code,
                        code_diff=compute_unified_diff(prev_code, current_code),
                        exit_code=sb_res.exit_code,
                        passed=sb_res.passed,
                        error_category=sb_res.error_category,
                        error_signature=err_sig,
                        stderr_raw=sb_res.stderr,
                        stderr_compact=compact_err,
                        raw_stderr_chars=len(sb_res.stderr),
                        compact_stderr_chars=len(compact_err),
                        sandbox_ms=sb_res.duration_ms,
                    )
                    await self._store.record_step(st_trace)

                record.current_step = step_idx
                record.final_code = current_code
                await self._store.upsert_task(record)

                if st_trace.passed:
                    logger.info("Self-test passed; advancing to blind verification")
                    break

                if crash_after_step == step_idx:
                    raise RuntimeError(f"CHAOS_INJECTED_CRASH_AFTER_STEP_{step_idx}")

                # Check budget & loop circuit breakers before spending another LLM repair call
                total_toks = record.total_prompt_tokens + record.total_completion_tokens
                budget_dec = breaker.check_budget(total_toks, record.total_cost_usd)
                if budget_dec.tripped:
                    circuit_tripped = True
                    record.circuit_reason = budget_dec.reason
                    break

                prog_dec = breaker.check_step_progress(st_trace.error_signature, current_code)
                if prog_dec.tripped:
                    circuit_tripped = True
                    record.circuit_reason = prog_dec.reason
                    break

                if step_idx >= max_steps:
                    break

                # Repair step with strict untrusted-data boundary isolation
                wrapped_err, _ = wrap_untrusted_output(
                    st_trace.stderr_compact or st_trace.stderr_raw
                )
                repair_msgs = build_repair_messages(
                    instruct_prompt=task.instruct_prompt,
                    current_code=current_code,
                    code_diff=st_trace.code_diff,
                    wrapped_sandbox_error=wrapped_err,
                    experiences=experiences,
                )
                repair_resp = await self._llm.complete(
                    repair_msgs,
                    temperature=0.0,
                    enable_thinking=self._settings.veriflow_enable_thinking_on_repair,
                )
                repaired_code = extract_python_code(repair_resp.content)
                diff_text = compute_unified_diff(current_code, repaired_code)

                repair_trace = StepTrace(
                    run_id=run_id,
                    task_id=task.task_id,
                    step_idx=step_idx,
                    phase=StepPhase.REPAIR,
                    idempotency_key=make_idempotency_key(
                        run_id, task.task_id, step_idx, StepPhase.REPAIR, repaired_code
                    ),
                    code_snapshot=repaired_code,
                    code_diff=diff_text,
                    prompt_tokens=repair_resp.usage.prompt_tokens,
                    completion_tokens=repair_resp.usage.completion_tokens,
                    llm_ms=repair_resp.latency_ms,
                    ttft_ms=repair_resp.ttft_ms,
                    model_used=repair_resp.model,
                )
                await self._store.record_step(repair_trace)
                record.total_prompt_tokens += repair_resp.usage.prompt_tokens
                record.total_completion_tokens += repair_resp.usage.completion_tokens
                record.total_cost_usd = round(
                    record.total_cost_usd + repair_resp.usage.estimated_cost_usd, 6
                )
                prev_code = current_code
                current_code = repaired_code
                record.final_code = current_code
                await self._store.upsert_task(record)

        # --- Final Blind Verification against hidden official unittest ---
        record.status = TaskStatus.VERIFYING
        await self._store.upsert_task(record)

        verify_step_idx = record.current_step + 1
        verify_idem_key = make_idempotency_key(
            run_id, task.task_id, verify_step_idx, StepPhase.BLIND_VERIFY, current_code
        )
        cached_verify = await self._store.get_step_by_idempotency_key(verify_idem_key)
        if cached_verify is not None:
            verify_trace = cached_verify
        else:
            score = await blind_verify(task, current_code, self._sandbox)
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
        record.final_code = current_code
        record.total_latency_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        if verify_trace.passed:
            record.status = TaskStatus.SUCCEEDED
            record.failure_category = FailureCategory.NONE
        elif circuit_tripped:
            record.status = TaskStatus.CIRCUIT_OPEN
            record.failure_category = FailureCategory.CIRCUIT_OPEN
        else:
            record.status = TaskStatus.FAILED
            record.failure_category = verify_trace.error_category

        await self._store.upsert_task(record)
        TASK_OUTCOMES_TOTAL.labels(
            mode=mode.value,
            status=record.status.value,
            failure_category=record.failure_category.value,
        ).inc()
        return record

    async def _get_or_create_selftest(
        self,
        *,
        run_id: str,
        instruct_prompt: str,
        candidate_code: str,
        record: TaskRecord,
        step_by_key: dict[tuple[int, StepPhase], StepTrace],
    ) -> str:
        # Persist agent-generated self-test under (0, StepPhase.SELF_TEST) so resume reuses it
        if (0, StepPhase.SELF_TEST) in step_by_key:
            return step_by_key[(0, StepPhase.SELF_TEST)].code_snapshot

        msgs = build_selftest_messages(instruct_prompt, candidate_code)
        resp = await self._llm.complete(
            msgs, model=self._settings.fast_model, temperature=0.0, max_tokens=1024
        )
        test_code = extract_python_code(resp.content)
        trace = StepTrace(
            run_id=run_id,
            task_id=record.task_id,
            step_idx=0,
            phase=StepPhase.SELF_TEST,
            idempotency_key=make_idempotency_key(
                run_id, record.task_id, 0, StepPhase.SELF_TEST, test_code
            ),
            code_snapshot=test_code,
            passed=True,
            prompt_tokens=resp.usage.prompt_tokens,
            completion_tokens=resp.usage.completion_tokens,
            llm_ms=resp.latency_ms,
            ttft_ms=resp.ttft_ms,
            model_used=resp.model,
        )
        await self._store.record_step(trace)
        record.total_prompt_tokens += resp.usage.prompt_tokens
        record.total_completion_tokens += resp.usage.completion_tokens
        record.total_cost_usd = round(record.total_cost_usd + resp.usage.estimated_cost_usd, 6)
        await self._store.upsert_task(record)
        return test_code
