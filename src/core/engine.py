from __future__ import annotations

import ast
import dis
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from src.core.ast_hacker import MutationTarget, apply_mutation, discover_mutations

IGNORE_DIRS = {
    ".git",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "dist",
    "build",
}


@dataclass
class MutantResult:
    """Execution outcome for a single injected mutant."""

    id: int
    file: str
    line: int
    col: int
    function: str
    category: str
    name: str
    original_code: str
    mutated_code: str
    status: str  # KILLED | TIMEOUT | SURVIVED | NO_COVERAGE | ERROR
    duration_ms: float
    pitfall_hint: str
    reason: str = ""
    failure_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "file": self.file,
            "line": self.line,
            "col": self.col,
            "function": self.function,
            "category": self.category,
            "name": self.name,
            "original_code": self.original_code,
            "mutated_code": self.mutated_code,
            "status": self.status,
            "duration_ms": round(self.duration_ms, 2),
            "pitfall_hint": self.pitfall_hint,
            "reason": self.reason,
            "failure_summary": self.failure_summary,
        }


@dataclass
class MutationRunSummary:
    """Full run telemetry and aggregate metrics."""

    target: str
    tests: str
    total_mutants: int
    killed: int
    timed_out: int
    survived: int
    no_coverage: int
    errors: int
    mutation_score: float
    covered_mutation_score: float
    line_coverage_pct: float
    coverage_vs_mutation_gap: float
    baseline_passed: bool
    baseline_duration_s: float
    total_duration_s: float
    mutants_per_sec: float
    workers: int
    coverage_filter: bool
    covered_lines_by_file: dict[str, list[int]] = field(default_factory=dict)
    executable_lines_by_file: dict[str, list[int]] = field(default_factory=dict)
    category_breakdown: dict[str, dict[str, int]] = field(default_factory=dict)
    results: list[MutantResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "tests": self.tests,
            "total_mutants": self.total_mutants,
            "killed": self.killed,
            "timed_out": self.timed_out,
            "survived": self.survived,
            "no_coverage": self.no_coverage,
            "errors": self.errors,
            "mutation_score": round(self.mutation_score, 2),
            "covered_mutation_score": round(self.covered_mutation_score, 2),
            "line_coverage_pct": round(self.line_coverage_pct, 2),
            "coverage_vs_mutation_gap": round(self.coverage_vs_mutation_gap, 2),
            "baseline_passed": self.baseline_passed,
            "baseline_duration_s": round(self.baseline_duration_s, 3),
            "total_duration_s": round(self.total_duration_s, 3),
            "mutants_per_sec": round(self.mutants_per_sec, 2),
            "workers": self.workers,
            "coverage_filter": self.coverage_filter,
            "covered_lines_by_file": self.covered_lines_by_file,
            "executable_lines_by_file": self.executable_lines_by_file,
            "category_breakdown": self.category_breakdown,
            "results": [r.to_dict() for r in self.results],
        }


def collect_python_files(target_path: str | Path) -> list[Path]:
    """Collect target Python files from a file path or directory."""
    path = Path(target_path).resolve()
    if path.is_file():
        return [path]
    if not path.is_dir():
        return []
    files: list[Path] = []
    for root, dirs, filenames in os.walk(path):
        dirs[:] = sorted(d for d in dirs if d not in IGNORE_DIRS and not d.startswith("."))
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            if fname.startswith("test_") or fname.endswith("_test.py"):
                continue
            full = Path(root) / fname
            if fname == "__init__.py" and full.stat().st_size == 0:
                continue
            files.append(full)
    return files


def get_executable_lines(source_code: str, filename: str = "<string>") -> set[int]:
    """Return executable line numbers in a Python module using bytecode line tables."""
    code_obj = compile(source_code, filename, "exec")
    lines: set[int] = set()

    def _walk_code(co: types.CodeType) -> None:
        for _, lineno in dis.findlinestarts(co):
            if lineno and lineno > 0:
                lines.add(lineno)
        for const in co.co_consts:
            if isinstance(const, types.CodeType):
                _walk_code(const)

    _walk_code(code_obj)
    return lines


def _build_env(extra_paths: list[Path]) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["LANGSMITH_TRACING"] = "false"
    env["LANGCHAIN_TRACING_V2"] = "false"
    joined = os.pathsep.join(str(p) for p in extra_paths)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{joined}{os.pathsep}{existing}" if existing else joined
    return env


@dataclass(frozen=True)
class PytestRunOutcome:
    """Structured outcome from running pytest in an isolated temporary workspace."""

    passed: bool
    timed_out: bool
    returncode: int | None
    failure_kind: str  # NONE | ASSERTION_FAILURE | RUNTIME_EXCEPTION | IMPORT_ERROR | SYNTAX_ERROR | COLLECTION_ERROR | NO_TESTS | TIMEOUT | INTERNAL_ERROR
    output: str


def classify_pytest_failure(returncode: int | None, timed_out: bool, output: str) -> str:
    """Classify a pytest outcome so collection/import/syntax/timeout errors are never confused with assertion kills."""
    if timed_out:
        return "TIMEOUT"
    if returncode == 0:
        return "NONE"
    if returncode == 5:
        return "NO_TESTS"
    if "SyntaxError" in output or "IndentationError" in output:
        return "SYNTAX_ERROR"
    if "ModuleNotFoundError" in output or "ImportError" in output:
        return "IMPORT_ERROR"
    if returncode == 2 or "ERROR collecting" in output or "Interrupted:" in output:
        return "COLLECTION_ERROR"
    if returncode in (3, 4) or "INTERNALERROR" in output:
        return "INTERNAL_ERROR"
    if returncode == 1:
        has_non_assert_exc = bool(
            re.search(
                r"^\s*E\s+(?!AssertionError\b)[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)\b",
                output,
                re.MULTILINE,
            )
        )
        has_assert_exc = bool(
            re.search(r"\bAssertionError\b", output)
            or re.search(r"^\s*E\s+assert\b", output, re.MULTILINE)
        )
        if has_assert_exc and not has_non_assert_exc:
            return "ASSERTION_FAILURE"
        return "RUNTIME_EXCEPTION"
    return "INTERNAL_ERROR"


def run_tests_detailed(
    test_path: str | Path,
    timeout: float = 15.0,
    cwd: str | Path | None = None,
    extra_pythonpath: list[Path] | None = None,
) -> PytestRunOutcome:
    """Execute pytest with timeout and return classified failure metadata."""
    cmd = [sys.executable, "-B", "-m", "pytest", str(test_path), "--tb=short", "-q", "--no-header"]
    env = _build_env(extra_pythonpath or [])
    try:
        result = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = ((result.stdout or "") + ("\n" + result.stderr if result.stderr else "")).strip()
        kind = classify_pytest_failure(result.returncode, False, output)
        return PytestRunOutcome(
            passed=(result.returncode == 0),
            timed_out=False,
            returncode=result.returncode,
            failure_kind=kind,
            output=output[-1000:],
        )
    except subprocess.TimeoutExpired:
        msg = f"Test execution timed out after {timeout:.1f}s (possible infinite loop)."
        return PytestRunOutcome(
            passed=False,
            timed_out=True,
            returncode=None,
            failure_kind="TIMEOUT",
            output=msg,
        )


def run_tests(
    test_path: str | Path,
    timeout: float = 15.0,
    cwd: str | Path | None = None,
    extra_pythonpath: list[Path] | None = None,
) -> tuple[bool, bool, str]:
    """Execute pytest on test_path with timeout and bytecode disabled.

    Returns (passed, timed_out, output_snippet).
    """
    outcome = run_tests_detailed(
        test_path=test_path,
        timeout=timeout,
        cwd=cwd,
        extra_pythonpath=extra_pythonpath,
    )
    return (outcome.passed, outcome.timed_out, outcome.output[-600:])


def run_baseline_with_coverage(
    sandbox_root: Path,
    sandbox_tests: Path,
    sandbox_target_files: list[Path],
    extra_pythonpath: list[Path],
    timeout: float = 30.0,
) -> tuple[bool, float, dict[str, set[int]], str]:
    """Run baseline pytest once inside sandbox while recording executed lines per target file."""
    cov_out_file = sandbox_root / ".faultforge_cov.json"
    target_norm_map = {
        os.path.normcase(os.path.abspath(str(p))): p for p in sandbox_target_files
    }

    harness = """
import json, os, sys, threading, pytest

targets = set(json.loads(sys.argv[1]))
out_path = sys.argv[2]
test_target = sys.argv[3]
executed = {t: set() for t in targets}

def _norm(p):
    return os.path.normcase(os.path.abspath(p))

def tracer(frame, event, arg):
    if event == "call":
        fn = _norm(frame.f_code.co_filename)
        if fn in targets:
            executed[fn].add(frame.f_lineno)
            def local_tracer(f, ev, a):
                if ev == "line":
                    executed[fn].add(f.f_lineno)
                return local_tracer
            return local_tracer
    return None

sys.settrace(tracer)
threading.settrace(tracer)
try:
    rc = pytest.main([test_target, "-q", "--tb=short", "--no-header"])
finally:
    sys.settrace(None)
    threading.settrace(None)

serializable = {k: sorted(v) for k, v in executed.items()}
with open(out_path, "w", encoding="utf-8") as fh:
    json.dump(serializable, fh)
sys.exit(rc)
""".strip()

    env = _build_env(extra_pythonpath)
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                harness,
                json.dumps(list(target_norm_map.keys())),
                str(cov_out_file),
                str(sandbox_tests),
            ],
            cwd=str(sandbox_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        duration = time.perf_counter() - start
        output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        covered: dict[str, set[int]] = {}
        if cov_out_file.exists():
            raw = json.loads(cov_out_file.read_text(encoding="utf-8"))
            cov_out_file.unlink(missing_ok=True)
            for norm_path, line_list in raw.items():
                orig_p = target_norm_map.get(norm_path)
                if orig_p is not None:
                    rel = str(orig_p.relative_to(sandbox_root)).replace("\\", "/")
                    covered[rel] = set(line_list)
        return (proc.returncode == 0, duration, covered, output[-1200:])
    except subprocess.TimeoutExpired:
        duration = time.perf_counter() - start
        return (False, duration, {}, f"Baseline suite timed out after {timeout:.1f}s.")


def _copy_project_to_sandbox(src_root: Path, dst_root: Path) -> None:
    def _ignore(directory: str, names: list[str]) -> set[str]:
        ignored: set[str] = set()
        for n in names:
            if n in IGNORE_DIRS or n.endswith((".pyc", ".pyo", ".bak")):
                ignored.add(n)
        return ignored

    shutil.copytree(src_root, dst_root, ignore=_ignore, dirs_exist_ok=True)


def _compute_common_root(target: Path, tests: Path) -> Path:
    target_dir = target if target.is_dir() else target.parent
    tests_dir = tests if tests.is_dir() else tests.parent
    common = Path(os.path.commonpath([str(target_dir.resolve()), str(tests_dir.resolve())]))
    return common


def execute_mutation_suite(
    target_path: str | Path,
    tests_path: str | Path,
    workers: int | None = None,
    timeout: float | None = None,
    coverage_filter: bool = True,
    progress_cb: Callable[[str], None] | None = None,
) -> MutationRunSummary:
    """Run full isolated mutation testing across one or more target Python files."""
    abs_target = Path(target_path).resolve()
    abs_tests = Path(tests_path).resolve()
    target_files = collect_python_files(abs_target)
    if not target_files:
        raise FileNotFoundError(f"No Python target files found at {target_path}")
    if not abs_tests.exists():
        raise FileNotFoundError(f"Tests path not found: {tests_path}")

    common_root = _compute_common_root(abs_target, abs_tests)
    max_workers = workers if workers and workers > 0 else min(4, max(1, os.cpu_count() or 2))

    overall_start = time.perf_counter()

    with tempfile.TemporaryDirectory(prefix="faultforge_run_") as tmp_dir:
        tmp_base = Path(tmp_dir)
        baseline_sandbox = tmp_base / "baseline"
        _copy_project_to_sandbox(common_root, baseline_sandbox)

        rel_tests = abs_tests.relative_to(common_root)
        sandbox_tests = baseline_sandbox / rel_tests
        sandbox_targets = [baseline_sandbox / f.relative_to(common_root) for f in target_files]
        extra_paths = _collect_extra_pythonpaths(baseline_sandbox, sandbox_targets, sandbox_tests)

        if progress_cb:
            progress_cb(f"Running baseline tests & coverage tracer across {len(target_files)} file(s)...")

        baseline_passed, baseline_dur, covered_lines_map, baseline_out = run_baseline_with_coverage(
            baseline_sandbox,
            sandbox_tests,
            sandbox_targets,
            extra_paths,
            timeout=max(30.0, (timeout or 10.0) * 3),
        )

        # Compute executable lines & discover all AST targets
        exec_lines_map: dict[str, set[int]] = {}
        sources_by_rel: dict[str, str] = {}
        planned_mutants: list[tuple[str, MutationTarget]] = []

        for fpath in target_files:
            rel = str(fpath.relative_to(common_root)).replace("\\", "/")
            src_code = fpath.read_text(encoding="utf-8")
            sources_by_rel[rel] = src_code
            exec_lines_map[rel] = get_executable_lines(src_code, rel)
            for mtarget in discover_mutations(src_code):
                planned_mutants.append((rel, mtarget))

        total_exec_lines = sum(len(v) for v in exec_lines_map.values())
        total_cov_lines = sum(
            len(covered_lines_map.get(rel, set()) & exec_lines_map[rel])
            for rel in exec_lines_map
        )
        line_cov_pct = (total_cov_lines / total_exec_lines * 100.0) if total_exec_lines > 0 else 0.0

        if not baseline_passed:
            raise RuntimeError(
                "Baseline test suite failed on unmutated code. "
                "Fix failing tests before running mutation analysis:\n" + baseline_out
            )

        effective_timeout = timeout if timeout and timeout > 0 else max(5.0, baseline_dur * 6.0)
        if progress_cb:
            progress_cb(
                f"Baseline passed in {baseline_dur:.2f}s (Line Coverage: {line_cov_pct:.1f}%). "
                f"Discovered {len(planned_mutants)} mutants; running with {max_workers} worker(s)..."
            )

        if not planned_mutants:
            total_dur = time.perf_counter() - overall_start
            return MutationRunSummary(
                target=str(target_path),
                tests=str(tests_path),
                total_mutants=0,
                killed=0,
                timed_out=0,
                survived=0,
                no_coverage=0,
                errors=0,
                mutation_score=100.0,
                covered_mutation_score=100.0,
                line_coverage_pct=line_cov_pct,
                coverage_vs_mutation_gap=0.0,
                baseline_passed=True,
                baseline_duration_s=baseline_dur,
                total_duration_s=total_dur,
                mutants_per_sec=0.0,
                workers=max_workers,
                coverage_filter=coverage_filter,
                covered_lines_by_file={k: sorted(v) for k, v in covered_lines_map.items()},
                executable_lines_by_file={k: sorted(v) for k, v in exec_lines_map.items()},
            )

        # Pre-create one isolated sandbox per worker thread
        worker_sandboxes: list[Path] = []
        worker_lock_queue: list[int] = list(range(max_workers))
        queue_lock = threading.Lock()
        for wid in range(max_workers):
            ws = tmp_base / f"worker_{wid}"
            _copy_project_to_sandbox(common_root, ws)
            worker_sandboxes.append(ws)

        def _evaluate_one(seq_id: int, rel_file: str, mtarget: MutationTarget) -> MutantResult:
            cov_lines = covered_lines_map.get(rel_file, set())
            if coverage_filter and mtarget.line > 0 and mtarget.line not in cov_lines:
                return MutantResult(
                    id=seq_id,
                    file=rel_file,
                    line=mtarget.line,
                    col=mtarget.col,
                    function=mtarget.function,
                    category=mtarget.category,
                    name=mtarget.name,
                    original_code=mtarget.original_code,
                    mutated_code=mtarget.mutated_code,
                    status="NO_COVERAGE",
                    duration_ms=0.0,
                    pitfall_hint=mtarget.pitfall_hint,
                    reason=f"Line {mtarget.line} in '{mtarget.function}' was never executed by the test suite.",
                )

            with queue_lock:
                wid = worker_lock_queue.pop(0)
            ws = worker_sandboxes[wid]
            ws_target_file = ws / rel_file
            ws_tests = ws / rel_tests
            ws_extra = _collect_extra_pythonpaths(ws, [ws_target_file], ws_tests)
            orig_src = sources_by_rel[rel_file]

            t0 = time.perf_counter()
            try:
                mutated_src, _ = apply_mutation(orig_src, mtarget.index)
                ws_target_file.write_text(mutated_src, encoding="utf-8")
                outcome = run_tests_detailed(
                    ws_tests,
                    timeout=effective_timeout,
                    cwd=ws,
                    extra_pythonpath=ws_extra,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if outcome.timed_out:
                    status = "TIMEOUT"
                    reason = "Mutant caused infinite loop or hang; caught by execution timeout."
                elif outcome.failure_kind in (
                    "COLLECTION_ERROR",
                    "IMPORT_ERROR",
                    "SYNTAX_ERROR",
                    "NO_TESTS",
                    "INTERNAL_ERROR",
                ):
                    status = "ERROR"
                    reason = f"Invalid test failure ({outcome.failure_kind}): {outcome.output[-240:]}"
                elif not outcome.passed:
                    status = "KILLED"
                    reason = ""
                else:
                    status = "SURVIVED"
                    reason = mtarget.pitfall_hint
                return MutantResult(
                    id=seq_id,
                    file=rel_file,
                    line=mtarget.line,
                    col=mtarget.col,
                    function=mtarget.function,
                    category=mtarget.category,
                    name=mtarget.name,
                    original_code=mtarget.original_code,
                    mutated_code=mtarget.mutated_code,
                    status=status,
                    duration_ms=elapsed_ms,
                    pitfall_hint=mtarget.pitfall_hint,
                    reason=reason,
                    failure_summary=outcome.output[-600:] if status == "KILLED" else "",
                )
            except Exception as exc:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                return MutantResult(
                    id=seq_id,
                    file=rel_file,
                    line=mtarget.line,
                    col=mtarget.col,
                    function=mtarget.function,
                    category=mtarget.category,
                    name=mtarget.name,
                    original_code=mtarget.original_code,
                    mutated_code=mtarget.mutated_code,
                    status="ERROR",
                    duration_ms=elapsed_ms,
                    pitfall_hint=mtarget.pitfall_hint,
                    reason=f"Execution error: {exc}",
                )
            finally:
                ws_target_file.write_text(orig_src, encoding="utf-8")
                with queue_lock:
                    worker_lock_queue.append(wid)

        results: list[MutantResult] = []
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(_evaluate_one, idx + 1, rel_f, mt)
                for idx, (rel_f, mt) in enumerate(planned_mutants)
            ]
            for fut in as_completed(futures):
                results.append(fut.result())

        results.sort(key=lambda r: r.id)

    total_duration = time.perf_counter() - overall_start
    killed_n = sum(1 for r in results if r.status == "KILLED")
    timeout_n = sum(1 for r in results if r.status == "TIMEOUT")
    survived_n = sum(1 for r in results if r.status == "SURVIVED")
    nocov_n = sum(1 for r in results if r.status == "NO_COVERAGE")
    error_n = sum(1 for r in results if r.status == "ERROR")
    total_n = len(results)

    caught_n = killed_n + timeout_n
    mutation_score = (caught_n / total_n * 100.0) if total_n > 0 else 100.0
    covered_den = total_n - nocov_n
    covered_score = (caught_n / covered_den * 100.0) if covered_den > 0 else 0.0

    cat_breakdown: dict[str, dict[str, int]] = {}
    for r in results:
        bucket = cat_breakdown.setdefault(
            r.category,
            {"total": 0, "killed": 0, "timeout": 0, "survived": 0, "no_coverage": 0},
        )
        bucket["total"] += 1
        key = r.status.lower()
        if key in bucket:
            bucket[key] += 1

    return MutationRunSummary(
        target=str(target_path),
        tests=str(tests_path),
        total_mutants=total_n,
        killed=killed_n,
        timed_out=timeout_n,
        survived=survived_n,
        no_coverage=nocov_n,
        errors=error_n,
        mutation_score=mutation_score,
        covered_mutation_score=covered_score,
        line_coverage_pct=line_cov_pct,
        coverage_vs_mutation_gap=line_cov_pct - mutation_score,
        baseline_passed=True,
        baseline_duration_s=baseline_dur,
        total_duration_s=total_duration,
        mutants_per_sec=(total_n / total_duration) if total_duration > 0 else 0.0,
        workers=max_workers,
        coverage_filter=coverage_filter,
        covered_lines_by_file={k: sorted(v) for k, v in covered_lines_map.items()},
        executable_lines_by_file={k: sorted(v) for k, v in exec_lines_map.items()},
        category_breakdown=cat_breakdown,
        results=results,
    )


def _collect_extra_pythonpaths(root: Path, targets: list[Path], tests: Path) -> list[Path]:
    paths: list[Path] = [root]
    for p in targets:
        parent = p.parent
        if parent not in paths:
            paths.append(parent)
    tests_parent = tests if tests.is_dir() else tests.parent
    if tests_parent not in paths:
        paths.append(tests_parent)
    return paths
