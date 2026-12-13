"""Shared experience storage, durable selections, utility settlement and publication."""

from __future__ import annotations

import hashlib
import json
import re

from veriflow.llm.client import validate_vector
from veriflow.protocols import CheckpointConflict
from veriflow.rsi.utility import checked_baseline, retire
from veriflow.rsi.validation import validate_rule
from veriflow.schemas import DatasetSplit, ExperienceRule, GateVerdict, RunMode
from veriflow.store.checkpoints import CheckpointTransactions, Transaction
from veriflow.store.recall import decode, recall


async def _lock_bank(tx: Transaction) -> None:
    # Only writers take the lock. No network calls run under a database transaction.
    if tx.lock:
        await tx.execute("SELECT pg_advisory_xact_lock(hashtext('veriflow.bank'))")


async def _open_bank(tx: Transaction, version: str) -> None:
    await _lock_bank(tx)
    if await tx.one("SELECT 1 FROM experience_versions WHERE version_tag=?", version):
        raise ValueError("Immutable experience version")


async def _rules(tx: Transaction, version: str | None, active: bool) -> list[ExperienceRule]:
    projection = "*,embedding::text AS embedding_json" if tx.lock else "*"
    query = f"SELECT {projection} FROM experiences WHERE 1=1"
    if active:
        query += " AND active"
    if version is not None:
        query += " AND version_tag=?"
    rows = await (
        await tx.execute(query + " ORDER BY exp_id", *(() if version is None else (version,)))
    ).fetchall()
    return [decode(r) for r in rows]


def bank_digest(rules: list[ExperienceRule]) -> str:
    records = [
        r.model_dump(mode="json", exclude={"version_tag", "created_at"})
        for r in sorted(rules, key=lambda r: r.exp_id)
        if r.active
    ]
    return hashlib.sha256(json.dumps(records, sort_keys=True, allow_nan=False).encode()).hexdigest()


async def _audit(tx: Transaction, verdict: GateVerdict, details: dict[str, object]) -> None:
    fields = verdict.model_dump(mode="json")
    cols = ",".join(fields)
    marks = ",".join("?" for _ in fields)
    await tx.execute(
        f"INSERT INTO gate_audits ({cols},details_json) VALUES ({marks},?)",
        *fields.values(),
        json.dumps(details, sort_keys=True, allow_nan=False),
    )


class ExperienceTransactions(CheckpointTransactions):
    async def save_experience(self, rule: ExperienceRule) -> None:
        validate_rule(rule.rule_text)
        if rule.embedding is not None:
            validate_vector(rule.embedding)
        if not 0 <= rule.pass_after_inject <= rule.inject_count or not rule.version_tag:
            raise ValueError("Invalid experience counters or version")
        async with self._transaction() as tx:
            await _open_bank(tx, rule.version_tag)
            if re.fullmatch(r"v\d+", rule.version_tag):
                raise ValueError("Published versions require a gate")
            tags = "lib_tags" if tx.lock else "lib_tags_json"
            embedding = "embedding" if tx.lock else "embedding_json"
            vector = "?::vector" if tx.lock else "?"
            libraries = sorted(set(rule.lib_tags))
            await tx.execute(
                f"""INSERT INTO experiences (
                   exp_id,version_tag,pattern_type,{tags},error_category,rule_text,source_task_id,
                   {embedding},inject_count,pass_after_inject,active,created_at
                   ) VALUES (?,?,?,?,?,?,?,{vector},?,?,?,?)
                   ON CONFLICT(exp_id) DO NOTHING""",
                rule.exp_id,
                rule.version_tag,
                rule.pattern_type.value,
                libraries if tx.lock else json.dumps(libraries),
                rule.error_category.value,
                rule.rule_text,
                rule.source_task_id,
                json.dumps(rule.embedding) if rule.embedding is not None else None,
                rule.inject_count,
                rule.pass_after_inject,
                rule.active,
                rule.created_at.isoformat(),
            )
            saved = await tx.one(
                "SELECT version_tag,rule_text,source_task_id,pattern_type FROM experiences WHERE exp_id=?",
                rule.exp_id,
            )
            if dict(saved) != {
                "version_tag": rule.version_tag,
                "rule_text": rule.rule_text,
                "source_task_id": rule.source_task_id,
                "pattern_type": rule.pattern_type.value,
            }:
                raise CheckpointConflict("Conflicting experience identity")

    async def list_experiences(
        self, *, active_only: bool = True, version_tag: str | None = None
    ) -> list[ExperienceRule]:
        async with self._transaction() as tx:
            return await _rules(tx, version_tag, active_only)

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
        async with self._transaction() as tx:
            return await recall(tx, query, lib_tags, vector, version_tag, exclude_source, limit)

    async def retrieval_snapshot(self, run_id: str, task_id: str) -> list[ExperienceRule] | None:
        async with self._transaction() as tx:
            row = await tx.one(
                "SELECT rules_json FROM retrieval_snapshots WHERE run_id=? AND task_id=?",
                run_id,
                task_id,
            )
            if row is None:
                return None
            return [ExperienceRule.model_validate(item) for item in json.loads(row["rules_json"])]

    async def save_retrieval_snapshot(
        self, run_id: str, task_id: str, rules: list[ExperienceRule], *, epoch: int | None = None
    ) -> None:
        if len(rules) > 3 or len({r.exp_id for r in rules}) != len(rules):
            raise ValueError("Invalid selection")
        encoded = json.dumps(
            [r.model_dump(mode="json", exclude={"embedding"}) for r in rules],
            sort_keys=True,
            allow_nan=False,
        )
        async with self._transaction() as tx:
            run = await self._lock_run(tx, run_id)
            if (
                run.dataset_split != DatasetSplit.EVOLUTION
                or task_id not in run.config_json.get("task_ids", [])
                or run.mode not in (RunMode.GATED_RSI, RunMode.NAIVE_MEMORY)
            ):
                raise ValueError("No experience snapshot writes on this split or mode")
            task = await tx.one(
                "SELECT lease_epoch FROM tasks WHERE run_id=? AND task_id=?" + tx.lock,
                run_id,
                task_id,
            )
            if epoch is not None or task is not None:
                self._fence(task, epoch)
            version = "naive-v1" if run.mode == RunMode.NAIVE_MEMORY else run.rsi_version
            for r in rules:
                validate_rule(r.rule_text)
                row = await tx.one(
                    "SELECT version_tag,rule_text,source_task_id FROM experiences WHERE exp_id=? AND active",
                    r.exp_id,
                )
                if (
                    not row
                    or r.source_task_id == task_id
                    or r.version_tag != version
                    or dict(row)
                    != {
                        "version_tag": version,
                        "rule_text": r.rule_text,
                        "source_task_id": r.source_task_id,
                    }
                ):
                    raise ValueError("Cross-version or same-source selection")
            await tx.execute(
                """INSERT INTO retrieval_snapshots(run_id,task_id,version_tag,rules_json)
                      VALUES(?,?,?,?) ON CONFLICT DO NOTHING""",
                run_id,
                task_id,
                version,
                encoded,
            )
            saved = await tx.one(
                "SELECT rules_json FROM retrieval_snapshots WHERE run_id=? AND task_id=?",
                run_id,
                task_id,
            )
            if saved["rules_json"] != encoded:
                raise CheckpointConflict("Retrieval snapshot changed")

    async def update_experience_utility(self, exp_id: str, *, passed: bool) -> None:
        """Legacy single update. Frozen versions cannot be changed."""
        async with self._transaction() as tx:
            await _lock_bank(tx)
            row = await tx.one("SELECT version_tag FROM experiences WHERE exp_id=?", exp_id)
            if not row:
                raise ValueError("Missing experience")
            await _open_bank(tx, row["version_tag"])
            await _apply(tx, exp_id, 1, int(passed))

    async def apply_calibration(self, run_id: str) -> int:
        """Consume a complete run's unique injections exactly once, under the run and bank locks."""
        async with self._transaction() as tx:
            run = await self._lock_run(tx, run_id)
            if (
                run.dataset_split != DatasetSplit.EVOLUTION
                or run.status != "completed"
                or run.mode != RunMode.GATED_RSI
                or run.config_json.get("rsi_stage") != "calibration"
            ):
                raise ValueError("No utility writes outside completed EVOLUTION calibration")
            baseline = checked_baseline(run.config_json)
            await _lock_bank(tx)
            scores = await (
                await tx.execute(
                    "SELECT task_id,final_passed,status,failure_category FROM tasks WHERE run_id=?"
                    + tx.lock,
                    run_id,
                )
            ).fetchall()
            if {row["task_id"] for row in scores} != baseline.keys() or any(
                row["final_passed"] is None
                or row["failure_category"] == "SANDBOX_ERROR"
                or row["status"] != ("SUCCEEDED" if row["final_passed"] else "FAILED")
                for row in scores
            ):
                raise CheckpointConflict("Invalid calibration scores")
            final = {row["task_id"]: bool(row["final_passed"]) for row in scores}
            rows = await (
                await tx.execute(
                    """SELECT i.exp_id,i.task_id,i.settled,e.source_task_id,e.version_tag
                   FROM experience_injections i JOIN experiences e USING(exp_id) WHERE i.run_id=?""",
                    run_id,
                )
            ).fetchall()
            if not rows or all(r["settled"] for r in rows):
                return 0
            await _open_bank(tx, run.rsi_version)
            groups: dict[str, set[str]] = {}
            for row in rows:
                tid = row["task_id"]
                assigned = groups.setdefault(row["exp_id"], set())
                if (
                    row["settled"]
                    or tid not in final
                    or tid == row["source_task_id"]
                    or tid in assigned
                    or row["version_tag"] != run.rsi_version
                ):
                    raise CheckpointConflict("Invalid calibration injection")
                assigned.add(tid)
            for eid, ids in groups.items():
                hits = sum(final[tid] for tid in ids)
                before = sum(baseline[tid] for tid in ids)
                result = await tx.execute(
                    """UPDATE experiences SET inject_count=?,pass_after_inject=?,active=?
                       WHERE exp_id=? AND active AND inject_count=0 AND pass_after_inject=0""",
                    len(ids),
                    hits,
                    not retire(len(ids), hits, before),
                    eid,
                )
                if result.rowcount != 1:
                    raise CheckpointConflict("Candidate already calibrated or inactive")
            result = await tx.execute(
                "UPDATE experience_injections SET settled=1 WHERE run_id=? AND settled=0", run_id
            )
            if result.rowcount != len(rows):
                raise CheckpointConflict("Unaccounted injections")
            return int(result.rowcount)

    async def freeze_bank(self, version: str) -> str:
        async with self._transaction() as tx:
            await _lock_bank(tx)
            rules = await _rules(tx, version, True)
            if not rules:
                raise ValueError("Refusing to freeze an empty version")
            digest = bank_digest(rules)
            await tx.execute(
                "INSERT INTO experience_versions VALUES(?,?,'frozen') ON CONFLICT DO NOTHING",
                version,
                digest,
            )
            row = await tx.one(
                "SELECT digest,state FROM experience_versions WHERE version_tag=?", version
            )
            if row["digest"] != digest or row["state"] != "frozen":
                raise ValueError("Frozen bank mismatch")
            return digest

    async def verify_bank(self, version: str, digest: str) -> None:
        async with self._transaction() as tx:
            row = await tx.one(
                "SELECT digest,state FROM experience_versions WHERE version_tag=?", version
            )
            expected = "published" if re.fullmatch(r"v[1-9]\d*", version) else "frozen"
            if (
                not row
                or row["state"] != expected
                or row["digest"] != digest
                or bank_digest(await _rules(tx, version, True)) != digest
            ):
                raise ValueError("Bank absent, modified or unavailable")

    async def record_gate_audit(self, verdict: GateVerdict) -> None:
        if verdict.approved:
            raise ValueError("Approval requires atomic publication")
        async with self._transaction() as tx:
            await _audit(tx, verdict, {})

    async def promote_experiences(self, candidate_version: str, target_version: str) -> int:
        raise ValueError("Use commit_gate for atomic publication")

    async def commit_gate(
        self, verdict: GateVerdict, *, target_version: str, digest: str, evidence: dict[str, object]
    ) -> None:
        version = verdict.candidate_version
        async with self._transaction() as tx:
            await _lock_bank(tx)
            row = await tx.one(
                "SELECT * FROM experience_versions WHERE version_tag=?" + tx.lock, version
            )
            rules = await _rules(tx, version, True)
            if (
                not row
                or row["state"] != "frozen"
                or row["digest"] != digest
                or not rules
                or bank_digest(rules) != digest
            ):
                raise ValueError("Missing or changed gate candidate")
            if (
                not re.fullmatch(r"v[1-9]\d*", target_version)
                or target_version in (version, verdict.baseline_version)
                or version == "naive-v1"
            ):
                raise ValueError("Invalid gate versions")
            from veriflow.rsi.gate import check_registration, compare_pairs, paired_verdict

            ids, score_maps, runs = (
                evidence.get("anchor_ids"),
                evidence.get("scores"),
                evidence.get("run_ids"),
            )
            if (
                not isinstance(ids, list)
                or not isinstance(score_maps, list)
                or not isinstance(runs, list)
                or len(set(runs)) != 4
                or len(runs) != 4
            ):
                raise ValueError("Missing paired evidence")
            registered = [await self._lock_run(tx, rid) for rid in runs]
            policy = check_registration(registered, ids, verdict.baseline_version, version, digest)
            paired = compare_pairs(ids, score_maps)
            paired.update(run_ids=runs, policy_sha256=policy)
            expected = paired_verdict(paired, verdict.baseline_version, version, digest)
            if (
                evidence != paired
                or verdict.model_copy(update={"created_at": expected.created_at}) != expected
            ):
                raise ValueError("Inconsistent gate evidence")
            for i, rid in enumerate(runs):
                scored = await (
                    await tx.execute(
                        "SELECT task_id,final_passed,status,failure_category FROM tasks WHERE run_id=?"
                        + tx.lock,
                        rid,
                    )
                ).fetchall()
                if (
                    any(
                        s["final_passed"] is None
                        or s["status"] != ("SUCCEEDED" if s["final_passed"] else "FAILED")
                        or s["failure_category"] == "SANDBOX_ERROR"
                        for s in scored
                    )
                    or {s["task_id"]: bool(s["final_passed"]) for s in scored} != score_maps[i]
                ):
                    raise CheckpointConflict("Outcomes changed before publication")
            await _audit(tx, verdict, {**evidence, "digest": digest, "target": target_version})
            if verdict.approved:
                if verdict.anchor_total < 1 or verdict.regressed or verdict.net_gain <= 0:
                    raise ValueError("Ineligible promotion")
                if await _rules(tx, target_version, False):
                    raise ValueError("Target already exists")
                await tx.execute(
                    "INSERT INTO experience_versions VALUES(?,?,'published')",
                    target_version,
                    digest,
                )
                changed = await tx.execute(
                    "UPDATE experiences SET version_tag=? WHERE version_tag=? AND active",
                    target_version,
                    version,
                )
                if (
                    changed.rowcount != len(rules)
                    or bank_digest(await _rules(tx, target_version, True)) != digest
                ):
                    raise CheckpointConflict("Partial promotion")
            await tx.execute(
                "UPDATE experience_versions SET state=? WHERE version_tag=?",
                "promoted" if verdict.approved else "rejected",
                version,
            )


async def _apply(tx: Transaction, exp_id: str, n: int, hits: int) -> None:
    result = await tx.execute(
        """UPDATE experiences SET
        active=CASE WHEN inject_count+?>=5 AND (pass_after_inject+?)*10 < 3*(inject_count+?)
                   THEN FALSE ELSE active END,
        inject_count=inject_count+?, pass_after_inject=pass_after_inject+?
        WHERE exp_id=?""",
        n,
        hits,
        n,
        n,
        hits,
        exp_id,
    )
    if result.rowcount != 1:
        raise CheckpointConflict("Unknown experience")
