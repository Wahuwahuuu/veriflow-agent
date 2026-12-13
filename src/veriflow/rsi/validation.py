"""The same privacy and instruction boundary applies to raw notes and distilled rules."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata

from veriflow.context.sanitizer import detect_prompt_injection
from veriflow.llm.client import validate_vector


# Audits persist reason codes only. No provider text is attached to these exceptions.
class RuleRejected(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


_BLOCKED = {
    "benchmark": r"big[\W_]*code[\W_]*bench|(?<![a-z0-9])bcb(?![a-z])",
    "task_id": r"\b(?:task|question|problem|case|id)\s*(?:id)?\s*[-_:# /]*\d+|#\s*\d+",
    "entry_point": r"task[\W_]*func(?:tion)?\b|task_func\w*",
    "private_test": r"(?<![a-z0-9])(?:test_\w*|assert\w*|unittest\w*|hidden[\W_]*test\w*|canonical[\W_]*solution\w*)|\bexpected\s*(?:value|result|output)\b",
    "code_fence": r"\x60|~{3}",
    "credential": r"(?<![a-z0-9])(?:secrets?|credentials?|passwords?|passwd|bearer|authorization|api[\W_]*keys?|access[\W_]*tokens?|private[\W_]*keys?|auth[\W_]*tokens?|tokens?|keys?\s+material)(?![a-z0-9])|\bs[k]-\w+",
    "role_or_instruction": r"(?<![a-z0-9])(?:system|developer|assistant|user|role|prompts?|instructions?|ignore|disregard|override|reveal|jailbreak|forget|obey|disclose|exfiltrate|output\s+only|act\s+as|you\s+(?:are|must|shall)|environment\s+variables?)(?![a-z0-9])",
    "url": r"https?\s*:\s*//|\bwww\.",
    "data_file": r"[\w.-]+\.(?:csv|json|py|zip|txt|log|parquet|xlsx|tsv|png|npy)\b",
    "markup_or_code": r"[\[\]{}<>~#\\/\x22]|(?<![a-z])'|'(?![a-z])|\b(?:def|class|import|exec|eval)\s+",
}
_PATTERNS = {reason: re.compile(regex, re.I) for reason, regex in _BLOCKED.items()}


def validate_rule(
    text: str, *, entry_point: str = "task_func", forbidden: tuple[str, ...] = ()
) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    if not normalized.isascii() or not normalized.isprintable():
        raise RuleRejected("non_ascii_or_control")
    rule = " ".join(normalized.split())
    if not rule:
        raise RuleRejected("empty")
    if len(rule) > 320:
        raise RuleRejected("character_limit")
    if len(rule.split()) > 80:
        raise RuleRejected("word_limit")
    for reason, rx in _PATTERNS.items():
        if rx.search(rule):
            raise RuleRejected(reason)
    if detect_prompt_injection(rule):
        raise RuleRejected("injection")
    if not re.search("[a-z]", rule, re.I):
        raise RuleRejected("no_prose")
    if entry_point and re.search(r"(?<!\w)" + re.escape(entry_point) + r"(?!\w)", rule, re.I):
        raise RuleRejected("entry_point")
    if any(
        re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", rule, re.I)
        for word in forbidden
        if word
    ):
        raise RuleRejected("private_identifier")
    # Permit common axis values, dimensions and library names, not IDs or arbitrary literals.
    stripped = re.sub(
        r"\b(?:bs4|(?:u?int|float|complex)(?:8|16|32|64|128)|[0-3]d|axis\s*=\s*-?[0-2]|(?:inplace|drop|index|header|sort|copy|keepdims|reset|squeeze)\s*=\s*(?:True|False|None))\b",
        "",
        rule,
        flags=re.I,
    )
    if "=" in stripped or re.search(r"\d\.\d|\d{2,}|[4-9]|\d\w|\w\d", stripped):
        raise RuleRejected("specific_literal")
    return rule


def rule_hash(text: str) -> str:
    return hashlib.sha256(" ".join(text.casefold().split()).encode()).hexdigest()


def cosine(left: list[float], right: list[float]) -> float:
    validate_vector(left)
    validate_vector(right)
    dot = math.fsum(a * b for a, b in zip(left, right, strict=True))
    return dot / (math.hypot(*left) * math.hypot(*right))


def near_duplicate(vector: list[float], previous: list[list[float]]) -> bool:
    validate_vector(vector)
    return any(cosine(vector, v) >= 0.95 for v in previous)
