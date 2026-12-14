from __future__ import annotations

import ast
from pathlib import Path

from .models import SourceSplitMove
from .outline import outline_python_module
from .python_graph import annotations_are_deferred, split_symbol_references
from .source_io import read_source_text


def _check_code_line_count(path: Path, text: str) -> int:
    if path.suffix == ".py":
        return sum(
            1 for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
        )
    if path.suffix in (".md", ".mdx"):
        return sum(1 for line in text.splitlines() if line.strip())
    if path.suffix == ".css":
        return sum(
            1
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith(("/*", "*"))
        )
    return sum(
        1
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith(("//", "/*", "*"))
    )


def _plan_cycle_warnings(source: Path, moves: tuple[SourceSplitMove, ...]) -> list[str]:
    if not moves:
        return []
    symbols = {symbol.name: symbol for symbol in outline_python_module(source)}
    symbol_file = {symbol.name: source for symbol in symbols.values()}
    for move in moves:
        for moved_symbol in move.symbols:
            symbol_file[moved_symbol] = move.target

    text = read_source_text(source)
    tree = ast.parse(text, filename=str(source))
    runtime_refs, _ = split_symbol_references(
        tree,
        set(symbols),
        deferred_annotations=annotations_are_deferred(tree, source),
    )

    edges: set[tuple[Path, Path]] = set()
    for symbol in symbols.values():
        from_file = symbol_file[symbol.name]
        for reference in runtime_refs.get(symbol.name, symbol.references):
            to_file = symbol_file.get(reference)
            if to_file is not None and to_file != from_file:
                edges.add((from_file, to_file))

    warnings: list[str] = []
    for left, right in sorted(edges):
        if (right, left) in edges and str(left) < str(right):
            warnings.append(f"potential import cycle between {left} and {right}")
    return warnings
