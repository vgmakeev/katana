"""Deterministic Python file consolidation (merge) executor with project-wide import rewriting.

Preserves source bytes of top-level definitions, resolves intra-merge import ordering
topologically, deduplicates `__future__` and external imports, merges `__all__`, rewrites
external importers across `--root`, removes merged sources and empty subpackages, and supports
sandboxed `--check` dry-runs without modifying disk state.
"""

from __future__ import annotations

import ast
import json
import shutil
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .consolidate_models import (
    DEFAULT_EXCLUDE_DIRS,
    MERGE_PLAN_VERSION,
    MergeSpec,
    module_name_for_path,
    resolve_import_module,
    rewrite_external_importers,
)
from .discovery import source_code_line_count
from .imports import _format_from_import, _prune_unused_imports
from .models import SourceSplitMove
from .outline import _symbol_name
from .source_io import read_source_text
from .toolchain import run_toolchain_after_split, skipped_toolchain_payload


@dataclass(frozen=True)
class _ParsedModule:
    path: Path
    module: str
    tree: ast.Module
    lines: list[str]
    docstring: str | None
    future_imports: tuple[str, ...]
    imports: tuple[ast.Import | ast.ImportFrom, ...]
    body_blocks: tuple[list[str], ...]
    all_names: tuple[str, ...]
    symbols: frozenset[str]


def _ensure_within_root(path: Path, root: Path) -> Path:
    resolved_root = root.resolve()
    resolved = path.resolve()
    try:
        resolved.relative_to(resolved_root)
    except ValueError as error:
        raise ValueError(f"Merge path {path} escapes project root {root}") from error
    return resolved


def parse_merge_plan(
    *,
    sources: list[str],
    into: str | None,
    plan_file: Path | None,
    root: Path,
    keep_sources: bool = False,
) -> tuple[MergeSpec, ...]:
    """Parse either CLI (`sources... --into target`) or JSON `--plan-file` merge specs."""
    resolved_root = root.resolve()
    if plan_file is not None:
        if sources or into is not None:
            raise ValueError("Pass either --plan-file or explicit sources with --into, not both")
        raw = json.loads(read_source_text(plan_file))
        if raw.get("version") != MERGE_PLAN_VERSION:
            raise ValueError(f"Unsupported merge plan version: {raw.get('version')!r}")
        groups = raw.get("groups")
        if not isinstance(groups, list) or not groups:
            raise ValueError("Merge plan must contain a non-empty 'groups' list")
        base = Path(raw["root"]).resolve() if raw.get("root") else resolved_root
        specs: list[MergeSpec] = []
        for entry in groups:
            target = _ensure_within_root(base / str(entry["target"]), resolved_root)
            src_paths = tuple(
                _ensure_within_root(base / str(item), resolved_root) for item in entry["sources"]
            )
            delete_src = False if keep_sources else bool(entry.get("delete_sources", True))
            specs.append(MergeSpec(target=target, sources=src_paths, delete_sources=delete_src))
        return tuple(specs)

    if not sources or not into:
        raise ValueError("Provide either --plan-file or <sources...> --into <target>")
    target_path = _ensure_within_root(Path(into), resolved_root)
    source_paths = tuple(_ensure_within_root(Path(item), resolved_root) for item in sources)
    return (MergeSpec(target=target_path, sources=source_paths, delete_sources=not keep_sources),)


def _extract_all_names(node: ast.Assign) -> tuple[str, ...]:
    if not isinstance(node.value, (ast.Tuple, ast.List)):
        return ()
    names: list[str] = []
    for elt in node.value.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            names.append(elt.value)
    return tuple(names)


def _is_all_assign(node: ast.stmt) -> bool:
    if not isinstance(node, ast.Assign) or len(node.targets) != 1:
        return False
    target = node.targets[0]
    return isinstance(target, ast.Name) and target.id == "__all__"


def _parse_module(path: Path, root: Path) -> _ParsedModule:
    text = read_source_text(path)
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as error:
        raise ValueError(f"{path} is not parseable ({error.msg} at line {error.lineno})") from error
    lines = text.splitlines(keepends=True)
    mod_name = module_name_for_path(path, root)

    docstring: str | None = None
    futures: list[str] = []
    imports: list[ast.Import | ast.ImportFrom] = []
    body_nodes: list[ast.stmt] = []
    all_names: list[str] = []

    for index, node in enumerate(tree.body):
        if (
            index == 0
            and isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
            and node.end_lineno is not None
        ):
            docstring = "".join(lines[node.lineno - 1 : node.end_lineno])
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            for alias in node.names:
                futures.append(alias.name)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
            continue
        if _is_all_assign(node):
            assert isinstance(node, ast.Assign)
            all_names.extend(_extract_all_names(node))
            continue
        body_nodes.append(node)

    blocks: list[list[str]] = []
    for node in body_nodes:
        start = node.lineno
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.decorator_list
        ):
            start = min(d.lineno for d in node.decorator_list)
        end = node.end_lineno or node.lineno
        blocks.append(lines[start - 1 : end])

    symbols = frozenset(
        name
        for node in body_nodes
        if (name := _symbol_name(node)) is not None and name != "__all__"
    )
    return _ParsedModule(
        path=path,
        module=mod_name,
        tree=tree,
        lines=lines,
        docstring=docstring,
        future_imports=tuple(dict.fromkeys(futures)),
        imports=tuple(imports),
        body_blocks=tuple(blocks),
        all_names=tuple(dict.fromkeys(all_names)),
        symbols=symbols,
    )


def _toposort_modules(parsed: list[_ParsedModule]) -> list[_ParsedModule]:
    by_mod = {m.module: m for m in parsed}
    deps: dict[str, set[str]] = {m.module: set() for m in parsed}
    for m in parsed:
        for node in m.imports:
            if isinstance(node, ast.ImportFrom):
                resolved = resolve_import_module(node, m.path, m.module)
                if resolved in by_mod and resolved != m.module:
                    deps[m.module].add(resolved)
                for alias in node.names:
                    cand = f"{resolved}.{alias.name}" if resolved else alias.name
                    if cand in by_mod and cand != m.module:
                        deps[m.module].add(cand)
            elif isinstance(node, ast.Import):
                deps[m.module].update(
                    a.name for a in node.names if a.name in by_mod and a.name != m.module
                )

    ordered: list[_ParsedModule] = []
    visited: set[str] = set()

    def visit(mod: str, stack: set[str]) -> None:
        if mod in visited:
            return
        if mod in stack:
            return
        stack.add(mod)
        for dep in sorted(deps[mod]):
            visit(dep, stack)
        stack.remove(mod)
        visited.add(mod)
        ordered.append(by_mod[mod])

    for m in parsed:
        visit(m.module, set())
    return ordered


def _render_merged_module(
    spec: MergeSpec,
    parsed: list[_ParsedModule],
    root: Path,
) -> str:
    merged_modules = {m.module for m in parsed}
    # Check top-level symbol collisions across merged files.
    seen_symbols: dict[str, Path] = {}
    for m in parsed:
        for sym in sorted(m.symbols):
            if sym in seen_symbols:
                raise ValueError(
                    f"Symbol collision for {sym!r} between {seen_symbols[sym]} and {m.path}"
                )
            seen_symbols[sym] = m.path

    ordered = _toposort_modules(parsed)
    target_mod = module_name_for_path(spec.target, root)
    merged_modules.add(target_mod)

    futures = tuple(dict.fromkeys(name for m in ordered for name in m.future_imports))
    docstring = next((m.docstring for m in ordered if m.path == spec.target and m.docstring), None)
    if docstring is None:
        docstring = next((m.docstring for m in ordered if m.docstring), None)

    import_bindings: dict[str, tuple[str, str]] = {}
    plain_imports: list[str] = []
    from_imports: dict[str, list[str]] = defaultdict(list)

    for m in ordered:
        for node in m.imports:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in merged_modules:
                        continue
                    bound = alias.asname or alias.name.split(".")[0]
                    origin = (alias.name, "")
                    if bound in import_bindings and import_bindings[bound] != origin:
                        raise ValueError(
                            f"Conflicting import binding {bound!r} while merging into {spec.target}"
                        )
                    if bound not in import_bindings:
                        import_bindings[bound] = origin
                        rendered = (
                            f"import {alias.name}\n"
                            if alias.asname is None
                            else f"import {alias.name} as {alias.asname}\n"
                        )
                        plain_imports.append(rendered)
            else:
                resolved = resolve_import_module(node, m.path, m.module)
                if resolved in merged_modules:
                    continue
                for alias in node.names:
                    cand = f"{resolved}.{alias.name}" if resolved else alias.name
                    if cand in merged_modules:
                        continue
                    bound = alias.asname or alias.name
                    origin = (resolved, alias.name)
                    if bound in import_bindings and import_bindings[bound] != origin:
                        raise ValueError(
                            f"Conflicting import binding {bound!r} while merging into {spec.target}"
                        )
                    if bound not in import_bindings:
                        import_bindings[bound] = origin
                        entry = (
                            alias.name
                            if alias.asname is None
                            else f"{alias.name} as {alias.asname}"
                        )
                        from_imports[resolved].append(entry)

    out: list[str] = []
    if docstring:
        out.append(docstring if docstring.endswith("\n") else docstring + "\n")
        out.append("\n")
    if futures:
        out.append(f"from __future__ import {', '.join(futures)}\n\n")
    out.extend(plain_imports)
    for mod in sorted(from_imports):
        out.append(_format_from_import(mod, from_imports[mod]))
    if plain_imports or from_imports:
        out.append("\n")

    for m in ordered:
        for block in m.body_blocks:
            out.append("\n")
            out.extend(block)
            if out and not out[-1].endswith("\n"):
                out[-1] = out[-1] + "\n"

    merged_all = tuple(dict.fromkeys(name for m in ordered for name in m.all_names))
    if merged_all:
        rendered_all = ",\n".join(f'    "{name}"' for name in merged_all)
        out.append(f"\n\n__all__ = (\n{rendered_all},\n)\n")

    raw_text = "".join(out)
    return _prune_unused_imports(raw_text, spec.target, keep_reexports=bool(merged_all))


def _cleanup_empty_subpackages(deleted: list[Path], root: Path) -> list[Path]:
    removed_dirs: list[Path] = []
    candidate_dirs = sorted({p.parent for p in deleted}, key=lambda d: len(d.parts), reverse=True)
    for directory in candidate_dirs:
        if directory == root.resolve() or not directory.exists():
            continue
        remaining = [p for p in directory.iterdir() if p.name != "__pycache__"]
        if not remaining or (len(remaining) == 1 and remaining[0].name == "__init__.py"):
            init_file = directory / "__init__.py"
            if init_file.exists():
                init_file.unlink()
            pycache = directory / "__pycache__"
            if pycache.exists():
                shutil.rmtree(pycache)
            directory.rmdir()
            removed_dirs.append(directory)
    return removed_dirs


def apply_file_merge(
    specs: tuple[MergeSpec, ...],
    *,
    root: Path,
    max_lines: int | None = None,
    lint_fix: bool = True,
) -> dict[str, Any]:
    """Deterministically merge Python files and rewrite project-wide imports."""
    resolved_root = root.resolve()
    old_to_new: dict[str, str] = {}
    targets_written: list[Path] = []
    deleted_sources: list[Path] = []
    results: list[dict[str, Any]] = []

    for spec in specs:
        source_list = list(spec.sources)
        if spec.target.exists() and spec.target not in source_list:
            source_list.insert(0, spec.target)
        parsed = [_parse_module(src, resolved_root) for src in source_list]
        merged_text = _render_merged_module(spec, parsed, resolved_root)
        spec.target.parent.mkdir(parents=True, exist_ok=True)
        spec.target.write_text(merged_text, encoding="utf-8")
        targets_written.append(spec.target)

        target_mod = module_name_for_path(spec.target, resolved_root)
        for m in parsed:
            if m.path != spec.target and m.module != target_mod:
                old_to_new[m.module] = target_mod
                if spec.delete_sources and m.path.exists():
                    m.path.unlink()
                    deleted_sources.append(m.path)
        code_lines = source_code_line_count(spec.target)
        if max_lines is not None and code_lines > max_lines:
            raise ValueError(
                f"Merged target {spec.target} has {code_lines} code lines (limit {max_lines})"
            )
        results.append(
            {
                "target": str(spec.target),
                "sources": [str(s) for s in spec.sources],
                "code_lines": code_lines,
                "deleted_sources": [str(s) for s in deleted_sources if s in spec.sources],
            }
        )

    removed_dirs = _cleanup_empty_subpackages(deleted_sources, resolved_root)
    for d in removed_dirs:
        old_pkg = module_name_for_path(d / "__init__.py", resolved_root)
        # Re-export subpackage alias points to the flattened module of the same name if present.
        if (d.parent / f"{d.name}.py").exists():
            old_to_new.setdefault(old_pkg, old_pkg)

    rewritten, warnings = rewrite_external_importers(
        root=resolved_root,
        old_to_new=old_to_new,
        skip_paths=set(targets_written),
    )
    touched = [*targets_written, *rewritten]
    if lint_fix and touched:
        lint_payload = run_toolchain_after_split(
            touched[0], tuple(SourceSplitMove(path, ()) for path in touched[1:])
        )
    else:
        lint_payload = skipped_toolchain_payload("skipped by --no-lint-fix")
    return {
        "version": MERGE_PLAN_VERSION,
        "root": str(resolved_root),
        "merged": results,
        "rewritten_importers": [str(p) for p in rewritten],
        "removed_subpackages": [str(d) for d in removed_dirs],
        "warnings": warnings,
        "lint": lint_payload,
        "check": {"ok": True, "errors": []},
    }


def check_file_merge(
    specs: tuple[MergeSpec, ...],
    *,
    root: Path,
    max_lines: int | None = None,
) -> dict[str, Any]:
    """Dry-run a merge plan inside an isolated temporary copy of `root`."""
    resolved_root = root.resolve()
    with tempfile.TemporaryDirectory(prefix="katana-merge-check-") as tmp:
        sandbox = Path(tmp) / resolved_root.name
        shutil.copytree(
            resolved_root,
            sandbox,
            ignore=shutil.ignore_patterns(*DEFAULT_EXCLUDE_DIRS),
        )
        sandbox_specs = tuple(
            MergeSpec(
                target=sandbox / spec.target.resolve().relative_to(resolved_root),
                sources=tuple(
                    sandbox / src.resolve().relative_to(resolved_root) for src in spec.sources
                ),
                delete_sources=spec.delete_sources,
            )
            for spec in specs
        )
        try:
            payload = apply_file_merge(
                sandbox_specs, root=sandbox, max_lines=max_lines, lint_fix=False
            )
        except ValueError as error:
            return {
                "version": MERGE_PLAN_VERSION,
                "dry_run": True,
                "root": str(resolved_root),
                "check": {"ok": False, "errors": [str(error)]},
            }
        # Remap sandbox paths back to real paths for clean machine-readable output.
        encoded = json.dumps(payload).replace(str(sandbox.resolve()), str(resolved_root))
        remapped: dict[str, Any] = json.loads(encoded)
        remapped["dry_run"] = True
        remapped["lint"] = skipped_toolchain_payload("skipped during --check dry-run")
        return remapped
