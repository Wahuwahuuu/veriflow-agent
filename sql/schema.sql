-- VeriFlow Agent — Production PostgreSQL Schema
-- Covers: batch runs, task state machine, step-level checkpoint & idempotency,
-- ReasoningBank experiences (FTS + pgvector-ready), and regression gate versions.

CREATE EXTENSION IF NOT EXISTS vector;

-- 1. Evaluation / Batch Runs
CREATE TABLE IF NOT EXISTS runs (
    run_id          TEXT PRIMARY KEY,
    mode            TEXT NOT NULL,            -- zero_shot | harness | naive_memory | gated_rsi
    dataset_split   TEXT NOT NULL DEFAULT 'smoke', -- smoke | evolution | held_out
    model_name      TEXT NOT NULL,
    rsi_version     TEXT NOT NULL DEFAULT 'v0',
    status          TEXT NOT NULL DEFAULT 'running',
    config_json     JSONB NOT NULL DEFAULT '{}'::jsonb,
    metrics_json    JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. Task Execution State Machine
CREATE TABLE IF NOT EXISTS tasks (
    task_exec_id    TEXT PRIMARY KEY,         -- f"{run_id}:{task_id}"
    run_id          TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    task_id         TEXT NOT NULL,
    status          TEXT NOT NULL,            -- PENDING | RUNNING | VERIFYING | SUCCEEDED | FAILED | CIRCUIT_OPEN
    current_step    INT NOT NULL DEFAULT 0,
    max_steps       INT NOT NULL DEFAULT 4,
    final_passed    BOOLEAN,
    failure_category TEXT NOT NULL DEFAULT 'NONE',
    final_code      TEXT NOT NULL DEFAULT '',
    total_prompt_tokens     INT NOT NULL DEFAULT 0,
    total_completion_tokens INT NOT NULL DEFAULT 0,
    total_cost_usd  DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    total_latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    circuit_reason  TEXT,
    worker_id       TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, task_id)
);

-- Keep fencing internal to storage. Existing volumes also run this migration on startup.
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS lease_epoch BIGINT NOT NULL DEFAULT 0;

-- 3. Step-Level Checkpoints & Idempotent Execution Traces
CREATE TABLE IF NOT EXISTS step_traces (
    id                  BIGSERIAL PRIMARY KEY,
    run_id              TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    task_id             TEXT NOT NULL,
    step_idx            INT NOT NULL,
    phase               TEXT NOT NULL,        -- generate | self_test | repair | blind_verify
    idempotency_key     TEXT NOT NULL UNIQUE, -- sha256(run_id|task_id|step_idx|phase|code_hash)
    code_snapshot       TEXT NOT NULL,
    code_diff           TEXT NOT NULL DEFAULT '',
    exit_code           INT NOT NULL DEFAULT 0,
    passed              BOOLEAN NOT NULL DEFAULT FALSE,
    error_category      TEXT NOT NULL DEFAULT 'NONE',
    error_signature     TEXT NOT NULL DEFAULT '',
    stderr_raw          TEXT NOT NULL DEFAULT '',
    stderr_compact      TEXT NOT NULL DEFAULT '',
    raw_stderr_chars    INT NOT NULL DEFAULT 0,
    compact_stderr_chars INT NOT NULL DEFAULT 0,
    prompt_tokens       INT NOT NULL DEFAULT 0,
    completion_tokens   INT NOT NULL DEFAULT 0,
    llm_ms              DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    sandbox_ms          DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    ttft_ms             DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    model_used          TEXT NOT NULL DEFAULT '',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, task_id, step_idx, phase)
);

-- 4. ReasoningBank Experiences (Positive Strategies & Anti-Patterns)
CREATE TABLE IF NOT EXISTS experiences (
    exp_id              TEXT PRIMARY KEY,
    version_tag         TEXT NOT NULL DEFAULT 'candidate', -- candidate | v1 | v2 | retired
    pattern_type        TEXT NOT NULL,                     -- positive | anti_pattern
    lib_tags            TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
    error_category      TEXT NOT NULL DEFAULT 'NONE',
    rule_text           TEXT NOT NULL,
    source_task_id      TEXT NOT NULL DEFAULT '',
    embedding           vector(1024),                      -- text-embedding-v4 (1024-d default)
    fts_doc             tsvector GENERATED ALWAYS AS (to_tsvector('english', rule_text)) STORED,
    inject_count        INT NOT NULL DEFAULT 0,
    pass_after_inject   INT NOT NULL DEFAULT 0,
    active              BOOLEAN NOT NULL DEFAULT TRUE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. Regression Gate Audit Log
CREATE TABLE IF NOT EXISTS gate_audits (
    audit_id            TEXT PRIMARY KEY,
    candidate_version   TEXT NOT NULL,
    baseline_version    TEXT NOT NULL,
    anchor_total        INT NOT NULL,
    newly_passed        INT NOT NULL,
    regressed           INT NOT NULL,
    net_gain            INT NOT NULL,
    approved            BOOLEAN NOT NULL,
    reason              TEXT NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Composite indexes for slow-SQL EXPLAIN ANALYZE benchmarks & Trace Viewer queries
CREATE INDEX IF NOT EXISTS idx_tasks_run_status_fail
    ON tasks (run_id, status, failure_category);

CREATE INDEX IF NOT EXISTS idx_traces_run_err_created
    ON step_traces (run_id, error_category, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_traces_task_step
    ON step_traces (run_id, task_id, step_idx);

CREATE INDEX IF NOT EXISTS idx_experiences_active_ver
    ON experiences (active, version_tag);

CREATE INDEX IF NOT EXISTS idx_experiences_fts
    ON experiences USING GIN (fts_doc);

CREATE INDEX IF NOT EXISTS idx_experiences_libs
    ON experiences USING GIN (lib_tags);

-- Immutable RSI decisions. Also upgrade an existing M3/M4 schema.
ALTER TABLE gate_audits ADD COLUMN IF NOT EXISTS details_json TEXT NOT NULL DEFAULT '{}';
CREATE TABLE IF NOT EXISTS experience_versions (
    version_tag TEXT PRIMARY KEY,
    digest TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('frozen','rejected','promoted','published'))
);

CREATE TABLE IF NOT EXISTS retrieval_snapshots (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    task_id TEXT NOT NULL,
    version_tag TEXT NOT NULL,
    rules_json TEXT NOT NULL,
    PRIMARY KEY (run_id, task_id)
);

CREATE TABLE IF NOT EXISTS experience_injections (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    exp_id TEXT NOT NULL REFERENCES experiences(exp_id),
    settled INTEGER NOT NULL DEFAULT 0 CHECK(settled IN (0,1)),
    PRIMARY KEY (run_id,task_id,exp_id),
    FOREIGN KEY (run_id,task_id) REFERENCES retrieval_snapshots(run_id,task_id) ON DELETE CASCADE
);
