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


_FAILURE_HEADER = re.compile(r"^(?:FAIL|ERROR):\s+.+$", re.MULTILINE)
_TEMP_PATH = re.compile(r"(/(?:private/)?(?:var/)?tmp/)(?:job[_-]|tmp|veriflow_local_)[^/\s\"']+")
_ADDRESS = re.compile(r"\b0x[0-9a-f]{4,}\b", re.I)
_DETAILS = re.compile(
    r"\b(?:shapes?|dtypes?|dimensions?|mismatched elements|indices|index|columns|"
    r"length mismatch|actual|desired|left|right|values are different)\b|^[-+?] ",
    re.I,
)


def _stable(text: str) -> str:
    return _ADDRESS.sub("<addr>", _TEMP_PATH.sub("/tmp/<job>", text))


def _clip(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    head = (limit - 1) * 2 // 3
    return text[:head] + "…" + (text[-(limit - head - 1) :] if limit > 1 else "")


def _failure_block(block: str, limit: int) -> tuple[str, str, str]:
    """Summarize one failure. Keep identity independent of the display budget."""
    raw = block.splitlines()
    lines = [line.strip() for line in raw]
    header = lines[0] if lines and _FAILURE_HEADER.match(lines[0]) else ""
    frames, details = [], []
    root, kind = "", "Diagnostic"
    source_idx = -1
    for idx, line in enumerate(lines):
        if not line or idx == source_idx:
            continue
        if match := _EXC_LINE_RE.match(line):
            root, kind = line, match[1]
        elif _FRAME_RE.match(line):
            source = ""
            if idx + 1 < len(raw) and raw[idx + 1].startswith(("    ", "\t")):
                source_idx = idx + 1
                source = lines[source_idx]
            frames.append((line, source))
        elif line != header and _DETAILS.search(line):
            details.append(line)
    if not root:
        root = next(
            (
                line
                for line in reversed(lines)
                if line and not line.startswith(("Ran ", "FAILED (", "------", "======"))
            ),
            "",
        )

    # Prefer the failing candidate expression, then the public assertion that called it.
    def priority(pair: tuple[str, str]) -> int:
        frame, _ = pair
        if '"candidate.py"' in frame:
            return 3
        if '"tests.py"' in frame:
            return 2
        return int("site-packages" not in frame and "/usr/lib/" not in frame)

    frame, source = max(reversed(frames), key=priority, default=("", ""))
    # Keep the actual error, structural array/table differences and a representative frame.
    unique = list(dict.fromkeys(line for line in details if line != root))
    identity = _stable("\n".join([header, root, frame, *unique]))
    body = [_clip(root, max(1, limit // 3))]
    if header:
        body.insert(0, _clip(header, min(120, limit // 6)))
    if frame:
        body.append(_clip(frame, min(180, limit // 5)))
        if source:
            body.append(_clip("    " + source, min(240, limit // 4)))
    if unique:
        space = limit - sum(len(s) + 1 for s in body)
        body.append(_clip("\n".join(unique), space))
    return "\n".join(s for s in body if s)[:limit], kind, identity


def compress_traceback(stderr: str, max_chars: int = 1200) -> tuple[str, str]:
    """Preserve short diagnostics and give separate unittest failures a fair share."""
    if max_chars < 1:
        raise ValueError("max_chars must be positive")
    if not stderr.strip():
        return "", ""
    starts = [m.start() for m in _FAILURE_HEADER.finditer(stderr)] or [0]
    blocks = [
        stderr[start:end] for start, end in zip(starts, starts[1:] + [len(stderr)], strict=True)
    ]
    count = min(len(blocks), 5)
    tail = f"\n… {len(blocks) - count} more failures" if count < len(blocks) else ""
    limit = max(1, (max_chars - len(tail) - 2 * (count - 1)) // count)
    parsed = [_failure_block(block, limit) for block in blocks]
    identities = sorted(identity for _, _, identity in parsed)
    digest = hashlib.sha256("\n\0".join(identities).encode()).hexdigest()[:12]
    kind = parsed[0][1] if len(parsed) == 1 else "MultipleFailures"
    if len(stderr) <= min(200, max_chars) and len(stderr.splitlines()) <= 4:
        compact = stderr
    else:
        compact = _clip("\n\n".join(part for part, _, _ in parsed[:count]) + tail, max_chars)
        if len(compact) >= len(stderr) and len(stderr) <= max_chars:
            compact = stderr
    CONTEXT_COMPRESSION_RATIO.observe(len(compact) / len(stderr))
    return compact, f"{kind}:{digest}"


def diagnostic_stats(raw: str, compact: str, wrapped: str) -> dict[str, int | float | None]:
    """Character counts measure the captured text. Wrapping can increase its size."""
    counts = {"raw": len(raw), "compact": len(compact), "wrapped": len(wrapped)}
    stats: dict[str, int | float | None] = {f"{k}_chars": n for k, n in counts.items()}
    for name in ("compact", "wrapped"):
        saved = len(raw) - counts[name]
        stats[f"{name}_saved_chars"] = saved
        stats[f"{name}_saved_ratio"] = saved / len(raw) if raw else None
    return stats
