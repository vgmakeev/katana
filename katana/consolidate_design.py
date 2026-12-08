"""Fragmentation analysis and deterministic file-consolidation design for Katana."""

from __future__ import annotations

import ast
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .consolidate_models import (
    DEFAULT_EXCLUDE_DIRS,
    KATANA_MERGE_PLAN_SUFFIX,
    MERGE_PLAN_VERSION,
    ConsolidateGroup,
    ConsolidatePlan,
    merge_plan_json_schema,
    module_name_for_path,
    resolve_import_module,
)
from .discovery import source_code_line_count
from .outline import _symbol_name
from .source_io import read_source_text

__all__ = (
    "DEFAULT_EXCLUDE_DIRS",
    "KATANA_MERGE_PLAN_SUFFIX",
    "MERGE_PLAN_VERSION",
    "ConsolidateGroup",
    "ConsolidatePlan",
    "assess_consolidation",
    "merge_plan_json_schema",
    "module_name_for_path",
)


@dataclass(frozen=True)
class _ModuleInfo:
    path: Path
    module: str
    code_lines: int
    symbols: frozenset[str]
    imports: frozenset[str]
    is_shim: bool


def _is_excluded(path: Path, exclude_dirs: tuple[str, ...]) -> bool:
    excluded = set(exclude_dirs)
    return any(part in excluded for part in path.parts)


def _imported_module_targets(tree: ast.Module, path: Path, module_name: str) -> frozenset[str]:
    targets: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            targets.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_import_module(node, path, module_name)
            if base:
                targets.add(base)
                targets.update(f"{base}.{a.name}" for a in node.names if a.name != "*")
    return frozenset(targets)


def _is_reexport_shim(tree: ast.Module) -> bool:
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            if names == ["__all__"]:
                continue
        return False
    return True


def _scan_python_modules(
    roots: list[Path],
    *,
    package_root: Path,
    exclude_dirs: tuple[str, ...],
) -> dict[Path, _ModuleInfo]:
    modules: dict[Path, _ModuleInfo] = {}
    for root in roots:
        candidates = [root] if root.is_file() else sorted(root.rglob("*.py"))
        for path in candidates:
            if not path.is_file() or path.suffix != ".py" or _is_excluded(path, exclude_dirs):
                continue
            resolved = path.resolve()
            try:
                text = read_source_text(resolved)
                tree = ast.parse(text, filename=str(resolved))
            except UnicodeDecodeError, SyntaxError:
                continue
            mod = module_name_for_path(resolved, package_root)
            symbols = frozenset(
                name
                for node in tree.body
                if (name := _symbol_name(node)) is not None and name != "__all__"
            )
            modules[resolved] = _ModuleInfo(
                path=resolved,
                module=mod,
                code_lines=source_code_line_count(resolved),
                symbols=symbols,
                imports=_imported_module_targets(tree, resolved, mod),
                is_shim=_is_reexport_shim(tree),
            )
    return modules


def _external_importers_for(
    sources: tuple[Path, ...],
    all_modules: dict[Path, _ModuleInfo],
    *,
    base: Path,
    ignore_paths: set[Path] | None = None,
) -> tuple[str, ...]:
    excluded = set(sources) | (ignore_paths or set())
    source_mods = {all_modules[src].module for src in sources if src in all_modules}
    importers: list[str] = []
    for path, info in sorted(all_modules.items()):
        if path in excluded:
            continue
        if info.imports & source_mods:
            try:
                importers.append(path.relative_to(base).as_posix())
            except ValueError:
                importers.append(str(path))
    return tuple(importers)


def _symbols_collide(infos: list[_ModuleInfo]) -> set[str]:
    seen: set[str] = set()
    collisions: set[str] = set()
    for info in infos:
        collisions.update(seen & info.symbols)
        seen.update(info.symbols)
    return collisions


def _find_subpackage_flatten_groups(
    modules: dict[Path, _ModuleInfo],
    *,
    budget: int,
    root: Path,
    claimed: set[Path],
    skipped: list[dict[str, Any]],
) -> list[ConsolidateGroup]:
    by_dir: dict[Path, list[_ModuleInfo]] = defaultdict(list)
    for info in modules.values():
        if info.path.parent != root:
            by_dir[info.path.parent].append(info)

    groups: list[ConsolidateGroup] = []
    for directory, dir_infos in sorted(by_dir.items()):
        non_init = [m for m in dir_infos if m.path.name != "__init__.py"]
        init_mod = next((m for m in dir_infos if m.path.name == "__init__.py"), None)
        if len(non_init) < 2 or any(m.path in claimed for m in dir_infos):
            continue
        if any(p.is_dir() and any(p.glob("*.py")) for p in directory.iterdir()):
            continue
        target = directory.parent / f"{directory.name}.py"
        if target.exists():
            continue
        members = list(non_init)
        if init_mod is not None and not init_mod.is_shim and init_mod.symbols:
            members.append(init_mod)
        total_lines = sum(m.code_lines for m in members)
        if total_lines > budget:
            continue
        collisions = _symbols_collide(members)
        if collisions:
            skipped.append(
                {
                    "directory": str(directory),
                    "reason": "symbol_collision",
                    "collisions": sorted(collisions),
                }
            )
            continue
        sources = tuple(sorted(m.path for m in members))
        all_symbols = tuple(sorted(set().union(*(m.symbols for m in members))))
        ignore = {init_mod.path} if init_mod is not None else set()
        importers = _external_importers_for(sources, modules, base=root, ignore_paths=ignore)
        groups.append(
            ConsolidateGroup(
                target=target,
                sources=sources,
                reason="subpackage_flatten",
                estimated_lines=total_lines,
                symbols=all_symbols,
                external_importers=importers,
            )
        )
        claimed.update(m.path for m in dir_infos)
    return groups


def _find_single_importer_groups(
    modules: dict[Path, _ModuleInfo],
    *,
    small_lines: int,
    budget: int,
    root: Path,
    claimed: set[Path],
    skipped: list[dict[str, Any]],
) -> list[ConsolidateGroup]:
    importers_by_mod: dict[str, list[_ModuleInfo]] = defaultdict(list)
    for info in modules.values():
        for imported in info.imports:
            importers_by_mod[imported].append(info)

    absorbed_into: dict[Path, list[_ModuleInfo]] = defaultdict(list)
    for info in sorted(modules.values(), key=lambda m: (m.code_lines, str(m.path))):
        if info.path in claimed or info.path.name == "__init__.py" or info.code_lines > small_lines:
            continue
        importers = [imp for imp in importers_by_mod.get(info.module, ()) if imp.path != info.path]
        if len(importers) != 1:
            continue
        owner = importers[0]
        if (
            owner.path in claimed
            or owner.path.parent != info.path.parent
            or owner.path.name == "__init__.py"
        ):
            continue
        absorbed_into[owner.path].append(info)

    groups: list[ConsolidateGroup] = []
    for owner_path, children in sorted(absorbed_into.items()):
        if owner_path in claimed:
            continue
        owner = modules[owner_path]
        accepted: list[_ModuleInfo] = [owner]
        running_lines = owner.code_lines
        for child in children:
            if child.path in claimed or child.path in absorbed_into:
                continue
            if running_lines + child.code_lines > budget:
                continue
            collisions = _symbols_collide([*accepted, child])
            if collisions:
                skipped.append(
                    {
                        "source": str(child.path),
                        "target": str(owner_path),
                        "reason": "symbol_collision",
                        "collisions": sorted(collisions),
                    }
                )
                continue
            accepted.append(child)
            running_lines += child.code_lines
        if len(accepted) < 2:
            continue
        sources = tuple(sorted(m.path for m in accepted))
        all_symbols = tuple(sorted(set().union(*(m.symbols for m in accepted))))
        external_importers = _external_importers_for(sources, modules, base=root)
        groups.append(
            ConsolidateGroup(
                target=owner_path,
                sources=sources,
                reason="single_importer",
                estimated_lines=running_lines,
                symbols=all_symbols,
                external_importers=external_importers,
            )
        )
        claimed.update(m.path for m in accepted)
    return groups


def _find_cohesive_sibling_groups(
    modules: dict[Path, _ModuleInfo],
    *,
    small_lines: int,
    budget: int,
    root: Path,
    claimed: set[Path],
) -> list[ConsolidateGroup]:
    by_dir: dict[Path, list[_ModuleInfo]] = defaultdict(list)
    for info in modules.values():
        if info.path in claimed or info.path.name == "__init__.py":
            continue
        if info.code_lines <= small_lines:
            by_dir[info.path.parent].append(info)

    groups: list[ConsolidateGroup] = []
    for _directory, smalls in sorted(by_dir.items()):
        if len(smalls) < 2:
            continue
        ordered = sorted(smalls, key=lambda m: (-m.code_lines, str(m.path)))
        used: set[Path] = set()
        for seed in ordered:
            if seed.path in used:
                continue
            cluster = [seed]
            used.add(seed.path)
            lines = seed.code_lines
            for candidate in ordered:
                if candidate.path in used or lines + candidate.code_lines > budget:
                    continue
                cluster_mods = {m.module for m in cluster}
                cluster_imports = set().union(*(m.imports for m in cluster))
                coupled = (
                    candidate.module in cluster_imports
                    or bool(candidate.imports & cluster_mods)
                    or len(candidate.imports & cluster_imports) >= 2
                )
                if not coupled or _symbols_collide([*cluster, candidate]):
                    continue
                cluster.append(candidate)
                used.add(candidate.path)
                lines += candidate.code_lines
            if len(cluster) < 2:
                continue
            sources = tuple(sorted(m.path for m in cluster))
            all_symbols = tuple(sorted(set().union(*(m.symbols for m in cluster))))
            importers = _external_importers_for(sources, modules, base=root)
            groups.append(
                ConsolidateGroup(
                    target=cluster[0].path,
                    sources=sources,
                    reason="cohesive_siblings",
                    estimated_lines=lines,
                    symbols=all_symbols,
                    external_importers=importers,
                )
            )
            claimed.update(m.path for m in cluster)
    return groups


def assess_consolidation(
    roots: list[Path],
    *,
    max_lines: int = 500,
    small_lines: int = 150,
    headroom_lines: int = 40,
    exclude_dirs: tuple[str, ...] = DEFAULT_EXCLUDE_DIRS,
    write_plan: bool = False,
    command_prefix: str = "katana",
) -> dict[str, Any]:
    """Scan Python packages for over-fragmentation and design a safe merge plan."""
    if max_lines < 1 or small_lines < 1:
        raise ValueError("max_lines and small_lines must be positive integers")
    budget = max(1, max_lines - max(0, headroom_lines))
    resolved_roots = [root.resolve() for root in roots]
    common_root = resolved_roots[0] if resolved_roots[0].is_dir() else resolved_roots[0].parent
    package_root = common_root
    while (package_root / "__init__.py").exists() and package_root.parent != package_root:
        package_root = package_root.parent
    modules = _scan_python_modules(
        resolved_roots, package_root=package_root, exclude_dirs=exclude_dirs
    )

    claimed: set[Path] = set()
    skipped: list[dict[str, Any]] = []
    groups: list[ConsolidateGroup] = []
    groups.extend(
        _find_subpackage_flatten_groups(
            modules, budget=budget, root=common_root, claimed=claimed, skipped=skipped
        )
    )
    groups.extend(
        _find_single_importer_groups(
            modules,
            small_lines=small_lines,
            budget=budget,
            root=common_root,
            claimed=claimed,
            skipped=skipped,
        )
    )
    groups.extend(
        _find_cohesive_sibling_groups(
            modules, small_lines=small_lines, budget=budget, root=common_root, claimed=claimed
        )
    )

    non_init_count = sum(1 for m in modules.values() if m.path.name != "__init__.py")
    removed = sum(len(g.sources) - 1 for g in groups)
    plan = ConsolidatePlan(
        root=common_root,
        max_lines=max_lines,
        small_lines=small_lines,
        groups=tuple(groups),
        files_before=non_init_count,
        files_after=max(0, non_init_count - removed),
        skipped=tuple(skipped),
    )
    payload = plan.to_payload(command_prefix=command_prefix)
    if write_plan and groups:
        plan_path = common_root / f"{common_root.name}{KATANA_MERGE_PLAN_SUFFIX}"
        plan_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        payload["plan_file"] = str(plan_path)
        payload["next_command"] = (
            f"{command_prefix} merge --plan-file {plan_path} --root {common_root} --check"
        )
    return payload
