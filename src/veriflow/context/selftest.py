"""Check generated public tests without importing or executing them on the host."""

from __future__ import annotations

import ast
from dataclasses import dataclass


@dataclass(frozen=True)
class CheckedSuite:
    code: str = ""
    removed_defs: int = 0
    removed_imports: int = 0


class _StripCandidateImports(ast.NodeTransformer):
    removed = 0

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.stmt:
        if node.module != "candidate":
            return node
        self.removed += 1
        # A nested import can be the only statement in a block.
        return ast.copy_location(ast.Pass(), node)


def _has_tests(tree: ast.Module) -> bool:
    modules = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "unittest"
    }
    bases = {
        alias.asname or alias.name
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module == "unittest"
        for alias in node.names
        if alias.name == "TestCase"
    }
    bases.update(f"{name}.TestCase" for name in modules)
    return any(
        isinstance(node, ast.ClassDef)
        and any(ast.unparse(base) in bases for base in node.bases)
        and any(
            isinstance(method, ast.FunctionDef) and method.name.startswith("test")
            for method in node.body
        )
        for node in tree.body
    )


def check_self_test(source: str, entry_point: str) -> CheckedSuite:
    """Keep clean source intact. An empty result stops repair before any test run."""
    removed_defs = 0
    imports = _StripCandidateImports()
    try:
        tree = ast.parse(source, filename="tests.py")
        kept = [
            node
            for node in tree.body
            if not (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and node.name == entry_point
            )
        ]
        removed_defs = len(tree.body) - len(kept)
        tree.body = kept
        imports.visit(tree)
        if removed_defs or imports.removed:
            source = ast.unparse(tree) + "\n"
        # Parsing alone admits statements such as a module-level return.
        compile(source, "tests.py", "exec", dont_inherit=True)
        if not _has_tests(tree):
            source = ""
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        source = ""
    return CheckedSuite(source, removed_defs, imports.removed)
