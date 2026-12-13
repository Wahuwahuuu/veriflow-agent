"""EVOLUTION-only candidate construction and controlled two-round audit."""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path
from typing import Any

from veriflow.eval.report import audit_arm, require
from veriflow.llm.budget import BatchBudget, estimate_cost_usd, retrieval_quote
from veriflow.llm.client import validate_vector
from veriflow.protocols import ExperienceStore, LLMProvider, MeteredEmbedding
from veriflow.rsi.distiller import propose
from veriflow.rsi.gate import RegressionGate, compare_pairs
from veriflow.rsi.plan import GATE, Plan, dump, schedule
from veriflow.rsi.utility import checked_baseline, retire
from veriflow.rsi.validation import RuleRejected, near_duplicate, rule_hash
from veriflow.runtime import RuntimeContainer
from veriflow.schemas import ExperienceRule, FailureCategory, RunRecord
from veriflow.store.experiences import bank_digest


def accounting(budget: BatchBudget, expected: set[str]) -> dict[str, Any]:
    charges = budget.charges
    require(
        {c.key for c in charges} == expected and len(charges) == len(expected), "Unmatched requests"
    )
    by_model: dict[str, dict[str, Any]] = {}
    for c in charges:
        require(
            c.prompt_tokens is not None
            and c.completion_tokens is not None
            and not c.thinking
            and not c.fallback
            and c.estimated_cost_usd is not None
            and c.estimated_cost_usd <= c.estimated_reserved_usd
            and c.estimated_cost_usd
            == estimate_cost_usd(c.model, c.prompt_tokens, c.completion_tokens),
            "Unreconciled charge",
        )
        row = by_model.setdefault(c.model, dict(calls=0, input=0, output=0, usd=0.0))
        row["calls"] += 1
        row["input"] += c.prompt_tokens
        row["output"] += c.completion_tokens
        row["usd"] = round(row["usd"] + c.estimated_cost_usd, 6)
    require(
        len(charges) <= budget.max_calls and budget.estimated_usd <= budget.max_usd,
        "Stage exceeded",
    )
    return dict(calls=len(charges), estimated_usd=budget.estimated_usd, by_model=by_model)


async def distill(
    plan: Plan,
    db: ExperienceStore,
    llm: LLMProvider,
    embedding: MeteredEmbedding,
    budget: BatchBudget,
    root: Path,
) -> dict[str, Any]:
    """Persist validated intermediate results. Never persist discarded provider text."""
    review: dict[str, dict[str, str]] = {}
    unique: dict[str, ExperienceRule] = {}
    naive = []
    expected = set()
    cache = root / "validated"
    cache.mkdir(exist_ok=True)
    for tid, e in plan.evidence.items():
        item = review[tid] = {"pattern": e.pattern.value}
        try:
            raw = e.rule(e.raw_note, raw=True)
        except RuleRejected as exc:
            item.update(raw="safety_rejected", raw_reason=exc.reason)
        else:
            naive.append(raw)
            item["raw"] = raw.exp_id
        key = "judge/" + tid
        expected.add(key)
        path = cache / (rule_hash(key) + ".json")
        if not path.exists():
            response = await propose(e, llm, "qwen-max", budget)
            if response.upper() == "ABSTAIN":
                dump(path, {"status": "abstained"})
            else:
                try:
                    rule = e.rule(response)
                except RuleRejected as exc:
                    dump(path, {"status": "rejected", "reason": exc.reason})
                else:
                    dump(path, {"status": "valid", "text": rule.rule_text})
        decision = json.loads(path.read_bytes())
        text = decision.pop("text", None)
        item.update(decision)
        if text is not None:
            rule = e.rule(text)
            sha = rule_hash(rule.rule_text)
            if sha in unique:
                item.update(status="rejected", reason="duplicate", duplicate_of=unique[sha].exp_id)
            else:
                unique[sha] = rule
                item.update(exp_id=rule.exp_id, sha256=sha)
        print("judge", tid, item["pattern"], item["status"], flush=True)
    lessons = list(unique.values())
    vectors: list[list[float]] = []
    for offset in range(0, len(lessons), 10):
        batch = lessons[offset : offset + 10]
        key = f"bank/{offset // 10}"
        expected.add(key)
        texts = [r.rule_text for r in batch]
        path = cache / (rule_hash(key + "|" + "|".join(texts)) + ".json")
        if not path.exists():
            rows = await budget.request_input(
                key,
                "text-embedding-v4",
                retrieval_quote("".join(texts)),
                partial(embedding.embed_with_usage, texts),
            )

            require(len(rows) == len(texts), "Missing rule vectors")
            dump(path, [validate_vector(v) for v in rows])
        vectors.extend(json.loads(path.read_bytes()))
    accepted = []
    previous: list[list[float]] = []
    for lesson, vector in zip(lessons, vectors, strict=True):
        item = review[lesson.source_task_id]
        if near_duplicate(vector, previous):
            item.update(status="rejected", reason="near_duplicate")
            continue
        lesson.embedding = vector
        previous.append(vector)
        accepted.append(lesson)
        item.update(status="accepted")
    report = dict(
        decisions=review,
        accepted=len(accepted),
        naive=len(naive),
        ledger=accounting(budget, expected),
    )
    dump(root / "decisions.json", report)
    require(len(accepted) >= 2 and bool(naive), "Insufficient safe cross-task evidence")
    for lesson in [*accepted, *naive]:
        await db.save_experience(lesson)
    raw_digest = await db.freeze_bank("naive-v1")
    candidates = await db.list_experiences(version_tag="candidate")
    require(
        {r.exp_id for r in candidates} == {r.exp_id for r in accepted},
        "Unexpected candidate population",
    )
    return {**report, "digest": bank_digest(candidates), "naive_digest": raw_digest}


async def ensure_run(db: ExperienceStore, run: RunRecord) -> None:
    stored = await db.get_run(run.run_id)
    if not stored:
        await db.create_run(run)
    elif (
        stored.mode != run.mode
        or stored.dataset_split != run.dataset_split
        or stored.rsi_version != run.rsi_version
        or stored.model_name != run.model_name
        or stored.config_json != run.config_json
    ):
        raise ValueError("Run configuration drift")
    elif stored.status == "paused":
        await db.update_run(run.run_id, status="running", metrics_json={})


async def dispatch(
    plan: Plan, rt: RuntimeContainer, runs: list[RunRecord], budget: BatchBudget
) -> None:
    runner = rt.eval_runner
    if not runner:
        raise RuntimeError("No live provider")
    slots = asyncio.Semaphore(2)
    errors: list[Exception] = []

    async def job(run: RunRecord, tid: str) -> None:
        async with slots:
            if errors:
                return
            try:
                rec = await runner.execute_one(run_id=run.run_id, task=plan.tasks[tid])
                require(
                    rec.final_passed is not None
                    and rec.failure_category != FailureCategory.SANDBOX_ERROR,
                    "Unscored task",
                )
                print(
                    run.run_id,
                    tid,
                    rec.status.value,
                    rec.current_step,
                    "calls",
                    len(budget.charges),
                    "held_or_settled_usd",
                    budget.estimated_usd,
                    flush=True,
                )
            except Exception as error:
                errors.append(error)
                budget.pause()

    for group in schedule(runs):
        await asyncio.gather(*(job(run, tid) for run, tid in group))
        if errors:
            for run in runs:
                current = await rt.store.get_run(run.run_id)
                if current and current.status != "completed":
                    await rt.store.update_run(run.run_id, status="paused", metrics_json={})
            raise errors[0]


async def run_cohort(
    plan: Plan, rt: RuntimeContainer, stage: str, budget: BatchBudget, digest: str, root: Path
) -> dict[str, Any]:
    db = rt.store
    if not isinstance(db, ExperienceStore):
        raise TypeError("Experience transactions required")
    runs = plan.runs(stage, digest)
    rules = await db.list_experiences(version_tag="candidate", active_only=False)
    if stage == "gate":
        await db.verify_bank("candidate", digest)
    elif bank_digest(rules) != digest:
        # A process can exit after settling the complete calibration and before export.
        stored = await db.get_run(runs[0].run_id)
        require(stored is not None and stored.status == "completed", "Premature utility change")
        rules = [
            r.model_copy(update=dict(active=True, inject_count=0, pass_after_inject=0))
            for r in rules
        ]
    require(
        bank_digest(rules) == digest
        and {r.source_task_id for r in rules} <= plan.evidence.keys()
        and all(r.embedding is not None for r in rules),
        "Candidate changed or sources overlap",
    )
    if stage == "calibration":
        checked_baseline(runs[0].config_json)
    expected: set[str] = set()
    rankings: dict[str, list[dict[str, Any]]] = {}
    for run in runs:
        await ensure_run(db, run)
        await audit_arm(db, run, budget)
    for run in runs:
        for key, queries in plan.query_batches(run).items():
            expected.add(key)
            await rt.retriever.prefetch(root / "retrieval", key, queries)
    await dispatch(plan, rt, runs, budget)
    arms = []
    selections: dict[str, dict[str, list[str]]] = {}
    for run in runs:
        stored = await db.get_run(run.run_id)
        require(stored is not None and stored.status == "completed", "Incomplete cohort")
        arm = await audit_arm(db, stored or run, budget)
        arms.append(arm)
        require(
            arm["metrics"]["completed"] == len(run.config_json["task_ids"]), "Incomplete scores"
        )
        for s in await db.list_steps(run.run_id):
            if s.prompt_tokens:
                expected.add(f"{run.run_id}/{s.task_id}/{s.step_idx}/{s.phase.value}")
        if run.rsi_version == "candidate":
            selected = selections[run.run_id] = {}
            for tid in run.config_json["task_ids"]:
                snapshot = await db.retrieval_snapshot(run.run_id, tid)
                if snapshot is None or any(
                    r.source_task_id == tid or r.version_tag != "candidate" for r in snapshot
                ):
                    raise ValueError("Missing or contaminated snapshot")
                selected[tid] = [r.exp_id for r in snapshot]
                if not run.config_json["reuse_retrieval"]:
                    key = f"recall/{run.run_id}/{tid}"
                    ranking = rankings[tid] = rt.retriever.ranking(key)
                    require(
                        [r["exp_id"] for r in ranking if r["eligible"]][:3] == selected[tid],
                        "Ranking mismatch",
                    )
                    if ranking:
                        expected.add(key + "/rerank")
    summary: dict[str, Any] = dict(
        arms=arms, selections=selections, rankings=rankings, ledger=accounting(budget, expected)
    )
    if stage == "calibration":
        await db.apply_calibration(runs[0].run_id)
        updated = await db.list_experiences(version_tag="candidate", active_only=False)
        utility = []
        outcomes = {row["task_id"]: row["passed"] for row in arms[0]["tasks"]}
        picks = selections[runs[0].run_id]
        require(set().union(*picks.values()) <= {r.exp_id for r in updated}, "Unknown injection")
        for rule in updated:
            subset = [tid for tid, items in picks.items() if rule.exp_id in items]
            n = len(subset)
            hits = sum(outcomes[t] for t in subset)
            before = sum(plan.baseline[t] for t in subset)
            require(
                rule.inject_count == n
                and rule.pass_after_inject == hits
                and rule.active == (not retire(n, hits, before)),
                "Utility mismatch",
            )
            utility.append(
                dict(
                    exp_id=rule.exp_id,
                    source=rule.source_task_id,
                    count=n,
                    passes=hits,
                    baseline_passes=before,
                    baseline_rate_on_injected=before / n if n else None,
                    score=hits / n if n else None,
                    lift=(hits - before) / n if n else None,
                    active=rule.active,
                )
            )
        summary["utility"] = utility
        summary["active_count"] = sum(r.active for r in updated)
        if summary["active_count"]:
            summary["digest"] = await db.freeze_bank("candidate")
        else:
            summary["status"] = "all_retired"
            summary["digest"] = None
    else:
        require(selections[GATE[1]] == selections[GATE[3]], "Gate selection drift")
        require(
            bank_digest(await db.list_experiences(version_tag="candidate")) == digest,
            "Gate wrote to the bank",
        )
        scores = [{t["task_id"]: t["passed"] for t in row["tasks"]} for row in arms]
        summary["comparison"] = compare_pairs(plan.anchors, scores)
        summary["digest"] = digest
        dump(root / "paired.json", summary)
        decision = await RegressionGate(db).evaluate_and_promote(
            anchor_ids=plan.anchors,
            run_ids=GATE,
            digest=digest,
            baseline_version="v0",
            candidate_version="candidate",
            target_version="v1",
        )
        summary["verdict"] = decision.model_dump(mode="json")
    return summary
