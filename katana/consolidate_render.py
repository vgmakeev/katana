"""AST-preserving module parser and renderer for Katana Python file consolidation."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .consolidate_models import MergeSpec
from .imports import _format_from_import, _prune_unused_imports
from .outline import _symbol_name
from .python_graph import (
    attach_noqa_suffix,
    extract_noqa_suffix,
    is_type_checking_if,
    module_name_for_path,
    resolve_import_module,
    resolve_reexport_origin,
)
from .source_io import read_source_text


@dataclass(frozen=True)
class _ParsedModule:
    path: Path
    module: str
    tree: ast.Module
    lines: list[str]
    docstring: str | None
    future_imports: tuple[str, ...]
    imports: tuple[ast.Import | ast.ImportFrom, ...]
    type_checking_imports: tuple[ast.Import | ast.ImportFrom, ...]
    body_blocks: tuple[tuple[str | None, ast.stmt, list[str]], ...]
    all_names: tuple[str, ...]
    symbols: frozenset[str]


def _extract_all_names(node: ast.Assign) -> tuple[str, ...]:
    if not isinstance(node.value, (ast.Tuple, ast.List)):
        return ()
    return tuple(
        elt.value
        for elt in node.value.elts
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
    )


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
    tc_imports: list[ast.Import | ast.ImportFrom] = []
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
            futures.extend(alias.name for alias in node.names)
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
            continue
        if is_type_checking_if(node):
            assert isinstance(node, ast.If)
            if all(isinstance(sub, (ast.Import, ast.ImportFrom)) for sub in node.body):
                tc_imports.extend(
                    sub for sub in node.body if isinstance(sub, (ast.Import, ast.ImportFrom))
                )
                continue
        if _is_all_assign(node):
            assert isinstance(node, ast.Assign)
            all_names.extend(_extract_all_names(node))
            continue
        body_nodes.append(node)

    blocks: list[tuple[str | None, ast.stmt, list[str]]] = []
    for node in body_nodes:
        start = node.lineno
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and node.decorator_list
        ):
            start = min(d.lineno for d in node.decorator_list)
        end = node.end_lineno or node.lineno
        sym = _symbol_name(node)
        blocks.append((sym if sym != "__all__" else None, node, lines[start - 1 : end]))

    symbols = frozenset(sym for sym, _node, _blk in blocks if sym is not None)
    return _ParsedModule(
        path=path,
        module=mod_name,
        tree=tree,
        lines=lines,
        docstring=docstring,
        future_imports=tuple(dict.fromkeys(futures)),
        imports=tuple(imports),
        type_checking_imports=tuple(tc_imports),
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
        if mod in visited or mod in stack:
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


def _collect_import_section(
    ordered: list[_ParsedModule],
    *,
    merged_modules: set[str],
    target: Path,
    root: Path,
    use_type_checking: bool,
    reexport_cache: dict[Path, ast.Module | None],
) -> tuple[list[str], dict[str, list[str]], dict[str, str]]:
    import_bindings: dict[str, tuple[str, str]] = {}
    plain_imports: list[str] = []
    from_imports: dict[str, list[str]] = defaultdict(list)
    from_noqa: dict[str, str] = {}

    for m in ordered:
        nodes = m.type_checking_imports if use_type_checking else m.imports
        for node in nodes:
            noqa = extract_noqa_suffix(m.lines, node.lineno, node.end_lineno or node.lineno)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in merged_modules:
                        continue
                    bound = alias.asname or alias.name.split(".")[0]
                    origin = (alias.name, "")
                    if bound in import_bindings and import_bindings[bound] != origin:
                        raise ValueError(
                            f"Conflicting import binding {bound!r} while merging into {target}"
                        )
                    if bound not in import_bindings:
                        import_bindings[bound] = origin
                        rendered = (
                            f"import {alias.name}\n"
                            if alias.asname is None
                            else f"import {alias.name} as {alias.asname}\n"
                        )
                        plain_imports.append(attach_noqa_suffix(rendered, noqa))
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
                        prev_canon = resolve_reexport_origin(
                            *import_bindings[bound], root, cache=reexport_cache
                        )
                        curr_canon = resolve_reexport_origin(*origin, root, cache=reexport_cache)
                        if prev_canon != curr_canon:
                            raise ValueError(
                                f"Conflicting import binding {bound!r} while merging into {target}"
                            )
                        continue
                    if bound not in import_bindings:
                        import_bindings[bound] = origin
                        entry = (
                            alias.name
                            if alias.asname is None
                            else f"{alias.name} as {alias.asname}"
                        )
                        from_imports[resolved].append(entry)
                        if noqa and resolved not in from_noqa:
                            from_noqa[resolved] = noqa
    return plain_imports, from_imports, from_noqa


def _render_merged_module(
    spec: MergeSpec,
    parsed: list[_ParsedModule],
    root: Path,
) -> str:
    ordered = _toposort_modules(parsed)
    merged_modules = {m.module for m in ordered}
    target_mod = module_name_for_path(spec.target, root)
    merged_modules.add(target_mod)

    # Check top-level symbol collisions, deduplicating identical Assign/AnnAssign definitions.
    seen_symbols: dict[str, tuple[Path, ast.stmt]] = {}
    skip_blocks: set[tuple[Path, int]] = set()
    for m in ordered:
        for idx, (sym, node, _block) in enumerate(m.body_blocks):
            if sym is None:
                continue
            if sym in seen_symbols:
                prev_path, prev_node = seen_symbols[sym]
                if (
                    isinstance(prev_node, (ast.Assign, ast.AnnAssign))
                    and isinstance(node, (ast.Assign, ast.AnnAssign))
                    and ast.dump(prev_node) == ast.dump(node)
                ):
                    skip_blocks.add((m.path, idx))
                    continue
                raise ValueError(f"Symbol collision for {sym!r} between {prev_path} and {m.path}")
            seen_symbols[sym] = (m.path, node)

    futures = tuple(dict.fromkeys(name for m in ordered for name in m.future_imports))
    docstring = next((m.docstring for m in ordered if m.path == spec.target and m.docstring), None)
    if docstring is None:
        docstring = next((m.docstring for m in ordered if m.docstring), None)

    reexport_cache: dict[Path, ast.Module | None] = {}
    plain_imports, from_imports, from_noqa = _collect_import_section(
        ordered,
        merged_modules=merged_modules,
        target=spec.target,
        root=root,
        use_type_checking=False,
        reexport_cache=reexport_cache,
    )
    tc_plain, tc_from, tc_noqa = _collect_import_section(
        ordered,
        merged_modules=merged_modules,
        target=spec.target,
        root=root,
        use_type_checking=True,
        reexport_cache=reexport_cache,
    )

    has_tc = bool(tc_plain or tc_from)
    if has_tc and not any(
        "TYPE_CHECKING" in name for names in from_imports.values() for name in names
    ):
        from_imports["typing"].append("TYPE_CHECKING")

    out: list[str] = []
    if docstring:
        out.append(docstring if docstring.endswith("\n") else docstring + "\n")
        out.append("\n")
    if futures:
        out.append(f"from __future__ import {', '.join(futures)}\n\n")
    out.extend(plain_imports)
    for mod in sorted(from_imports):
        stmt = _format_from_import(mod, from_imports[mod])
        out.append(attach_noqa_suffix(stmt, from_noqa.get(mod, "")))
    if has_tc:
        if plain_imports or from_imports:
            out.append("\n")
        out.append("if TYPE_CHECKING:\n")
        for stmt in tc_plain:
            out.extend(f"    {ln}" for ln in stmt.splitlines(keepends=True))
        for mod in sorted(tc_from):
            stmt = attach_noqa_suffix(_format_from_import(mod, tc_from[mod]), tc_noqa.get(mod, ""))
            out.extend(f"    {ln}" for ln in stmt.splitlines(keepends=True))
    if plain_imports or from_imports or has_tc:
        out.append("\n")

    for m in ordered:
        for idx, (_sym, _node, block) in enumerate(m.body_blocks):
            if (m.path, idx) in skip_blocks:
                continue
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
