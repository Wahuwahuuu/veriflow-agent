"""Release only cohort statistics, after every paired outcome and charge is present."""

from __future__ import annotations

import math
from itertools import combinations
from typing import Any

from veriflow.eval.blind_plan import ANCHOR, ARMS, GATE_ID, SHADOW
from veriflow.eval.report import require


def latencies(values: list[float | None]) -> dict[str, Any]:
    valid = sorted(v for v in values if v is not None)
    require(all(math.isfinite(v) and v >= 0 for v in valid), "Invalid timing")
    return dict(
        n=len(valid),
        missing=len(values) - len(valid),
        total_ms=round(sum(valid), 2),
        p95_ms=round(valid[math.ceil(0.95 * len(valid)) - 1], 2) if valid else None,
    )


def summarize(
    arms: list[dict[str, Any]],
    ids: list[str],
    ledger: dict[str, Any],
    retrieval: dict[str, Any],
    policy: str,
) -> dict[str, Any]:
    require(
        bool(ids)
        and len(set(ids)) == len(ids)
        and len(arms) == 4
        and len(retrieval["shadow"]) == len(retrieval["naive"]) == len(ids),
        "Incomplete cohort",
    )
    scores = {}
    result = {}
    overhead = sum(m["usd"] for model, m in ledger["by_model"].items() if model != "qwen-plus")
    extra_tokens = sum(
        m["input"] for model, m in ledger["by_model"].items() if model != "qwen-plus"
    )
    for arm, (slug, _, tag, label) in zip(arms, ARMS, strict=True):
        require(
            arm["run_id"] == "m5b-" + slug
            and arm["status"] == "completed"
            and [r["task_id"] for r in arm["tasks"]] == ids
            and arm["metrics"]["completed"] == len(ids),
            "Incomplete or misaligned arm",
        )
        values = [t["passed"] for t in arm["tasks"]]
        require(all(type(value) is bool for value in values), "Unfinished pair")
        scores[slug] = values
        metrics = arm["metrics"]
        result[slug] = dict(
            label=label,
            version=tag,
            run_id=arm["run_id"],
            **metrics,
            all_tokens=metrics["total_tokens"] + (extra_tokens if tag == SHADOW else 0),
            all_usd=round(metrics["estimated_usd"] + (overhead if tag == SHADOW else 0), 6),
        )
    paired = []
    for left, right in combinations(scores, 2):
        pairs = list(zip(scores[left], scores[right], strict=True))
        gain = sum(not a and b for a, b in pairs)
        loss = sum(a and not b for a, b in pairs)
        paired.append(
            dict(
                left=left,
                right=right,
                gains=gain,
                regressions=loss,
                net=gain - loss,
                both_pass=sum(a and b for a, b in pairs),
                both_fail=sum(not a and not b for a, b in pairs),
            )
        )
    timings = {"embedding_batches": latencies(retrieval["batches_ms"])}
    for name in ("naive", "shadow"):
        rows = retrieval[name]
        timings[name] = {
            **latencies([r["total_ms"] for r in rows]),
            "nonempty": sum(bool(r["ids"]) for r in rows),
            "injected": sum(len(r["ids"]) for r in rows),
        }
    for name in ("pg_ms", "rerank_ms"):
        timings[name] = latencies([r[name] for r in retrieval["shadow"]])
    by_exposure = []
    for supplied in (True, False):
        subset = [i for i, r in enumerate(retrieval["shadow"]) if bool(r["ids"]) == supplied]
        a, b = scores["production"], scores["shadow"]
        by_exposure.append(
            dict(
                memory=supplied,
                n=len(subset),
                production=sum(a[i] for i in subset),
                shadow=sum(b[i] for i in subset),
                gains=sum(not a[i] and b[i] for i in subset),
                regressions=sum(a[i] and not b[i] for i in subset),
            )
        )
    require(
        round(sum(row["all_usd"] for row in result.values()), 6) == ledger["estimated_usd"]
        and sum(row["all_tokens"] for row in result.values())
        == sum(m["input"] + m["output"] for m in ledger["by_model"].values()),
        "Unreconciled retrieval accounting",
    )
    return dict(
        anchor=ANCHOR,
        policy_sha256=policy,
        audit=GATE_ID,
        production="v0",
        shadow=SHADOW,
        arms=result,
        pairs=paired,
        shadow_exposure=by_exposure,
        ledger=ledger,
        retrieval=timings,
    )
