"""Shared models, schema, and module-path helpers for Katana file consolidation."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .imports import _format_from_import
from .source_io import read_source_text

MERGE_PLAN_VERSION = 1
KATANA_MERGE_PLAN_SUFFIX = ".katana-merge.json"
DEFAULT_EXCLUDE_DIRS: tuple[str, ...] = (
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    "reference",
)


@dataclass(frozen=True)
class ConsolidateGroup:
    target: Path
    sources: tuple[Path, ...]
    reason: str
    estimated_lines: int
    symbols: tuple[str, ...]
    external_importers: tuple[str, ...] = ()
    delete_sources: bool = True

    def to_payload(self, *, base: Path | None = None) -> dict[str, Any]:
        def _fmt(path: Path) -> str:
            if base is not None:
                try:
                    return path.relative_to(base).as_posix()
                except ValueError:
                    pass
            return str(path)

        return {
            "target": _fmt(self.target),
            "sources": [_fmt(src) for src in self.sources],
            "reason": self.reason,
            "estimated_lines": self.estimated_lines,
            "symbol_count": len(self.symbols),
            "symbols": list(self.symbols),
            "external_importers": list(self.external_importers),
            "delete_sources": self.delete_sources,
        }


@dataclass(frozen=True)
class ConsolidatePlan:
    root: Path
    max_lines: int
    small_lines: int
    groups: tuple[ConsolidateGroup, ...]
    files_before: int
    files_after: int
    skipped: tuple[dict[str, Any], ...] = ()

    def to_payload(self, *, command_prefix: str = "katana") -> dict[str, Any]:
        return {
            "version": MERGE_PLAN_VERSION,
            "root": str(self.root),
            "max_lines": self.max_lines,
            "small_lines": self.small_lines,
            "savings": {
                "files_before": self.files_before,
                "files_after": self.files_after,
                "files_removed": self.files_before - self.files_after,
                "group_count": len(self.groups),
            },
            "groups": [group.to_payload(base=self.root) for group in self.groups],
            "skipped": list(self.skipped),
            "next_command": (
                f"{command_prefix} merge --plan-file <plan.json> --root {self.root} --check"
                if self.groups
                else None
            ),
        }


@dataclass(frozen=True)
class MergeSpec:
    target: Path
    sources: tuple[Path, ...]
    delete_sources: bool = True


def merge_plan_json_schema() -> dict[str, Any]:
    """Return the JSON Schema for Katana consolidation (merge) plans."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Katana Merge Plan",
        "type": "object",
        "required": ["version", "groups"],
        "properties": {
            "version": {"type": "integer", "const": MERGE_PLAN_VERSION},
            "root": {"type": "string"},
            "max_lines": {"type": "integer", "minimum": 1},
            "groups": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["target", "sources"],
                    "properties": {
                        "target": {"type": "string", "minLength": 1},
                        "sources": {
                            "type": "array",
                            "minItems": 1,
                            "items": {"type": "string", "minLength": 1},
                        },
                        "delete_sources": {"type": "boolean", "default": True},
                        "reason": {"type": "string"},
                    },
                },
            },
        },
    }


def module_name_for_path(path: Path, root: Path) -> str:
    """Compute dotted module name relative to the outermost package root."""
    rel = path.resolve().relative_to(root.resolve())
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def resolve_import_module(node: ast.ImportFrom, path: Path, module_name: str) -> str:
    """Resolve a relative or absolute `ast.ImportFrom` target to a dotted module name."""
    base = node.module or ""
    if not node.level:
        return base
    pkg = module_name.split(".")
    if path.name != "__init__.py" and pkg:
        pkg = pkg[:-1]
    up = node.level - 1
    prefix = pkg[: len(pkg) - up] if up < len(pkg) else []
    return ".".join([*prefix, *([base] if base else [])])


def rewrite_external_importers(
    *,
    root: Path,
    old_to_new: dict[str, str],
    skip_paths: set[Path],
    exclude_dirs: tuple[str, ...] = DEFAULT_EXCLUDE_DIRS,
) -> tuple[list[Path], list[str]]:
    """Rewrite `from old_mod import ...` statements across the project root."""
    rewritten: list[Path] = []
    warnings: list[str] = []
    excluded = set(exclude_dirs)

    for path in sorted(root.rglob("*.py")):
        resolved = path.resolve()
        if resolved in skip_paths or any(part in excluded for part in path.parts):
            continue
        try:
            text = read_source_text(resolved)
            tree = ast.parse(text, filename=str(resolved))
        except UnicodeDecodeError, SyntaxError:
            continue
        file_mod = module_name_for_path(resolved, root)
        lines = text.splitlines(keepends=True)
        replacements: dict[int, tuple[int, list[str]]] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.end_lineno is not None:
                resolved_mod = resolve_import_module(node, resolved, file_mod)
                if resolved_mod in old_to_new:
                    new_mod = old_to_new[resolved_mod]
                    indent = lines[node.lineno - 1][
                        : len(lines[node.lineno - 1]) - len(lines[node.lineno - 1].lstrip())
                    ]
                    names = [
                        a.name if a.asname is None else f"{a.name} as {a.asname}"
                        for a in node.names
                    ]
                    rendered = _format_from_import(new_mod, names)
                    indented = [f"{indent}{ln}" for ln in rendered.splitlines(keepends=True)]
                    replacements[node.lineno - 1] = (node.end_lineno, indented)
                else:
                    for alias in node.names:
                        cand = f"{resolved_mod}.{alias.name}" if resolved_mod else alias.name
                        if cand in old_to_new:
                            warnings.append(
                                f"{resolved}:{node.lineno}: module import '{cand}' -> '{old_to_new[cand]}' requires manual review"
                            )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in old_to_new:
                        warnings.append(
                            f"{resolved}:{node.lineno}: bare 'import {alias.name}' -> '{old_to_new[alias.name]}' requires manual review"
                        )

        if not replacements:
            continue
        out_lines: list[str] = []
        idx = 0
        while idx < len(lines):
            if idx in replacements:
                end, new_lines = replacements[idx]
                out_lines.extend(new_lines)
                idx = end
                continue
            out_lines.append(lines[idx])
            idx += 1
        resolved.write_text("".join(out_lines), encoding="utf-8")
        rewritten.append(resolved)
    return rewritten, warnings
