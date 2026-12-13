"""Lightweight zero-build read-only HTML Trace Viewer for runs and step traces."""

from __future__ import annotations

import html
from difflib import SequenceMatcher
from itertools import zip_longest
from typing import Any

from veriflow.context.sanitizer import wrap_untrusted_output
from veriflow.eval.blind_verify import public_reason, public_trace
from veriflow.eval.summary import run_metrics
from veriflow.schemas import RunRecord, StepPhase, StepTrace, TaskRecord

_BASE_CSS = """
body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
       background: #0f172a; color: #e2e8f0; margin: 0; padding: 24px; line-height: 1.5; }
.wrap { max-width: 1120px; margin: 0 auto; }
h1, h2, h3 { color: #f8fafc; margin-top: 0; }
a { color: #38bdf8; text-decoration: none; }
a:hover { text-decoration: underline; }
.card { background: #1e293b; border: 1px solid #334155; border-radius: 10px;
        padding: 16px 20px; margin-bottom: 16px; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid #334155; }
th { color: #94a3b8; font-weight: 600; }
.badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }
.ok { background: #064e3b; color: #6ee7b7; }
.fail { background: #7f1d1d; color: #fca5a5; }
.warn { background: #78350f; color: #fcd34d; }
.info { background: #1e3a8a; color: #93c5fd; }
pre { background: #020617; border: 1px solid #1e293b; border-radius: 8px;
      padding: 12px; overflow-x: auto; font-size: 12px; color: #cbd5e1; }
.meta { color: #94a3b8; font-size: 13px; }
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { background:#0c1424; }
h1 { font-size: clamp(1.25rem, 3vw, 1.9rem); margin-bottom:.4rem; overflow-wrap:anywhere; }
h2 { font-size:1.02rem; margin-bottom:12px; }
h3 { margin-bottom:6px; font-size:1rem; }
.kpis,.split { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin:18px 0; }
.kpis div { background:#142337; border:1px solid #304158; padding:12px; border-radius:8px; }
.kpis b { display:block; font-size:1.25rem; font-weight:600; font-variant-numeric:tabular-nums; }
.split { grid-template-columns:repeat(auto-fit,minmax(min(100%,295px),1fr)); }
.split .card { margin:0; }
.card,.scroll { overflow:auto; }
.card { background:#152235; }
td,th { font-variant-numeric:tabular-nums; }
.num { text-align:right; }
small { color:#a2b5cb; }
.step { border-top:1px solid #304158; margin-top:11px; padding-top:11px; }
summary { cursor:pointer; color:#9fd5ff; font-weight:500; }
details { margin-top:8px; }
.diff { font:12px/1.6 ui-monospace,monospace; table-layout:fixed; min-width:620px; }
.diff td { white-space:pre-wrap; vertical-align:top; overflow-wrap:anywhere; padding:1px 8px; border:0; }
.diff td:nth-child(2) { border-right:1px solid #45566e; }
.diff .ln { text-align:right; width:52px; color:#a2b5cb; user-select:none; }
.del { background:#502338; color:#ffd3d9; }
.ins { background:#0c3e39; color:#b9ffe2; }
meter { width:100%; min-width:4rem; }
nav { margin-bottom:20px; }
.jump { display:flex; flex-wrap:wrap; gap:6px; margin:0 0 20px; }
.jump a { font-size:12px; border:1px solid #42526a; border-radius:5px; padding:3px 7px; }
@media(max-width:600px) { body { padding:12px; } .card { padding:12px; } th,td { padding:6px; } }
"""


def _status_badge(status: str) -> str:
    s = status.upper()
    cls = "info"
    if s in ("SUCCEEDED", "COMPLETED", "PASS"):
        cls = "ok"
    elif s in ("FAILED", "FAIL"):
        cls = "fail"
    elif s in ("CIRCUIT_OPEN", "RUNNING", "VERIFYING"):
        cls = "warn"
    return f'<span class="badge {cls}">{html.escape(status)}</span>'


def render_runs_index_html(runs: list[RunRecord], health: dict[str, object]) -> str:
    rows = []
    for r in runs:
        pr = r.metrics_json.get("pass_rate", "-")
        toks = r.metrics_json.get("total_tokens", "-")
        cost = r.metrics_json.get("total_cost_usd", "-")
        rows.append(
            f"<tr>"
            f'<td><a href="/ui/runs/{html.escape(r.run_id)}">{html.escape(r.run_id)}</a></td>'
            f"<td>{html.escape(r.mode.value)}</td>"
            f"<td>{html.escape(r.dataset_split.value)}</td>"
            f"<td>{html.escape(r.model_name)}</td>"
            f"<td>{html.escape(r.rsi_version)}</td>"
            f"<td>{_status_badge(r.status)}</td>"
            f"<td>{html.escape(str(pr))}</td>"
            f"<td>{html.escape(str(toks))}</td>"
            f"<td>${html.escape(str(cost))}</td>"
            f"</tr>"
        )
    table_body = (
        "\n".join(rows) or '<tr><td colspan="9" class="meta">No runs recorded yet.</td></tr>'
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>VeriFlow Trace Viewer</title>
<style>{_BASE_CSS}</style></head>
<body><div class="wrap">
  <h1>VeriFlow Agent — Read-Only Trace Viewer</h1>
  <div class="card meta">
    Mode: <strong>{html.escape(str(health.get("mode")))}</strong> |
    Store: <strong>{html.escape(str(health.get("store_backend")))}</strong> |
    Sandbox: <strong>{html.escape(str(health.get("sandbox_backend")))}</strong> |
    <a href="/metrics">Prometheus /metrics</a> |
    <a href="/health">/health</a> |
    <a href="/docs">OpenAPI /docs</a>
  </div>
  <div class="card">
    <h2>Recent Runs</h2>
    <table>
      <thead><tr><th>Run ID</th><th>Mode</th><th>Split</th><th>Model</th><th>RSI</th><th>Status</th><th>Pass@1</th><th>Tokens</th><th>Estimated cost</th></tr></thead>
      <tbody>{table_body}</tbody>
    </table>
  </div>
</div></body></html>"""


def _fmt(value: float | None, spec: str = ".2f") -> str:
    return "N/A" if value is None else format(value, spec)


def _distribution(title: str, counts: dict[str, int]) -> str:
    total = sum(counts.values())
    rows = "".join(
        f'<tr><td>{html.escape(label)}</td><td><meter max="{total}" value="{n}"></meter></td><td class="num">{n}</td></tr>'
        for label, n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))
    )
    return (
        f'<section class="card"><h2>{title} · {total}</h2>'
        + (f"<table><tbody>{rows}</tbody></table>" if rows else "<small>No events</small>")
        + "</section>"
    )


def _overview(m: dict[str, Any]) -> str:
    stats = [
        ("Pass@1", f"{_fmt(m['pass_rate'], '.2%')} <small>{m['passed']}/{m['completed']}</small>"),
        ("Avg self-tests", _fmt(m["avg_self_tests"])),
        ("Avg repairs", _fmt(m["avg_repairs"])),
        ("Tokens", f"{m['total_tokens']:,}"),
        ("Est. USD", f"${m['estimated_usd']:.6f}"),
        ("P95 latency (ms)", _fmt(m["p95_latency_ms"], ",.0f")),
    ]
    cards = "".join(f"<div><small>{label}</small><b>{value}</b></div>" for label, value in stats)
    rows = []
    for key, label in (
        ("all_failed", "All failed self-tests"),
        ("sent_to_repair", "Sent to repair"),
    ):
        c = m["compression"][key]
        rows.append(
            f"<tr><th>{label}</th><td>{c['count']}</td><td>{c['raw_chars']:,}</td>"
            f"<td>{c['compact_chars']:,}</td><td>{_fmt(c['compact_saved_ratio'], '.2%')}</td>"
            f"<td>{c['wrapped_chars']:,}</td><td>{_fmt(c['wrapped_saved_ratio'], '.2%')}</td></tr>"
        )
    return f"""<div class="kpis">{cards}</div>
    <small>Completed tasks determine rates and latency. Usage includes work in progress.
    Input {m["prompt_tokens"]:,} · Output {m["completion_tokens"]:,} · {m["calls"]} calls</small>
    <div class="split">{_distribution("Failure categories", m["failures"])}
    {_distribution("Circuit stops", m["circuits"])}</div>
    <section class="card"><h2>Diagnostic compression</h2>
    <table><thead><tr><th>Self-test subset</th><th>Steps</th><th>Raw</th>
    <th>Compact</th><th>Saved</th><th>Wrapped</th><th>Saved</th></tr></thead>
    <tbody>{"".join(rows)}</tbody></table>
    <small>Weighted by raw character count. Negative savings indicate expansion.</small></section>"""


def _diff(before: str, after: str) -> str:
    """Align whole public snapshots, including changes beyond the prompt diff limit."""
    a, b = before.splitlines(), after.splitlines()
    rows = []
    for tag, i, j, k, end in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        for old, new in zip_longest(range(i, j), range(k, end)):
            cells = []
            for lines, idx, cls in ((a, old, "del"), (b, new, "ins")):
                number = str(idx + 1) if idx is not None else ""
                code = html.escape(lines[idx]) if idx is not None else ""
                color = cls if tag != "equal" and idx is not None else ""
                cells.append(f'<td class="ln">{number}</td><td class="{color}">{code}</td>')
            rows.append("<tr>" + "".join(cells) + "</tr>")
    return (
        '<details open><summary>Candidate diff</summary><div class="scroll">'
        '<table class="diff"><colgroup><col class="ln"><col><col class="ln"><col></colgroup>'
        '<thead><tr><th colspan="2">− Before</th><th colspan="2">+ After</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table></div></details>"
    )


def _steps(traces: list[StepTrace]) -> str:
    previous = ""
    parts = []
    for s in traces:
        title = f"<strong>Step {s.step_idx} — {html.escape(s.phase.value)}</strong>"
        score = _status_badge("PASS" if s.passed else s.error_category.value)
        if s.phase == StepPhase.BLIND_VERIFY:
            parts.append(
                f'<div class="step">{title} {score} <small>exit {s.exit_code} · {s.sandbox_ms} ms</small></div>'
            )
            continue
        detail = ""
        if s.phase == StepPhase.SELF_TEST and s.step_idx:
            meta = f"Sandbox {s.sandbox_ms} ms"
            if not s.passed:
                wrapped, flagged = wrap_untrusted_output(s.stderr_compact, raw_text=s.stderr_raw)
                raw = len(s.stderr_raw)
                compact = len(s.stderr_compact)
                saved = _fmt((raw - compact) / raw if raw else None, ".1%")
                detail = (
                    f'<div class="meta">Raw {raw} · Compact {compact} ({saved} saved) · '
                    f"Wrapped {len(wrapped)} · Injection flag {flagged}</div>"
                    f"<pre>{html.escape(s.stderr_compact or s.stderr_raw)}</pre>"
                )
        else:
            score = _status_badge("Generated" if s.code_snapshot else "Empty")
            meta = (
                f"{html.escape(s.model_used)} · LLM {s.llm_ms} ms · TTFT {s.ttft_ms} ms · "
                f"{s.prompt_tokens} + {s.completion_tokens} tokens"
            )
            if s.phase == StepPhase.REPAIR:
                detail = _diff(previous, s.code_snapshot)
            else:
                label = "Public self-tests" if s.phase == StepPhase.SELF_TEST else "Candidate"
                detail = f"<details><summary>{label}</summary><pre>{html.escape(s.code_snapshot)}</pre></details>"
            if s.phase in (StepPhase.GENERATE, StepPhase.REPAIR):
                previous = s.code_snapshot
        parts.append(f'<div class="step">{title} {score} <small>{meta}</small>{detail}</div>')
    return "".join(parts)


def render_run_detail_html(run: RunRecord, tasks: list[TaskRecord], traces: list[StepTrace]) -> str:
    by_task: dict[str, list[StepTrace]] = {}
    for trace in traces:
        by_task.setdefault(trace.task_id, []).append(public_trace(trace))
    cards = []
    jumps = []
    for i, t in enumerate(tasks):
        label = html.escape(t.task_id)
        jumps.append(f'<a href="#t{i}">{html.escape(t.task_id.split("/")[-1])}</a>')
        reason = public_reason(t)
        cards.append(f"""<article id="t{i}" class="card">
        <h3>{label} {_status_badge(t.status.value)} <small>{html.escape(t.failure_category.value) if t.final_passed is False else ""}</small></h3>
        <div class="meta">{t.total_prompt_tokens + t.total_completion_tokens:,} tokens ·
        ${t.total_cost_usd:.6f} est. · {t.total_latency_ms} ms
        {(" · Stop " + html.escape(reason)) if reason else ""}</div>
        {_steps(by_task.get(t.task_id, []))}</article>""")
    rid = html.escape(run.run_id)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Run {rid}</title><style>{_BASE_CSS}</style></head>
    <body><main class="wrap">
    <nav><a href="/ui">&larr; All runs</a></nav>
    <h1>{rid} {_status_badge(run.status)}</h1>
    <div class="meta">{html.escape(run.mode.value)} · {html.escape(run.dataset_split.value)} · {html.escape(run.model_name)}</div>
    {_overview(run_metrics(tasks, traces))}
    <h2>Task traces</h2><div class="jump">{"".join(jumps)}</div>
    {"".join(cards) or '<div class="card meta">No task traces yet.</div>'}
    </main></body></html>"""
