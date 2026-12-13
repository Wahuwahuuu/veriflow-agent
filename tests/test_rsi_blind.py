"""Entirely synthetic blind fixtures. Real blind tasks are never part of CI."""

import io
import json
import sqlite3
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import psycopg
import pytest
from psycopg import sql
from scripts import run_blind as cli

from tests.middleware import SCHEMA, Middleware
from tests.test_rsi_cycle import Controlled
from veriflow.eval import blind_bank, blind_plan
from veriflow.eval.blind_bank import ShadowBank
from veriflow.eval.blind_batch import BlindCheckpoints, register, release
from veriflow.eval.blind_plan import SHADOW, BlindCatalog, digest, runs, schedule, sha
from veriflow.eval.blind_retrieval import mandatory, selections
from veriflow.eval.blind_summary import summarize
from veriflow.harness.engine import HarnessEngine
from veriflow.llm.budget import BatchBudget
from veriflow.protocols import ExperienceStore
from veriflow.rsi.artifacts import dump
from veriflow.schemas import (
    DatasetSplit,
    ExperienceRule,
    FailureCategory,
    GateVerdict,
    SandboxResult,
)
from veriflow.store.experiences import _audit
from veriflow.store.postgres_store import PostgresStateStore

IDS = {f"BigCodeBench/{900000 + i}": ["numpy"] for i in range(49)}
PRIVATE = "private_canary"
PROMPT = "Review numpy array alignment."


def bank_rows(version, size):
    return [
        ExperienceRule(
            exp_id=f"{version}/{i}",
            version_tag=version,
            rule_text="Check array alignment.",
            source_task_id=f"source/{i}",
            lib_tags=["numpy"],
            embedding=([1.0] + [0.0] * 1023 if version != "naive-v1" else None),
        )
        for i in range(size)
    ]


def fake_bank():
    bank = AsyncMock(spec=ExperienceStore)
    bank.pg_ms = 1.0
    naive = bank_rows("naive-v1", 33)
    shadow = bank_rows(SHADOW, 22)
    bank.list_experiences.return_value = naive
    bank.hybrid_recall.return_value = [(r, 0.5) for r in shadow[:12]]
    bank.verify_readonly = AsyncMock(
        return_value={
            "naive-v1": {r.exp_id: r for r in naive},
            SHADOW: {r.exp_id: r for r in shadow},
        }
    )
    return bank


def fake_catalog(tmp_path):
    shard = tmp_path / "shard"
    (shard / "private").mkdir(parents=True)
    key = sha(PRIVATE.encode())
    (shard / "private" / key).write_text(PRIVATE)
    path = shard / "public.json"
    dump(
        path,
        {
            tid: dict(instruct_prompt=PROMPT, entry_point="task_func", suite_sha256=key)
            for tid in IDS
        },
    )
    return BlindCatalog(shard, IDS, sha(path.read_bytes()))


def test_catalog_cannot_cherry_pick_or_mix_splits(tmp_path):
    catalog = fake_catalog(tmp_path)
    tasks = catalog.select(DatasetSplit.HELD_OUT)
    assert [t.task_id for t in tasks] == list(IDS)
    assert PRIVATE not in repr(tasks)
    for kwargs in [dict(limit=1), dict(ids=list(IDS)), dict(ids=[])]:
        with pytest.raises(RuntimeError):
            catalog.select(DatasetSplit.HELD_OUT, **kwargs)
    with pytest.raises(RuntimeError):
        catalog.select(DatasetSplit.EVOLUTION)
    with pytest.raises(RuntimeError):
        catalog.suite_ref(tasks[0].model_copy(update={"instruct_prompt": "changed"}))
    with pytest.raises(RuntimeError):
        runs([tasks[0], tasks[0]], "same")
    with pytest.raises(RuntimeError):
        runs([tasks[0].model_copy(update={"split": DatasetSplit.EVOLUTION})], "same")
    records = runs(tasks, "same")
    assert [r.rsi_version for r in records] == ["v0", "v0", "naive-v1", SHADOW]
    order = schedule(records, tasks)
    assert len(order) == 196
    assert all(
        order[4 * i + k] == (records[(i + k) % 4], task)
        for i, task in enumerate(tasks)
        for k in range(4)
    )
    assert len(mandatory(tasks)) == 397 and not catalog.verified_suites


def test_projection_rejects_drift_and_discards_other_rows_and_reference(tmp_path, monkeypatch):
    pa = pytest.importorskip("pyarrow")
    pq = pytest.importorskip("pyarrow.parquet")
    buf = io.BytesIO()
    pq.write_table(
        pa.table(
            dict(
                task_id=[*IDS, "unrelated"],
                instruct_prompt=[PROMPT] * 49 + ["excluded"],
                entry_point=["task_func"] * 50,
                test=[PRIVATE] * 49 + ["other_suite"],
                canonical_solution=["discard_me"] * 50,
            )
        ),
        buf,
    )
    raw = buf.getvalue()
    monkeypatch.setattr(blind_plan, "PARQUET_SHA256", sha(raw))
    target = tmp_path / "shard"
    with pytest.raises(RuntimeError):
        blind_plan.project(raw + b"x", target, IDS)
    blind_plan.project(raw, target, IDS)
    public = (target / "public.json").read_text()
    assert set(json.loads(public)) == set(IDS)
    assert all(s not in public for s in (PRIVATE, "discard_me", "excluded", "other_suite"))
    assert [p.read_text() for p in (target / "private").iterdir()] == [PRIVATE]
    with pytest.raises(RuntimeError):
        blind_plan.project(raw, target, IDS)


async def test_no_prepare_or_run_on_drift(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "registration", lambda: {"frozen": True})
    monkeypatch.setattr(cli, "membership", lambda: pytest.fail("opened early"))
    monkeypatch.setattr(cli, "_download_parquet", lambda: pytest.fail("opened early"))
    with pytest.raises(RuntimeError, match="Pre-registration"):
        await cli.execute("prepare")
    dump(tmp_path / "registration.json", {"frozen": False})
    with pytest.raises(RuntimeError, match="mismatch"):
        await cli.execute("run")
    dump(tmp_path / "summary.json", {})
    with pytest.raises(RuntimeError, match="already closed"):
        await cli.execute("run")


async def test_blind_four_way_resume_release_and_erase(tmp_path, monkeypatch, capsys):
    catalog = fake_catalog(tmp_path)
    tasks = catalog.select(DatasetSplit.HELD_OUT)
    bank = fake_bank()
    banks = await bank.verify_readonly()
    mock = Controlled()
    fake = AsyncMock()
    fake.remaining.return_value = 0

    async def score(code, suite):
        if suite == PRIVATE:
            return SandboxResult(
                exit_code=1, passed=False, stderr=PRIVATE, error_category=FailureCategory.ASSERTION
            )
        return SandboxResult(exit_code=0, passed=True)

    fake.execute.side_effect = score
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "DockerSandboxPool", lambda *a, **k: fake)
    config = {"policy": "fixture"}
    monkeypatch.setattr(cli, "registration", lambda: config)
    dump(tmp_path / "registration.json", config)
    protected = mandatory(tasks)
    policy = digest(config)
    records = runs(tasks, policy)
    budget = BatchBudget(tmp_path / "ledger.db", max_calls=882, max_usd=2.6, mandatory=protected)
    db = BlindCheckpoints(tmp_path / "checkpoints.db")
    await db.init()
    try:
        await register(db, records, budget)
        dump(tmp_path / "started.json", dict(policy=policy, protected=digest(protected)))
        picks, stats = await selections(tmp_path, tasks, bank, banks, mock, mock, budget, policy)
        assert len(picks) == 98 and all(len(p) == 3 for p in picks.values())
        assert mock.queries == mock.reranks == 49
        harness = HarnessEngine(
            settings=cli.settings(),
            store=db,
            sandbox=fake,
            llm=mock,
            batch_budget=budget,
            catalog=catalog,
        )
        with pytest.raises(RuntimeError, match="CHAOS"):
            await harness.execute_task(
                run_id=records[0].run_id, task=tasks[0], mode=records[0].mode, crash_after_step=0
            )
        assert mock.generations == 1
        with pytest.raises(ValueError, match="drift"):
            await register(db, runs(tasks, "wrong"), budget)
        with pytest.raises(RuntimeError, match="Incomplete"):
            await release(db, tasks, budget, stats, policy)
        assert await db.released() is None and not (tmp_path / "summary.json").exists()
    finally:
        await db.close()

    def runtime(cfg, *, store_override, sandbox_override, batch_budget, catalog):
        engine = HarnessEngine(
            settings=cfg,
            store=store_override,
            sandbox=sandbox_override,
            llm=mock,
            batch_budget=batch_budget,
            catalog=catalog,
        )
        return SimpleNamespace(
            harness=engine, embedding=mock, reranker=mock, shutdown=store_override.close
        )

    monkeypatch.setattr(cli, "build_runtime", runtime)
    await cli.run(catalog, tasks, policy, protected, bank, banks)
    assert mock.queries == mock.reranks == 49
    assert mock.generations == 343 and not mock.judgments
    assert catalog.verified_suites == 196
    assert bank.hybrid_recall.await_count == 49
    bank.update_experience_utility.assert_not_awaited()
    bank.save_experience.assert_not_awaited()
    visible = capsys.readouterr().out
    assert visible.count("PROGRESS") == 196 and visible.count("CLOSED") == 1
    assert not any(
        s in visible for s in (PRIVATE, "passed", "failed", "BigCodeBench", "task_func", PROMPT)
    )
    report = (tmp_path / "summary.json").read_text()
    assert not any(
        s in report for s in (PRIVATE, "BigCodeBench", "task_func", PROMPT, "exp_id", "task_id")
    )
    data = json.loads(report)
    assert len(data["pairs"]) == 6 and all(row["both_fail"] == 49 for row in data["pairs"])
    assert (
        data["ledger"]["calls"] == 397 and data["production"] == "v0" and data["shadow"] == SHADOW
    )
    assert data["retrieval"]["shadow"]["injected"] == 147
    assert all(v["completed"] == 49 for v in data["arms"].values())
    with sqlite3.connect(tmp_path / "checkpoints.db") as conn:
        assert conn.execute("SELECT count(*) FROM tasks WHERE final_code<>''").fetchone() == (0,)
        assert (
            conn.execute("""SELECT count(*) FROM step_traces WHERE
            length(code_snapshot||code_diff||stderr_raw||stderr_compact||error_signature)>0""").fetchone()
            == (0,)
        )
        assert conn.execute("SELECT count(*) FROM experience_injections").fetchone() == (0,)
        assert not any(PRIVATE in line or "task_func" in line for line in conn.iterdump())
    with pytest.raises(RuntimeError, match="already closed"):
        await cli.execute("run")


def test_pair_direction_missing_and_unequal_populations():
    metrics = dict(completed=3, estimated_usd=0.0, total_tokens=0)
    ids = ["a", "b", "c"]
    arms = [
        dict(
            run_id="m5b-" + slug,
            status="completed",
            metrics=metrics,
            tasks=[dict(task_id=tid, passed=i < n) for i, tid in enumerate(ids)],
        )
        for n, (slug, *_) in enumerate(blind_plan.ARMS)
    ]
    rows = [dict(total_ms=1, pg_ms=1, rerank_ms=1, ids=[]) for _ in ids]
    params = dict(
        arms=arms,
        ids=ids,
        ledger=dict(by_model={}, estimated_usd=0.0),
        retrieval=dict(batches_ms=[1], naive=rows, shadow=rows),
        policy="test",
    )
    result = summarize(**params)
    assert [row["net"] for row in result["pairs"]] == [1, 2, 3, 1, 2, 1]
    assert result["shadow_exposure"][1]["gains"] == 2
    arms[1]["tasks"].reverse()
    with pytest.raises(RuntimeError, match="misaligned"):
        summarize(**params)


async def test_rejected_pg_bank_only_accessible_as_read_only_shadow(infra, tmp_path, monkeypatch):
    env = Middleware(infra.cfg, "vf_test_" + uuid.uuid4().hex)
    name = sql.Identifier(env.schema)
    url = env.cfg.veriflow_database_url
    with psycopg.connect(url) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        conn.execute(sql.SQL("SET LOCAL search_path TO {}, public").format(name))
        conn.execute(SCHEMA.read_text())
    monkeypatch.setattr(blind_bank, "SCHEMA", env.schema)
    monkeypatch.setattr(blind_bank, "ROOT", tmp_path)
    bank = ShadowBank(url)
    db = PostgresStateStore(env.dsn)
    try:
        await db.init()
        for rule in bank_rows("naive-v1", 33) + bank_rows("candidate", 22):
            await db.save_experience(rule)
        hashes = {
            SHADOW: await db.freeze_bank("candidate"),
            "naive-v1": await db.freeze_bank("naive-v1"),
        }
        monkeypatch.setattr(blind_bank, "BANKS", hashes)
        verdict = GateVerdict(
            audit_id="fake",
            candidate_version="candidate",
            baseline_version="v0",
            anchor_total=16,
            newly_passed=0,
            regressed=0,
            net_gain=0,
            approved=False,
            reason="nonpositive_gain,no_repeated_gain",
        )
        receipt = tmp_path / "gate.json"
        dump(receipt, dict(verdict=verdict.model_dump(mode="json"), digest=hashes[SHADOW]))
        monkeypatch.setattr(blind_bank, "GATE_ID", verdict.audit_id)
        monkeypatch.setattr(blind_bank, "AUDIT_SHA", sha(receipt.read_bytes()))
        await bank.init()
        with pytest.raises(RuntimeError, match="Unexpected version"):
            await bank.verify_readonly()
        async with db._transaction() as tx:
            await tx.execute(
                "UPDATE experience_versions SET state='rejected' WHERE version_tag='candidate'"
            )
            await _audit(tx, verdict, dict(digest=hashes[SHADOW], approved=False))
        checked = await bank.verify_readonly()
        assert len(checked[SHADOW]) == 22 and len(checked["naive-v1"]) == 33
        args = dict(
            query="array",
            lib_tags=["numpy"],
            vector=[1.0] + [0.0] * 1023,
            exclude_source="synthetic",
        )
        with pytest.raises(ValueError, match="unavailable"):
            await db.hybrid_recall(**args, version_tag="candidate")
        with pytest.raises(RuntimeError, match="Shadow-only"):
            await bank.hybrid_recall(**args, version_tag="candidate")
        hits = await bank.hybrid_recall(**args, version_tag=SHADOW)
        assert len(hits) == 12 and all(
            rule.version_tag == SHADOW and score > 0 for rule, score in hits
        )
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            async with bank._transaction() as tx:
                await tx.execute("UPDATE experiences SET active=FALSE")
        assert await bank.verify_readonly() == checked
        dump(receipt, {"tampered": True})
        with pytest.raises(ValueError, match="digest"):
            await bank.verify_readonly()
    finally:
        await db.close()
        await bank.close()
        with psycopg.connect(url) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))


async def test_all_stages_before_run_are_unbilled_and_one_way(tmp_path, monkeypatch):
    (tmp_path / "stage.lock").touch()
    monkeypatch.setattr(cli, "ROOT", tmp_path)
    monkeypatch.setattr(cli, "registration", lambda: {"fixture": True})
    bank = fake_bank()
    bank.init = AsyncMock()
    bank.close = AsyncMock()
    monkeypatch.setattr(cli, "ShadowBank", lambda url: bank)
    monkeypatch.setattr(
        cli, "verify_compose", lambda: SimpleNamespace(veriflow_database_url="fixture")
    )
    monkeypatch.setattr(cli, "run_cli", AsyncMock(return_value=(0, cli.IMAGE, "", False)))
    monkeypatch.setattr(cli, "membership", lambda: pytest.fail("unsealed before registration"))
    monkeypatch.setattr(
        cli, "build_runtime", lambda *a, **k: pytest.fail("requested client before run")
    )
    await cli.execute("freeze")
    with pytest.raises(RuntimeError, match="already started"):
        await cli.execute("freeze")
    monkeypatch.setattr(cli, "membership", lambda: IDS)
    monkeypatch.setattr(cli, "_download_parquet", lambda: b"fixture")
    monkeypatch.setattr(cli, "project", lambda *a: fake_catalog(tmp_path))
    await cli.execute("prepare")
    with pytest.raises(RuntimeError, match="Existing shard"):
        await cli.execute("prepare")
    await cli.execute("plan")
    plan = json.loads((tmp_path / "preflight.json").read_bytes())
    assert plan["mandatory_calls"] == 397 and plan["maximum_calls"] == 838
    assert plan["limit_calls"] == 882 and plan["protected_usd"] < plan["limit_usd"] == 2.6
    assert not list(tmp_path.glob("*.db"))
    dump(tmp_path / "preflight.json", dict(plan, limit_calls=883))
    with pytest.raises(RuntimeError, match="mismatch"):
        await cli.execute("run")
    assert not list(tmp_path.glob("*.db"))
