from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from katana import (
    MERGE_PLAN_VERSION,
    apply_file_merge,
    assess_consolidation,
    check_file_merge,
    merge_plan_json_schema,
    parse_merge_plan,
)


def _run_katana(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from katana.cli import main; main(sys.argv[1:])",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def _seed_fragmented_vertical(root: Path) -> Path:
    pkg = root / "orders"
    dom = pkg / "domain"
    dom.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (dom / "__init__.py").write_text(
        "from .holds import Hold\nfrom .rules import evaluate\n\n__all__ = ('Hold', 'evaluate')\n",
        encoding="utf-8",
    )
    (dom / "holds.py").write_text(
        '"""Hold value objects."""\n\n'
        "from __future__ import annotations\n\n"
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=True)\n"
        "class Hold:\n"
        "    order_id: int\n"
        "    active: bool = True\n\n"
        "__all__ = ('Hold',)\n",
        encoding="utf-8",
    )
    (dom / "rules.py").write_text(
        "from __future__ import annotations\n\n"
        "from orders.domain.holds import Hold\n\n"
        "def evaluate(hold: Hold) -> bool:\n"
        "    return hold.active and hold.order_id > 0\n\n"
        "__all__ = ('evaluate',)\n",
        encoding="utf-8",
    )
    (pkg / "service.py").write_text(
        "from orders.domain.holds import Hold\n"
        "from orders.domain.rules import evaluate\n\n"
        "def run(order_id: int) -> bool:\n"
        "    return evaluate(Hold(order_id=order_id))\n",
        encoding="utf-8",
    )
    return pkg


def test_assess_consolidation_detects_subpackage_flatten_and_writes_plan(tmp_path: Path) -> None:
    _seed_fragmented_vertical(tmp_path)
    payload = assess_consolidation(
        [tmp_path], max_lines=500, small_lines=150, headroom_lines=20, write_plan=True
    )

    assert payload["version"] == MERGE_PLAN_VERSION
    assert payload["savings"]["files_removed"] >= 1
    assert len(payload["groups"]) == 1
    group = payload["groups"][0]
    assert group["reason"] == "subpackage_flatten"
    assert group["target"] == "orders/domain.py"
    assert sorted(group["sources"]) == ["orders/domain/holds.py", "orders/domain/rules.py"]
    assert group["external_importers"] == ["orders/service.py"]
    assert Path(payload["plan_file"]).exists()


def test_assess_consolidation_detects_single_importer_sibling(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "helper.py").write_text(
        "def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8"
    )
    (pkg / "owner.py").write_text(
        "from pkg.helper import double\n\ndef compute(x: int) -> int:\n    return double(x) + 1\n",
        encoding="utf-8",
    )

    payload = assess_consolidation([pkg], max_lines=500, small_lines=100)
    assert len(payload["groups"]) == 1
    group = payload["groups"][0]
    assert group["reason"] == "single_importer"
    assert group["target"] == "owner.py"
    assert set(group["sources"]) == {"helper.py", "owner.py"}


def test_check_file_merge_is_dry_run_and_apply_merges_and_rewrites_importers(
    tmp_path: Path,
) -> None:
    _seed_fragmented_vertical(tmp_path)
    plan = assess_consolidation([tmp_path], max_lines=500, small_lines=150, write_plan=True)
    specs = parse_merge_plan(
        sources=[], into=None, plan_file=Path(plan["plan_file"]), root=tmp_path
    )

    dry = check_file_merge(specs, root=tmp_path, max_lines=500)
    assert dry["dry_run"] is True
    assert dry["check"]["ok"] is True
    assert not (tmp_path / "orders" / "domain.py").exists()
    assert (tmp_path / "orders" / "domain" / "holds.py").exists()

    applied = apply_file_merge(specs, root=tmp_path, max_lines=500, lint_fix=False)
    assert applied["check"]["ok"] is True
    merged_path = tmp_path / "orders" / "domain.py"
    assert merged_path.exists()
    assert not (tmp_path / "orders" / "domain").exists()

    merged_text = merged_path.read_text(encoding="utf-8")
    # Topological ordering: Hold must be defined before evaluate(hold: Hold).
    assert merged_text.index("class Hold:") < merged_text.index("def evaluate(")
    assert "from orders.domain.holds" not in merged_text
    assert '"Hold"' in merged_text and '"evaluate"' in merged_text

    # External importer rewritten and executable!
    service_text = (tmp_path / "orders" / "service.py").read_text(encoding="utf-8")
    assert "from orders.domain import Hold" in service_text
    assert "from orders.domain import evaluate" in service_text

    result = subprocess.run(
        [sys.executable, "-c", "from orders.service import run; assert run(7) is True"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_merge_rejects_symbol_collisions_and_path_traversal(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("VALUE = 1\n", encoding="utf-8")
    (pkg / "b.py").write_text("VALUE = 2\n", encoding="utf-8")

    specs = parse_merge_plan(
        sources=[str(pkg / "a.py"), str(pkg / "b.py")],
        into=str(pkg / "merged.py"),
        plan_file=None,
        root=tmp_path,
    )
    dry = check_file_merge(specs, root=tmp_path)
    assert dry["check"]["ok"] is False
    assert any("Symbol collision" in err for err in dry["check"]["errors"])

    with pytest.raises(ValueError, match="escapes project root"):
        parse_merge_plan(
            sources=[str(pkg / "a.py")],
            into=str(tmp_path.parent / "escaped.py"),
            plan_file=None,
            root=tmp_path,
        )


def test_cli_small_merge_and_schema_end_to_end(tmp_path: Path) -> None:
    _seed_fragmented_vertical(tmp_path)

    schema_res = _run_katana("schema", "--kind", "merge", "--json", cwd=tmp_path)
    assert schema_res.returncode == 0, schema_res.stderr
    assert json.loads(schema_res.stdout) == merge_plan_json_schema()

    small_res = _run_katana("small", str(tmp_path), "--write-plan", "--json", cwd=tmp_path)
    assert small_res.returncode == 0, small_res.stderr
    small_payload = json.loads(small_res.stdout)
    plan_file = small_payload["plan_file"]

    check_res = _run_katana(
        "merge",
        "--plan-file",
        plan_file,
        "--root",
        str(tmp_path),
        "--check",
        "--json",
        cwd=tmp_path,
    )
    assert check_res.returncode == 0, check_res.stderr
    assert json.loads(check_res.stdout)["check"]["ok"] is True

    merge_res = _run_katana(
        "merge",
        "--plan-file",
        plan_file,
        "--root",
        str(tmp_path),
        "--no-lint-fix",
        "--json",
        cwd=tmp_path,
    )
    assert merge_res.returncode == 0, merge_res.stderr
    merge_payload = json.loads(merge_res.stdout)
    assert merge_payload["check"]["ok"] is True
    assert (tmp_path / "orders" / "domain.py").exists()
