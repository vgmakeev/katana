"""Deterministic Python file consolidation (merge) executor with project-wide import rewriting.

Preserves source bytes of top-level definitions, resolves intra-merge import ordering
topologically, deduplicates `__future__`, `if TYPE_CHECKING:` and external imports, merges
`__all__`, rewrites external importers across `--root` (and optional `--rewrite-root`),
removes merged sources and empty subpackages, detects runtime import cycles, and supports
fast Python-only sandboxed `--check` dry-runs without modifying disk state.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .consolidate_models import (
    DEFAULT_EXCLUDE_DIRS,
    MERGE_PLAN_VERSION,
    MergeSpec,
    module_name_for_path,
    rewrite_external_importers,
)
from .consolidate_render import _parse_module, _render_merged_module
from .discovery import source_code_line_count
from .models import SourceSplitMove
from .python_graph import detect_runtime_import_cycles
from .source_io import read_source_text
from .toolchain import run_toolchain_after_split, skipped_toolchain_payload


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


def _python_sandbox_ignore(excluded: frozenset[str]) -> Callable[[str, list[str]], list[str]]:
    def _ignore(directory: str, names: list[str]) -> list[str]:
        ignored: list[str] = []
        for name in names:
            if name in excluded or name.endswith(".egg-info"):
                ignored.append(name)
                continue
            full = os.path.join(directory, name)
            if os.path.islink(full):
                ignored.append(name)
                continue
            if not os.path.isdir(full) and not name.endswith(".py"):
                ignored.append(name)
        return ignored

    return _ignore


def apply_file_merge(
    specs: tuple[MergeSpec, ...],
    *,
    root: Path,
    max_lines: int | None = None,
    lint_fix: bool = True,
    extra_roots: tuple[Path, ...] = (),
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
        if (d.parent / f"{d.name}.py").exists():
            old_to_new.setdefault(old_pkg, old_pkg)

    rewritten, warnings = rewrite_external_importers(
        root=resolved_root,
        old_to_new=old_to_new,
        skip_paths=set(targets_written),
        extra_roots=extra_roots,
    )
    target_modules = {module_name_for_path(t, resolved_root) for t in targets_written}
    cycles = detect_runtime_import_cycles(resolved_root, focus_modules=target_modules)
    for cycle in cycles:
        warnings.append("runtime import cycle involving merged target: " + " <-> ".join(cycle))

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
        "import_cycles": [list(c) for c in cycles],
        "warnings": warnings,
        "lint": lint_payload,
        "check": {"ok": True, "errors": []},
    }


def check_file_merge(
    specs: tuple[MergeSpec, ...],
    *,
    root: Path,
    max_lines: int | None = None,
    extra_roots: tuple[Path, ...] = (),
) -> dict[str, Any]:
    """Dry-run a merge plan inside an isolated Python-only temporary copy of `root`."""
    resolved_root = root.resolve()
    ignore_fn = _python_sandbox_ignore(frozenset(DEFAULT_EXCLUDE_DIRS))
    with tempfile.TemporaryDirectory(prefix="katana-merge-check-") as tmp:
        sandbox = Path(tmp) / resolved_root.name
        shutil.copytree(resolved_root, sandbox, ignore=ignore_fn)
        sandbox_extras: list[tuple[Path, Path]] = []
        for idx, extra in enumerate(extra_roots):
            resolved_extra = extra.resolve()
            if not resolved_extra.exists() or resolved_extra.is_relative_to(resolved_root):
                continue
            extra_dst = Path(tmp) / f"_extra_{idx}_{resolved_extra.name}"
            shutil.copytree(resolved_extra, extra_dst, ignore=ignore_fn)
            sandbox_extras.append((extra_dst, resolved_extra))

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
                sandbox_specs,
                root=sandbox,
                max_lines=max_lines,
                lint_fix=False,
                extra_roots=tuple(dst for dst, _src in sandbox_extras),
            )
        except ValueError as error:
            return {
                "version": MERGE_PLAN_VERSION,
                "dry_run": True,
                "root": str(resolved_root),
                "check": {"ok": False, "errors": [str(error)]},
            }
        encoded = json.dumps(payload)
        for prefix in (str(sandbox.resolve()), str(sandbox)):
            encoded = encoded.replace(prefix, str(resolved_root))
        for dst, src in sandbox_extras:
            for prefix in (str(dst.resolve()), str(dst)):
                encoded = encoded.replace(prefix, str(src))
        remapped: dict[str, Any] = json.loads(encoded)
        remapped["dry_run"] = True
        remapped["lint"] = skipped_toolchain_payload("skipped during --check dry-run")
        return remapped
