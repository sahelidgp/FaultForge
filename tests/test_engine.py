from pathlib import Path
import pytest

from src.core.engine import collect_python_files, execute_mutation_suite


def test_sandbox_never_modifies_original_target(tmp_path: Path):
    target = tmp_path / "calc.py"
    tests = tmp_path / "test_calc.py"
    original_src = (
        "def gt_ten(x):\n"
        "    if x > 10:\n"
        "        return True\n"
        "    return False\n"
    )
    target.write_text(original_src, encoding="utf-8")
    tests.write_text(
        "from calc import gt_ten\n"
        "def test_gt():\n"
        "    assert gt_ten(15) is True\n"
        "    assert gt_ten(5) is False\n",
        encoding="utf-8",
    )

    summary = execute_mutation_suite(target, tests, workers=2)
    assert target.read_text(encoding="utf-8") == original_src
    assert summary.baseline_passed is True
    assert summary.total_mutants > 0
    assert summary.survived >= 1  # x > 10 -> x >= 10 survives without x == 10 test


def test_baseline_failure_aborts_cleanly(tmp_path: Path):
    target = tmp_path / "mod.py"
    tests = tmp_path / "test_mod.py"
    target.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    tests.write_text(
        "from mod import add\ndef test_broken():\n    assert add(1, 1) == 999\n",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="Baseline test suite failed"):
        execute_mutation_suite(target, tests, workers=1)


def test_infinite_loop_mutant_classified_as_timeout(tmp_path: Path):
    target = tmp_path / "loop_mod.py"
    tests = tmp_path / "test_loop_mod.py"
    target.write_text(
        "def count_down(n):\n"
        "    steps = 0\n"
        "    while n > 0:\n"
        "        n -= 1\n"
        "        steps += 1\n"
        "    return steps\n",
        encoding="utf-8",
    )
    tests.write_text(
        "from loop_mod import count_down\n"
        "def test_count_down():\n"
        "    assert count_down(3) == 3\n",
        encoding="utf-8",
    )

    summary = execute_mutation_suite(target, tests, workers=2, timeout=2.0)
    # n -= 1 mutated to n += 1 triggers an infinite loop caught by timeout
    assert summary.timed_out >= 1


def test_coverage_filter_marks_uncovered_lines(tmp_path: Path):
    target = tmp_path / "partial.py"
    tests = tmp_path / "test_partial.py"
    target.write_text(
        "def used(x):\n"
        "    return x + 1\n\n"
        "def dead_code(y):\n"
        "    return y + 2\n",
        encoding="utf-8",
    )
    tests.write_text(
        "from partial import used\ndef test_used():\n    assert used(1) == 2\n",
        encoding="utf-8",
    )

    summary = execute_mutation_suite(target, tests, workers=1, coverage_filter=True)
    assert summary.no_coverage >= 1
    assert summary.line_coverage_pct < 100.0


def test_collect_python_files_directory(tmp_path: Path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("x = 1\n", encoding="utf-8")
    (pkg / "test_a.py").write_text("def test_x(): pass\n", encoding="utf-8")
    files = collect_python_files(pkg)
    assert [f.name for f in files] == ["a.py"]
