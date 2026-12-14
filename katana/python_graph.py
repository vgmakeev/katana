"""Python AST graph helpers for split/merge accuracy: deferred annotations,
TYPE_CHECKING blocks, noqa preservation, project-wide private caller detection,
re-export origin resolution, and runtime import-cycle detection.
"""

from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

from .outline import _symbol_name
from .source_io import read_source_text

DEFAULT_EXCLUDE_DIRS: tuple[str, ...] = (
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".eggs",
    "node_modules",
    ".next",
    ".turbo",
    "dist",
    "build",
    "target",
    "htmlcov",
    "reference",
)

_NOQA_RE = re.compile(r"(#\s*noqa\b[^\r\n]*)")
_REQUIRES_PY_RE = re.compile(r'requires-python\s*=\s*["\']([^"\']+)["\']')
_PY_MINOR_RE = re.compile(r"3\.(\d+)")
_SCAN_FILE_CAP = 5_000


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


def is_type_checking_if(node: ast.stmt) -> bool:
    """Return True for `if TYPE_CHECKING:` or `if typing.TYPE_CHECKING:` blocks."""
    if not isinstance(node, ast.If) or node.orelse:
        return False
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def has_future_annotations(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )


def annotations_are_deferred(tree: ast.Module, source: Path) -> bool:
    """Whether function/variable annotations are lazily evaluated for `source`."""
    if has_future_annotations(tree):
        return True
    for candidate in (source.resolve().parent, *source.resolve().parents[:6]):
        pyproject = candidate / "pyproject.toml"
        if pyproject.exists():
            try:
                content = pyproject.read_text(encoding="utf-8")
            except OSError:
                break
            match = _REQUIRES_PY_RE.search(content)
            if match:
                minors = [int(m) for m in _PY_MINOR_RE.findall(match.group(1))]
                if minors and min(minors) < 14:
                    return False
                if minors and min(minors) >= 14:
                    return True
            break
        if (candidate / ".git").exists():
            break
    return sys.version_info >= (3, 14)


class _RefSplitter(ast.NodeVisitor):
    def __init__(self, *, deferred_annotations: bool) -> None:
        self._deferred = deferred_annotations
        self._annotation_depth = 0
        self._class_bases_stack: list[bool] = []
        self.runtime: set[str] = set()
        self.annotation: set[str] = set()

    def _visit_annotation(self, node: ast.AST | None) -> None:
        if node is None:
            return
        if self._deferred:
            self._visit_lazy(node)
        else:
            self.visit(node)

    def _visit_lazy(self, node: ast.AST | None) -> None:
        if node is None:
            return
        self._annotation_depth += 1
        try:
            self.visit(node)
        finally:
            self._annotation_depth -= 1

    def visit_Name(self, node: ast.Name) -> None:
        if self._annotation_depth > 0:
            self.annotation.add(node.id)
        else:
            self.runtime.add(node.id)

    def visit_Constant(self, node: ast.Constant) -> None:
        if self._annotation_depth > 0 and isinstance(node.value, str):
            try:
                expr = ast.parse(node.value, mode="eval")
            except SyntaxError:
                return
            self.annotation.update(n.id for n in ast.walk(expr) if isinstance(n, ast.Name))

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for type_param in getattr(node, "type_params", ()):
            self._visit_lazy(type_param)
        args = node.args
        for default in args.defaults:
            self.visit(default)
        for kw_default in args.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)
        all_args = [*args.posonlyargs, *args.args, *args.kwonlyargs]
        if args.vararg is not None:
            all_args.append(args.vararg)
        if args.kwarg is not None:
            all_args.append(args.kwarg)
        for arg in all_args:
            self._visit_annotation(arg.annotation)
        self._visit_annotation(node.returns)
        for stmt in node.body:
            self.visit(stmt)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)
        for type_param in getattr(node, "type_params", ()):
            self._visit_lazy(type_param)
        self._class_bases_stack.append(bool(node.bases or node.keywords))
        try:
            for stmt in node.body:
                self.visit(stmt)
        finally:
            self._class_bases_stack.pop()

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.visit(node.target)
        if node.value is not None:
            self.visit(node.value)
        # Metaclasses (e.g. BaseModel, TypedDict) may inspect class-body annotations eagerly.
        if self._class_bases_stack and self._class_bases_stack[-1]:
            self.visit(node.annotation)
        else:
            self._visit_annotation(node.annotation)

    def visit_TypeAlias(self, node: ast.TypeAlias) -> None:
        self.visit(node.name)
        for type_param in node.type_params:
            self._visit_lazy(type_param)
        self._visit_lazy(node.value)


def split_symbol_references(
    tree: ast.Module,
    names: set[str],
    *,
    deferred_annotations: bool = True,
) -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Partition top-level symbol references into runtime vs annotation-only."""
    runtime_refs: dict[str, tuple[str, ...]] = {}
    type_only_refs: dict[str, tuple[str, ...]] = {}
    for stmt in tree.body:
        sym = _symbol_name(stmt)
        if sym is None or sym not in names:
            continue
        splitter = _RefSplitter(deferred_annotations=deferred_annotations)
        splitter.visit(stmt)
        runtime = (splitter.runtime & names) - {sym}
        type_only = ((splitter.annotation & names) - {sym}) - runtime
        runtime_refs[sym] = tuple(sorted(runtime))
        type_only_refs[sym] = tuple(sorted(type_only))
    return runtime_refs, type_only_refs


def extract_noqa_suffix(lines: list[str], start_line: int, end_line: int) -> str:
    """Return a trailing `# noqa...` comment attached to the statement, if any."""
    for line in lines[start_line - 1 : end_line]:
        match = _NOQA_RE.search(line)
        if match:
            return match.group(1).strip()
    return ""


def attach_noqa_suffix(rendered: str, suffix: str) -> str:
    """Attach a `# noqa...` suffix to the first line of a rendered import statement."""
    if not suffix or "# noqa" in rendered:
        return rendered
    parts = rendered.splitlines(keepends=True)
    if not parts:
        return rendered
    first = parts[0]
    eol = "\r\n" if first.endswith("\r\n") else ("\n" if first.endswith("\n") else "")
    stem = first[: len(first) - len(eol)] if eol else first
    parts[0] = f"{stem}  {suffix}{eol}"
    return "".join(parts)


def find_project_root(path: Path) -> Path:
    """Locate the enclosing project or package root for `path`."""
    start = path.resolve().parent if path.is_file() or path.suffix else path.resolve()
    for candidate in (start, *start.parents[:8]):
        if (candidate / ".git").exists() or (candidate / "pyproject.toml").exists():
            return candidate
    current = start
    while (current / "__init__.py").exists() and current.parent != current:
        current = current.parent
    return current


def iter_python_files(
    root: Path,
    exclude_dirs: tuple[str, ...] = DEFAULT_EXCLUDE_DIRS,
    *,
    cap: int | None = None,
) -> list[Path]:
    """Walk `.py` files under `root` pruning excluded directories in-place."""
    excluded = set(exclude_dirs)
    resolved_root = root.resolve()
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(resolved_root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in excluded and not d.endswith(".egg-info")
        )
        for filename in sorted(filenames):
            if filename.endswith(".py"):
                files.append(Path(dirpath) / filename)
                if cap is not None and len(files) >= cap:
                    return files
    return files


def _import_matches_source(
    node: ast.ImportFrom,
    importer: Path,
    source_resolved: Path,
) -> bool:
    module_parts = tuple(p for p in (node.module or "").split(".") if p)
    if node.level > 0:
        base = importer.parent
        for _ in range(node.level - 1):
            base = base.parent
        candidate = base.joinpath(*module_parts) if module_parts else base
        return (
            candidate.with_suffix(".py") == source_resolved
            or (candidate / "__init__.py") == source_resolved
        )
    if not module_parts:
        return False
    source_parts = source_resolved.with_suffix("").parts
    if source_resolved.name == "__init__.py":
        source_parts = source_resolved.parent.parts
    return len(source_parts) >= len(module_parts) and source_parts[-len(module_parts) :] == (
        module_parts
    )


def external_private_importers(
    source: Path,
    moved_private: set[str],
    *,
    root: Path | None = None,
    exclude_dirs: tuple[str, ...] = DEFAULT_EXCLUDE_DIRS,
) -> set[str]:
    """Return moved `_private` symbols that are imported from `source` elsewhere."""
    if not moved_private:
        return set()
    source_resolved = source.resolve()
    scan_root = (root or find_project_root(source_resolved)).resolve()
    stem = (
        source_resolved.parent.name
        if source_resolved.name == "__init__.py"
        else source_resolved.stem
    )
    found: set[str] = set()

    for path in iter_python_files(scan_root, exclude_dirs, cap=_SCAN_FILE_CAP):
        if path == source_resolved:
            continue
        try:
            text = read_source_text(path)
        except OSError, UnicodeDecodeError:
            continue
        if stem not in text:
            continue
        try:
            tree = ast.parse(text, filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and _import_matches_source(
                node, path, source_resolved
            ):
                found.update(a.name for a in node.names if a.name in moved_private)
        if found == moved_private:
            break
    return found


def _path_for_module(module: str, root: Path) -> Path | None:
    if not module:
        return None
    parts = module.split(".")
    for candidate in (
        root.joinpath(*parts).with_suffix(".py"),
        root.joinpath(*parts, "__init__.py"),
    ):
        if candidate.exists():
            return candidate
    return None


def resolve_reexport_origin(
    module: str,
    name: str,
    root: Path,
    *,
    cache: dict[Path, ast.Module | None] | None = None,
    max_depth: int = 4,
) -> tuple[str, str]:
    """Follow re-export `from ... import ...` chains inside `root` to canonical origin."""
    parsed_cache = cache if cache is not None else {}
    current_mod, current_name = module, name
    visited: set[tuple[str, str]] = set()
    for _ in range(max_depth):
        if (current_mod, current_name) in visited:
            break
        visited.add((current_mod, current_name))
        mod_path = _path_for_module(current_mod, root)
        if mod_path is None:
            break
        if mod_path not in parsed_cache:
            try:
                parsed_cache[mod_path] = ast.parse(
                    read_source_text(mod_path), filename=str(mod_path)
                )
            except OSError, SyntaxError, UnicodeDecodeError:
                parsed_cache[mod_path] = None
        tree = parsed_cache[mod_path]
        if tree is None:
            break
        if any(_symbol_name(stmt) == current_name for stmt in tree.body):
            return (current_mod, current_name)
        next_step = next(
            (
                (resolve_import_module(stmt, mod_path, current_mod), alias.name)
                for stmt in tree.body
                if isinstance(stmt, ast.ImportFrom) and stmt.module != "__future__"
                for alias in stmt.names
                if (alias.asname or alias.name) == current_name
            ),
            None,
        )
        if next_step is None:
            break
        current_mod, current_name = next_step
    return (current_mod, current_name)


def _runtime_import_nodes(stmts: list[ast.stmt]) -> list[ast.Import | ast.ImportFrom]:
    found: list[ast.Import | ast.ImportFrom] = []
    for stmt in stmts:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            found.append(stmt)
        elif isinstance(stmt, ast.If) and not is_type_checking_if(stmt):
            found.extend(_runtime_import_nodes([*stmt.body, *stmt.orelse]))
        elif isinstance(stmt, ast.Try):
            nested = [*stmt.body, *stmt.orelse, *stmt.finalbody]
            for handler in stmt.handlers:
                nested.extend(handler.body)
            found.extend(_runtime_import_nodes(nested))
    return found


def _tarjan_sccs(graph: dict[str, set[str]]) -> list[tuple[str, ...]]:
    index = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    sccs: list[tuple[str, ...]] = []

    def visit(node: str) -> None:
        nonlocal index
        indices[node] = lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for neighbor in sorted(graph.get(node, ())):
            if neighbor not in indices:
                visit(neighbor)
                lowlink[node] = min(lowlink[node], lowlink[neighbor])
            elif neighbor in on_stack:
                lowlink[node] = min(lowlink[node], indices[neighbor])
        if lowlink[node] == indices[node]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) >= 2:
                sccs.append(tuple(sorted(component)))

    for node in sorted(graph):
        if node not in indices:
            visit(node)
    return sorted(sccs)


def detect_runtime_import_cycles(
    root: Path,
    *,
    focus_modules: set[str] | None = None,
    exclude_dirs: tuple[str, ...] = DEFAULT_EXCLUDE_DIRS,
) -> list[tuple[str, ...]]:
    """Detect module-level runtime import cycles (ignoring `if TYPE_CHECKING:`)."""
    resolved_root = root.resolve()
    path_by_mod = {
        module_name_for_path(p, resolved_root): p
        for p in iter_python_files(resolved_root, exclude_dirs)
    }
    known = set(path_by_mod)
    graph: dict[str, set[str]] = {mod: set() for mod in known}
    for mod, path in path_by_mod.items():
        try:
            tree = ast.parse(read_source_text(path), filename=str(path))
        except OSError, SyntaxError, UnicodeDecodeError:
            continue
        for node in _runtime_import_nodes(tree.body):
            if isinstance(node, ast.Import):
                graph[mod].update(a.name for a in node.names if a.name in known and a.name != mod)
                continue
            resolved = resolve_import_module(node, path, mod)
            candidates = [
                resolved,
                *(f"{resolved}.{a.name}" if resolved else a.name for a in node.names),
            ]
            graph[mod].update(c for c in candidates if c in known and c != mod)
    sccs = _tarjan_sccs(graph)
    return sccs if focus_modules is None else [scc for scc in sccs if set(scc) & focus_modules]
