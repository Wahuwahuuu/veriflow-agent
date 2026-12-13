"""Lightweight zero-build read-only HTML Trace Viewer for runs and step traces."""

from __future__ import annotations

import html

from veriflow.context.sanitizer import wrap_untrusted_output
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
<html lang="en"><head><meta charset="utf-8"><title>VeriFlow Trace Viewer</title>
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


def render_run_detail_html(run: RunRecord, tasks: list[TaskRecord], traces: list[StepTrace]) -> str:
    traces_by_task: dict[str, list[StepTrace]] = {}
    for tr in traces:
        traces_by_task.setdefault(tr.task_id, []).append(tr)

    task_cards = []
    for t in tasks:
        t_traces = traces_by_task.get(t.task_id, [])
        step_blocks = []
        for s in t_traces:
            saved_pct = (
                round((1.0 - s.compact_stderr_chars / s.raw_stderr_chars) * 100.0, 1)
                if s.raw_stderr_chars > 0
                else 0.0
            )
            wrapped_meta = ""
            if s.phase == StepPhase.SELF_TEST and s.step_idx > 0 and not s.passed:
                wrapped, flagged = wrap_untrusted_output(s.stderr_compact, raw_text=s.stderr_raw)
                savings = (
                    f"{1 - len(wrapped) / s.raw_stderr_chars:.1%}" if s.raw_stderr_chars else "n/a"
                )
                wrapped_meta = (
                    f"wrapped={len(wrapped)} chars ({savings} saved) | "
                    f"suspected injection={flagged} | "
                )
            badge = "PASS" if s.passed else s.error_category.value
            if s.phase in (StepPhase.REPAIR, StepPhase.GENERATE) or (
                s.phase == StepPhase.SELF_TEST and s.step_idx == 0
            ):
                badge = "Generated"
            diff_html = f"<pre>{html.escape(s.code_diff)}</pre>" if s.code_diff else ""
            err_html = (
                f'<div class="meta">Traceback compressed: {s.raw_stderr_chars} -> '
                f"{s.compact_stderr_chars} chars ({saved_pct}% saved) | "
                f"{wrapped_meta}sig={html.escape(s.error_signature)}</div>"
                f"<pre>{html.escape(s.stderr_compact or s.stderr_raw)}</pre>"
                if (s.stderr_compact or s.stderr_raw)
                else ""
            )
            step_blocks.append(
                f'<div style="border-top:1px solid #334155; padding-top:10px; margin-top:10px;">'
                f"<strong>Step {s.step_idx} — {html.escape(s.phase.value)}</strong> "
                f"{_status_badge(badge)} {html.escape(s.model_used)} "
                f'<span class="meta">llm={s.llm_ms}ms ttft={s.ttft_ms}ms '
                f"sandbox={s.sandbox_ms}ms tokens={s.prompt_tokens}+{s.completion_tokens} "
                f"idem={html.escape(s.idempotency_key[:12])}</span>"
                f"{diff_html}{err_html}</div>"
            )
        task_cards.append(
            f'<div class="card">'
            f"<h3>{html.escape(t.task_id)} {_status_badge(t.status.value)}</h3>"
            f'<div class="meta">Passed: {t.final_passed} | Failure: {html.escape(t.failure_category.value)} | '
            f"Tokens: {t.total_prompt_tokens + t.total_completion_tokens} | "
            f"Estimated cost ${t.total_cost_usd:.6f} | Latency: {t.total_latency_ms}ms"
            f"{(' | Breaker: ' + html.escape(t.circuit_reason)) if t.circuit_reason else ''}</div>"
            f"{''.join(step_blocks)}"
            f"</div>"
        )

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Run {html.escape(run.run_id)}</title>
<style>{_BASE_CSS}</style></head>
<body><div class="wrap">
  <p><a href="/ui">&larr; Back to Runs</a></p>
  <h1>Run {html.escape(run.run_id)} {_status_badge(run.status)}</h1>
  <div class="card meta">
    Mode: <strong>{html.escape(run.mode.value)}</strong> |
    Split: <strong>{html.escape(run.dataset_split.value)}</strong> |
    Model: <strong>{html.escape(run.model_name)}</strong> |
    Metrics: <code>{html.escape(str(run.metrics_json))}</code>
  </div>
  {"".join(task_cards) or '<div class="card meta">No task traces yet.</div>'}
</div></body></html>"""
