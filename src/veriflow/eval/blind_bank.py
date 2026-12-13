"""A read-only view of a specific rejected bank. Never publish or relax production lookup."""

from __future__ import annotations

import json
import time

from psycopg.conninfo import make_conninfo

from veriflow.eval.blind_plan import AUDIT_SHA, BANKS, GATE_ID, SHADOW
from veriflow.eval.catalog import verified_bytes
from veriflow.eval.report import require
from veriflow.llm.client import validate_vector
from veriflow.rsi.plan import ROOT, SCHEMA
from veriflow.rsi.validation import validate_rule
from veriflow.schemas import ExperienceRule
from veriflow.store.checkpoints import Transaction
from veriflow.store.experiences import _rules, bank_digest
from veriflow.store.postgres_store import PostgresStateStore
from veriflow.store.recall import _PG, decode, terms


def aliases(rules: list[ExperienceRule], tag: str) -> list[ExperienceRule]:
    physical = "candidate" if tag == SHADOW else "naive-v1"
    require(
        tag in BANKS
        and len(rules) == (22 if tag == SHADOW else 33)
        and bank_digest(rules) == BANKS[tag],
        "Frozen bank drift",
    )
    for rule in rules:
        require(
            rule.active and rule.version_tag == physical and bool(rule.source_task_id),
            "Inactive rule or wrong bank",
        )
        validate_rule(rule.rule_text)
        if tag == SHADOW:
            require(rule.embedding is not None, "Missing shadow vector")
            validate_vector(rule.embedding or [])
    return [r.model_copy(update={"version_tag": tag}) for r in rules]


class ShadowBank(PostgresStateStore):
    def __init__(self, url: str):
        super().__init__(
            make_conninfo(
                url, options=f"-csearch_path={SCHEMA},public -cdefault_transaction_read_only=on"
            )
        )
        self.pg_ms = 0.0

    async def _check(self, tx: Transaction) -> None:
        await tx.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        safe = await tx.one(
            "SELECT current_schema() AS s,current_setting('transaction_read_only') AS ro"
        )
        require(safe["s"] == SCHEMA and safe["ro"] == "on", "Wrong experience backend")
        states = await (
            await tx.execute("SELECT version_tag,digest,state FROM experience_versions")
        ).fetchall()
        require(
            {r["version_tag"]: (r["digest"], r["state"]) for r in states}
            == {
                "candidate": (BANKS[SHADOW], "rejected"),
                "naive-v1": (BANKS["naive-v1"], "frozen"),
            },
            "Unexpected version or promotion",
        )
        audits = await (
            await tx.execute(
                "SELECT audit_id,baseline_version,candidate_version,approved,reason,details_json FROM gate_audits"
            )
        ).fetchall()
        require(len(audits) == 1, "Ambiguous rejection audit")
        a = audits[0]
        detail = json.loads(a["details_json"])
        require(
            a["audit_id"] == GATE_ID
            and not a["approved"]
            and a["candidate_version"] == "candidate"
            and a["baseline_version"] == "v0"
            and a["reason"] == "nonpositive_gain,no_repeated_gain"
            and detail["digest"] == BANKS[SHADOW]
            and not detail["approved"],
            "Rejected audit mismatch",
        )

    async def verify_readonly(self) -> dict[str, dict[str, ExperienceRule]]:
        receipt = json.loads(verified_bytes(ROOT / "gate.json", AUDIT_SHA))
        require(
            receipt["verdict"]["audit_id"] == GATE_ID
            and receipt["verdict"]["approved"] is False
            and receipt["digest"] == BANKS[SHADOW],
            "Gate receipt changed",
        )
        async with self._transaction() as tx:
            await self._check(tx)
            result = {}
            for tag, physical in (("naive-v1", "naive-v1"), (SHADOW, "candidate")):
                items = aliases(await _rules(tx, physical, True), tag)
                result[tag] = {r.exp_id: r for r in items}
            return result

    async def list_experiences(
        self, *, active_only: bool = True, version_tag: str | None = None
    ) -> list[ExperienceRule]:
        require(active_only and version_tag == "naive-v1", "Only the naive bank is listed")
        async with self._transaction() as tx:
            await self._check(tx)
            return aliases(await _rules(tx, version_tag, True), "naive-v1")

    async def hybrid_recall(
        self,
        *,
        query: str,
        lib_tags: list[str],
        vector: list[float] | None,
        version_tag: str,
        exclude_source: str,
        limit: int = 12,
    ) -> list[tuple[ExperienceRule, float]]:
        require(
            version_tag == SHADOW and bool(exclude_source) and limit == 12 and vector is not None,
            "Shadow-only recall",
        )
        validate_vector(vector or [])
        start = time.perf_counter()
        async with self._transaction() as tx:
            await self._check(tx)
            # Pin membership and scores in the very same read-only MVCC snapshot as the CTE.
            approved = aliases(await _rules(tx, "candidate", True), SHADOW)
            require(not any(r.source_task_id == exclude_source for r in approved), "Source overlap")
            rows = await (
                await tx.execute(
                    _PG,
                    " OR ".join(terms(query)),
                    json.dumps(vector),
                    lib_tags,
                    "candidate",
                    exclude_source,
                    limit,
                )
            ).fetchall()
        self.pg_ms = (time.perf_counter() - start) * 1000
        require(len(rows) == limit, "Incomplete shadow recall")
        return [
            (decode(row).model_copy(update={"version_tag": SHADOW}), float(row["score"]))
            for row in rows
        ]
