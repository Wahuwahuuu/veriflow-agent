"""Generate a single rule from the public trajectory and a narrow offline score."""

from __future__ import annotations

import ast
import builtins
import re
from dataclasses import dataclass

from veriflow.config import Settings
from veriflow.context.sanitizer import wrap_untrusted_output
from veriflow.eval.blind_verify import safe_error_type
from veriflow.eval.dataset import CORE_SANDBOX_LIBS, STDLIB_311
from veriflow.llm.budget import BatchBudget, request_cost_bound
from veriflow.llm.prompts import SYSTEM_DISTILL_PROMPT
from veriflow.protocols import EmbeddingProvider, LLMProvider, StateStore
from veriflow.rsi.validation import rule_hash, validate_rule
from veriflow.schemas import (
    BenchmarkTask,
    DatasetSplit,
    ExperienceRule,
    FailureCategory,
    PatternType,
    StepPhase,
    StepTrace,
)

JUDGE_OUTPUT = 160
_SENSITIVE_NAME = re.compile(
    r"\w*(?:passw(?:or)?d|secret|credential|auth(?:orization)?|api_?key|access_?token)\w*", re.I
)


@dataclass(frozen=True)
class Evidence:
    source: str
    libraries: list[str]
    category: FailureCategory
    pattern: PatternType
    summary: str
    raw_note: str
    forbidden: tuple[str, ...]

    def messages(self) -> list[dict[str, str]]:
        return [
            {"role": "system", "content": SYSTEM_DISTILL_PROMPT},
            {"role": "user", "content": self.summary},
        ]

    def rule(self, text: str, *, raw: bool = False) -> ExperienceRule:
        lesson = validate_rule(text, forbidden=self.forbidden)
        version = "naive-v1" if raw else "candidate"
        return ExperienceRule(
            exp_id=version + "-" + rule_hash(self.source + " " + lesson)[:16],
            version_tag=version,
            rule_text=lesson,
            pattern_type=self.pattern,
            lib_tags=self.libraries,
            error_category=self.category,
            source_task_id=self.source,
        )


def _public(text: str, limit: int) -> str:
    # Quoted literals, addresses and numeric examples carry no reusable evidence.
    value = re.sub(r"""https?://\S+|(['"]).*?\1|\b\d+(?:\.\d+)?\b""", " ", text)
    value = re.sub(r"(?im)^.*(?:password|secret|authorization|api.key|access.token).*$", "", value)
    return " ".join(value.encode("ascii", "ignore").decode().split())[:limit]


def _excerpt(code: str, limit: int) -> str:
    """Bound public structure, remove docstrings, comments and example string values."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return "[unparseable public code]"
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and ast.get_docstring(node, clean=False) is not None
        ):
            node.body = node.body[1:] or [ast.Pass()]
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, bytes)) and node.value:
            node.value = "..." if isinstance(node.value, str) else b"..."
    try:
        clean = ast.unparse(tree)
    except (ValueError, RecursionError):
        return "[unparseable public code]"
    # String values are already masked. Keep the signature and argument order visible.
    clean = _SENSITIVE_NAME.sub("redacted", clean)
    clean = clean.encode("ascii", "replace").decode()
    if len(clean) <= limit:
        return clean
    head = limit // 2
    omission = "\n[...]\n"
    return clean[:head] + omission + clean[-(limit - head - len(omission)) :]


def _calls(code: str) -> tuple[list[str], set[str]]:
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return [], set()
    ops = []
    forbidden = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            forbidden.add(node.name)
        if isinstance(node, (ast.Name, ast.arg)):
            name = node.id if isinstance(node, ast.Name) else node.arg
            if name.startswith("_") and not name.startswith("__"):
                forbidden.add(name)
        if isinstance(node, ast.Call):
            op = node.func
            label = (
                op.attr
                if isinstance(op, ast.Attribute)
                else op.id
                if isinstance(op, ast.Name)
                else ""
            )
            if (
                label
                and not label.startswith("_")
                and label not in ops
                and not _SENSITIVE_NAME.search(label)
            ):
                ops.append(label)
    public = {name.casefold() for name in set(dir(builtins)) | STDLIB_311 | CORE_SANDBOX_LIBS}
    # A local declaration stays private even when it is called. Constants are not identifiers.
    return ops, {name for name in forbidden if name.casefold() not in public}


def prepare(task: BenchmarkTask, traces: list[StepTrace]) -> Evidence:
    if (
        task.split != DatasetSplit.EVOLUTION
        or not traces
        or any(s.task_id != task.task_id or s.run_id != traces[0].run_id for s in traces)
    ):
        raise ValueError("Anti-leakage violation: inconsistent trajectory provenance")
    blind = [s for s in traces if s.phase == StepPhase.BLIND_VERIFY]
    tests = [s for s in traces if s.phase == StepPhase.SELF_TEST and s.step_idx > 0]
    if (
        len(blind) != 1
        or blind[0] != traces[-1]
        or not tests
        or blind[0].error_category == FailureCategory.SANDBOX_ERROR
    ):
        raise ValueError("No complete, scored public trajectory")
    final = blind[0]
    category = final.error_category
    pattern = (
        PatternType.POSITIVE if final.passed and tests[-1].passed else PatternType.ANTI_PATTERN
    )
    behavior = (
        "preserve public solution technique"
        if pattern == PatternType.POSITIVE
        else (
            "generated test overconstraint only, final solution passed"
            if final.passed
            else "public coverage gap only, do not guess private causes"
            if tests[-1].passed
            else "observable public failure or flawed test"
        )
    )
    failure = next((s for s in reversed(tests) if not s.passed), None)
    diagnostic = _public(failure.stderr_compact, 320) if failure else ""
    suite = next(
        (s.code_snapshot for s in traces if s.phase == StepPhase.SELF_TEST and s.step_idx == 0), ""
    )
    first = next((s.code_snapshot for s in traces if s.phase == StepPhase.GENERATE), "")
    before, _ = _calls(first)
    candidate = tests[-1].code_snapshot or next(
        (
            s.code_snapshot
            for s in reversed(traces)
            if s.phase in (StepPhase.REPAIR, StepPhase.GENERATE)
        ),
        "",
    )
    calls, names = _calls(candidate)
    assertions, extra = _calls(suite)
    libs_in_use = {lib.casefold() for lib in task.libs}
    private = {name for name in names | extra if name.casefold() not in libs_in_use}
    forbidden = tuple(sorted({task.entry_point, task.task_id} | private))
    added = [c for c in calls if c not in before]
    libs = ", ".join(task.libs) or "stdlib"
    detail = (
        f"Libraries: {libs[:120]}\nPublic contract: {_public(task.instruct_prompt, 450)}\n"
        f"Calls: {', '.join(calls)[:190]}\nNew calls: {', '.join(added)[:85]}\n"
        f"Check calls: {', '.join(assertions)[:105]}\nPublic results: {[s.passed for s in tests]}\n"
        f"Public diagnostic: {diagnostic[:180]}\n"
        f"Public candidate excerpt:\n{_excerpt(candidate, 1100)}\n"
        f"Agent public self-test excerpt:\n{_excerpt(suite, 850)}"
    )
    wrapped, _ = wrap_untrusted_output(detail, max_chars=3500)
    summary = (
        f"Pattern: {pattern.value}. Focus: {behavior}.\n"
        f"Score: {final.passed}. Category: {category.value}. "
        f"Allowlisted type: {safe_error_type(final.error_signature)}.\n{wrapped}"
    )

    # Simple, unjudged observation for the ungated arm. Never include source code or a private score.
    def labels(items: list[str], limit: int) -> str:
        kinds = {
            "assertTrue": "truthiness",
            "assertFalse": "falsiness",
            "assertIsNone": "absence",
            "assertIsNotNone": "presence",
        }
        values = [kinds.get(s, s.removeprefix("assert")) for s in items if s not in forbidden]
        return (
            ", ".join(v for v in values[:limit] if re.fullmatch("[A-Za-z]{2,18}", v))
            or "unspecified"
        )

    note = (
        f"Libraries {labels(task.libs, 3)}. Observed calls {labels(calls, 5)}. "
        f"Public checks {labels(assertions, 4)}. Last public check {'passed' if tests[-1].passed else 'failed'}."
    )
    return Evidence(task.task_id, task.libs, category, pattern, summary, note, forbidden)


async def propose(
    evidence: Evidence, llm: LLMProvider, model: str, budget: BatchBudget | None = None
) -> str:
    messages = evidence.messages()
    charge = (
        budget.reserve(
            "judge/" + evidence.source, model, request_cost_bound(model, messages, JUDGE_OUTPUT)
        )
        if budget
        else None
    )
    reply = await llm.complete(
        messages, model=model, temperature=0.0, max_tokens=JUDGE_OUTPUT, enable_thinking=False
    )
    if budget and charge:
        budget.settle(charge, reply)
    return reply.content.strip()


class ExperienceDistiller:
    """Legacy single-item API. The frozen cycle handles deduplication and batched embedding."""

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
        self, *, task: BenchmarkTask, traces: list[StepTrace], candidate_version: str = "candidate"
    ) -> ExperienceRule:
        evidence = prepare(task, traces)
        run = await self._store.get_run(traces[0].run_id)
        if (
            run is None
            or run.dataset_split != DatasetSplit.EVOLUTION
            or task.task_id not in run.config_json.get("task_ids", [])
            or task.task_id.startswith("BigCodeBench/")
        ):
            raise ValueError("Anti-leakage violation: benchmark rules require the frozen cycle")
        text = await propose(evidence, self._llm, self._settings.judge_model)
        if text == "ABSTAIN":
            raise ValueError("No eligible rule")
        rule = evidence.rule(text).model_copy(update={"version_tag": candidate_version})
        if self._embedding is not None:
            (rule.embedding,) = await self._embedding.embed([rule.rule_text])
        await self._store.save_experience(rule)
        return rule
