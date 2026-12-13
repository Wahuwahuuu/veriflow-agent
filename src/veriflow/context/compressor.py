"""Semantic traceback compression, failure classification, and unified diff compaction."""

from __future__ import annotations

import difflib
import hashlib
import re

from veriflow.observability.metrics import CONTEXT_COMPRESSION_RATIO
from veriflow.schemas import FailureCategory

_CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_EXC_LINE_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit))(?::\s*(.*))?$"
)
_FRAME_RE = re.compile(r'^\s*File "([^"]+)", line (\d+), in (.+)$')


def extract_python_code(text: str) -> str:
    """Extract the first fenced Python code block, or return stripped raw text."""
    matches = _CODE_BLOCK_RE.findall(text)
    if matches:
        # Prefer the longest code block if multiple exist
        best = max(matches, key=len)
        return best.strip() + "\n"
    return text.strip() + "\n"


def compute_unified_diff(prev_code: str, new_code: str, max_lines: int = 40) -> str:
    if not prev_code:
        return ""
    diff_lines = list(
        difflib.unified_diff(
            prev_code.splitlines(),
            new_code.splitlines(),
            fromfile="prev.py",
            tofile="curr.py",
            lineterm="",
            n=2,
        )
    )
    if len(diff_lines) > max_lines:
        diff_lines = diff_lines[:max_lines] + [
            f"... ({len(diff_lines) - max_lines} diff lines omitted)"
        ]
    return "\n".join(diff_lines)


def classify_failure(
    stderr: str,
    exit_code: int,
    timed_out: bool,
    *,
    oom_killed: bool = False,
    docker_error: bool = False,
) -> FailureCategory:
    if timed_out:
        return FailureCategory.TIMEOUT
    if oom_killed:
        return FailureCategory.MEMORY_LIMIT
    if docker_error:
        return FailureCategory.SANDBOX_ERROR
    if exit_code == 0:
        return FailureCategory.NONE
    lower = stderr.lower()
    if "memoryerror" in lower:
        return FailureCategory.MEMORY_LIMIT
    if "syntaxerror" in lower or "indentationerror" in lower or "taberror" in lower:
        return FailureCategory.SYNTAX
    if "modulenotfounderror" in lower or "importerror" in lower:
        return FailureCategory.IMPORT
    if any(
        tok in lower
        for tok in ("typeerror", "valueerror", "keyerror", "indexerror", "attributeerror")
    ):
        return FailureCategory.TYPE_OR_VALUE
    if "assertionerror" in lower or "\nfail:" in lower:
        return FailureCategory.ASSERTION
    return FailureCategory.RUNTIME


def compress_traceback(stderr: str, max_chars: int = 1200) -> tuple[str, str]:
    """Compress raw sandbox stderr while preserving exception type, key frames, and assertion msg.

    Returns:
        (compact_stderr, error_signature)
    """
    raw = stderr.strip()
    if not raw:
        return "", ""

    lines = raw.splitlines()
    exception_line = ""
    frames: list[tuple[str, str]] = []
    fail_headers: list[str] = []

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("FAIL:", "ERROR:")):
            fail_headers.append(stripped)
        if _FRAME_RE.match(line):
            code_line = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
            frames.append((line.strip(), code_line))
        if _EXC_LINE_RE.match(stripped):
            exception_line = stripped

    if not exception_line:
        # Fallback to last non-empty diagnostic line (skip generic unittest RAN summary)
        for line in reversed(lines):
            s = line.strip()
            if s and not s.startswith(("Ran ", "FAILED (", "------", "======")):
                exception_line = s
                break

    # Prioritize user workspace frames over site-packages noise
    user_frames = [f for f in frames if "site-packages" not in f[0] and "/usr/lib" not in f[0]]
    selected_frames = user_frames[-3:] if user_frames else frames[-2:]

    compact_parts: list[str] = []
    if fail_headers:
        compact_parts.append("Failed Tests: " + "; ".join(fail_headers[:3]))
    if selected_frames:
        compact_parts.append("Key Frames:")
        for header, code_line in selected_frames:
            compact_parts.append(f"  {header}")
            if code_line:
                compact_parts.append(f"    {code_line}")
    if exception_line:
        compact_parts.append(f"Root Error: {exception_line}")

    compact = "\n".join(compact_parts).strip() or raw[-max_chars:]
    if len(compact) > max_chars:
        compact = compact[: max_chars - 24] + "\n...[truncated]"

    ratio = min(1.0, len(compact) / max(1, len(raw)))
    CONTEXT_COMPRESSION_RATIO.observe(ratio)

    sig_basis = f"{exception_line}|{selected_frames[-1][0] if selected_frames else ''}"
    sig_hash = hashlib.sha256(sig_basis.encode("utf-8")).hexdigest()[:12]
    exc_name = exception_line.split(":", 1)[0] if exception_line else "UnknownError"
    error_signature = f"{exc_name}:{sig_hash}"
    return compact, error_signature
