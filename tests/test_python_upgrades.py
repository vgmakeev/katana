from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from katana import (
    SourceSplitMove,
    apply_file_merge,
    apply_source_split,
    assess_source_split,
    check_file_merge,
    parse_merge_plan,
    parse_move_plan,
)
from katana.toolchain import run_toolchain_after_split


def test_split_preserves_imports_after_type_checking_block(tmp_path: Path) -> None:
    source = tmp_path / "mod.py"
    source.write_text(
        "from typing import TYPE_CHECKING\n"
        "\n"
        "if TYPE_CHECKING:\n"
        "    from collections.abc import Callable\n"
        "    from pathlib import Path\n"
        "\n"
        "import json\n"
        "import re\n"
        "\n"
        "def moved(pattern: str, cb: 'Callable[[str], bool]') -> bool:\n"
        "    return re.match(pattern, 'abc') is not None\n"
        "\n"
        "def keep(path: 'Path', data: dict[str, int]) -> str:\n"
        "    return json.dumps(data)\n",
        encoding="utf-8",
    )

    moves = parse_move_plan(source, ["mod_moved.py:moved"], None)
    apply_source_split(source, moves)

    target_text = (tmp_path / "mod_moved.py").read_text(encoding="utf-8")
    source_text = source.read_text(encoding="utf-8")
    assert "import re" in target_text
    assert "import json" not in target_text
    assert "from collections.abc import Callable" in target_text
    assert "from pathlib import Path" not in target_text
    assert "import json" in source_text
    assert "import re" not in source_text
    assert "from pathlib import Path" in source_text


def test_assess_pins_module_getattr_and_dir_hooks(tmp_path: Path) -> None:
    source = tmp_path / "facade.py"
    source.write_text(
        "def helper_a(x: int) -> int:\n"
        "    return x + 1\n"
        "\n"
        "def helper_b(x: int) -> int:\n"
        "    return x + 2\n"
        "\n"
        "def __getattr__(name: str) -> object:\n"
        "    raise AttributeError(name)\n"
        "\n"
        "def __dir__() -> list[str]:\n"
        "    return ['helper_a', 'helper_b']\n",
        encoding="utf-8",
    )

    payload = assess_source_split(source, max_lines=4)
    moved = set(payload["suggested_plan"]["moved_symbols"])
    safe_seeds = {g["seed"] for g in payload["agent"]["safe_moves"]["groups"]}
    assert "__getattr__" not in moved
    assert "__dir__" not in moved
    assert "__getattr__" not in safe_seeds
    assert "__dir__" not in safe_seeds


def test_split_puts_annotation_only_backrefs_in_type_checking_without_cycle(
    tmp_path: Path,
) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    source = pkg / "models.py"
    source.write_text(
        "from __future__ import annotations\n"
        "\n"
        "class Item:\n"
        "    def __init__(self, name: str) -> None:\n"
        "        self.name = name\n"
        "\n"
        "def format_item(item: Item) -> str:\n"
        "    return item.name.upper()\n"
        "\n"
        "def render(name: str) -> str:\n"
        "    return format_item(Item(name))\n",
        encoding="utf-8",
    )

    moves = parse_move_plan(source, ["formatting.py:format_item"], None)
    # Must succeed WITHOUT force=True because Item is annotation-only!
    plan = apply_source_split(source, moves)
    assert not any("import cycle" in w for w in plan.warnings)

    target_text = (pkg / "formatting.py").read_text(encoding="utf-8")
    assert "if TYPE_CHECKING:" in target_text
    assert "    from .models import Item" in target_text

    res = subprocess.run(
        [sys.executable, "-c", "from pkg.models import render; assert render('ok') == 'OK'"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr


def test_split_preserves_private_reexport_for_external_callers_only(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    source = pkg / "core.py"
    source.write_text(
        "def _shared_private() -> int:\n"
        "    return 1\n"
        "\n"
        "def _local_private() -> int:\n"
        "    return 2\n"
        "\n"
        "def api() -> int:\n"
        "    return 3\n",
        encoding="utf-8",
    )
    consumer = pkg / "test_core.py"
    consumer.write_text("from pkg.core import _shared_private\n", encoding="utf-8")

    moves = parse_move_plan(source, ["helpers.py:_shared_private,_local_private"], None)
    apply_source_split(source, moves)

    source_text = source.read_text(encoding="utf-8")
    assert "_shared_private as _shared_private" in source_text
    assert "_local_private" not in source_text


def test_prune_and_merge_rewrite_preserve_noqa_comments(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("class Alpha:\n    pass\n", encoding="utf-8")
    (pkg / "b.py").write_text("class Beta:\n    pass\n", encoding="utf-8")
    facade = pkg / "facade.py"
    facade.write_text(
        "from pkg.a import Alpha as Alpha  # noqa: PLC0414\n"
        "from pkg.b import Beta as Beta  # noqa: PLC0414\n",
        encoding="utf-8",
    )

    specs = parse_merge_plan(
        sources=[str(pkg / "a.py"), str(pkg / "b.py")],
        into=str(pkg / "combined.py"),
        plan_file=None,
        root=tmp_path,
    )
    apply_file_merge(specs, root=tmp_path, lint_fix=False)

    facade_text = facade.read_text(encoding="utf-8")
    assert "from pkg.combined import Alpha as Alpha  # noqa: PLC0414" in facade_text
    assert "from pkg.combined import Beta as Beta  # noqa: PLC0414" in facade_text


def test_merge_deduplicates_identical_assignments_and_resolves_reexport_bindings(
    tmp_path: Path,
) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "type_thing.py").write_text("class Thing:\n    pass\n", encoding="utf-8")
    (pkg / "types.py").write_text("from pkg.type_thing import Thing\n", encoding="utf-8")
    (pkg / "part_a.py").write_text(
        "import logging\n"
        "from typing import TYPE_CHECKING\n"
        "\n"
        "from pkg.type_thing import Thing\n"
        "\n"
        "if TYPE_CHECKING:\n"
        "    from pkg.part_b import make_b\n"
        "    from pathlib import Path\n"
        "\n"
        'LOGGER = logging.getLogger("pkg.mod")\n'
        "\n"
        "def make_a(p: 'Path') -> Thing:\n"
        "    LOGGER.info('%s', p)\n"
        "    return Thing()\n",
        encoding="utf-8",
    )
    (pkg / "part_b.py").write_text(
        "import logging\n"
        "from pkg.types import Thing\n"
        "\n"
        'LOGGER = logging.getLogger("pkg.mod")\n'
        "\n"
        "def make_b() -> Thing:\n"
        "    LOGGER.info('b')\n"
        "    return Thing()\n",
        encoding="utf-8",
    )

    specs = parse_merge_plan(
        sources=[str(pkg / "part_a.py"), str(pkg / "part_b.py")],
        into=str(pkg / "merged.py"),
        plan_file=None,
        root=tmp_path,
    )
    dry = check_file_merge(specs, root=tmp_path)
    assert dry["check"]["ok"] is True

    applied = apply_file_merge(specs, root=tmp_path, lint_fix=False)
    assert applied["check"]["ok"] is True
    merged_text = (pkg / "merged.py").read_text(encoding="utf-8")
    assert merged_text.count('LOGGER = logging.getLogger("pkg.mod")') == 1
    assert "from pkg.part_b" not in merged_text
    assert "if TYPE_CHECKING:" in merged_text
    assert "from pathlib import Path" in merged_text


def test_merge_detects_runtime_import_cycles_and_rewrites_extra_roots(tmp_path: Path) -> None:
    core_root = tmp_path / "core_pkg"
    sibling_root = tmp_path / "tools_pkg"
    pkg = core_root / "mylib"
    pkg.mkdir(parents=True)
    sibling_root.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    # Create a merge that pulls in a cycle with `middle.py`:
    # a.py imports middle.py; middle.py imports b.py -> merging a.py + b.py creates merged <-> middle!
    (pkg / "a.py").write_text(
        "from mylib.middle import mid_val\n\ndef get_a() -> int:\n    return mid_val()\n",
        encoding="utf-8",
    )
    (pkg / "b.py").write_text("BASE = 42\n", encoding="utf-8")
    (pkg / "middle.py").write_text(
        "from mylib.b import BASE\n\ndef mid_val() -> int:\n    return BASE\n",
        encoding="utf-8",
    )
    # Non-python blob that sandbox check should ignore cleanly
    (core_root / "blob.bin").write_bytes(b"\x00\x01\x02")
    sibling_caller = sibling_root / "cli.py"
    sibling_caller.write_text("from mylib.a import get_a\n", encoding="utf-8")

    specs = parse_merge_plan(
        sources=[str(pkg / "a.py"), str(pkg / "b.py")],
        into=str(pkg / "ab.py"),
        plan_file=None,
        root=core_root,
    )
    dry = check_file_merge(specs, root=core_root, extra_roots=(sibling_root,))
    assert dry["check"]["ok"] is True
    assert any("runtime import cycle" in w for w in dry["warnings"])
    assert ["mylib.ab", "mylib.middle"] in dry["import_cycles"]
    assert str(sibling_caller.resolve()) in dry["rewritten_importers"]
    # Dry-run must not mutate sibling_caller on disk!
    assert "from mylib.a import get_a" in sibling_caller.read_text(encoding="utf-8")

    apply_file_merge(specs, root=core_root, lint_fix=False, extra_roots=(sibling_root,))
    assert "from mylib.ab import get_a" in sibling_caller.read_text(encoding="utf-8")


def test_ty_adapter_runs_on_typecheck_and_parses_concise_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "_ty_fake.py"
    source = tmp_path / "mod.py"
    target = tmp_path / "mod_part.py"
    source.write_text("def keep() -> int:\n    return 1\n", encoding="utf-8")
    target.write_text("def moved() -> int:\n    return 'bad'\n", encoding="utf-8")
    script.write_text(
        "import sys\n"
        f"print({str(target)!r} + ':2:12: error[invalid-return-type] Expected int, found str')\n"
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    ty_bin = bin_dir / "ty"
    ty_bin.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    ty_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    payload = run_toolchain_after_split(
        source,
        (SourceSplitMove(target, ("moved",)),),
        typecheck=True,
    )
    assert "ty" in payload["checkers"]
    diags = payload["diagnostics"]
    assert isinstance(diags, list)
    ty_diags = [d for d in diags if d["source"] == "ty"]
    assert ty_diags == [
        {
            "source": "ty",
            "severity": "error",
            "file": str(target),
            "line": 2,
            "column": 12,
            "code": "invalid-return-type",
            "message": "Expected int, found str",
            "fixable": False,
        }
    ]
