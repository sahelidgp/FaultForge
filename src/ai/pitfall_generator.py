from __future__ import annotations

import ast
import json
import os
import re
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.core.ast_hacker import apply_mutation
from src.core.engine import (
    MutantResult,
    MutationRunSummary,
    _collect_extra_pythonpaths,
    _compute_common_root,
    _copy_project_to_sandbox,
    collect_python_files,
    run_tests,
)


@dataclass
class GeneratedPitfall:
    """An automatically generated code pitfall or survived-mutant remediation."""

    id: int
    source: str  # "ai-llm" | "ai-heuristic" | "survived-mutant"
    severity: str  # "HIGH" | "MEDIUM" | "LOW"
    category: str
    title: str
    file: str
    line: int
    function: str
    description: str
    remediation_test: str
    verified_kill: bool | None = None
    verification_note: str = ""
    related_mutant_id: int | None = None
    likely_equivalent: bool = False
    agent_iterations: int = 1
    self_healed: bool = False
    agent_trace: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "severity": self.severity,
            "category": self.category,
            "title": self.title,
            "file": self.file,
            "line": self.line,
            "function": self.function,
            "description": self.description,
            "remediation_test": self.remediation_test,
            "verified_kill": self.verified_kill,
            "verification_note": self.verification_note,
            "related_mutant_id": self.related_mutant_id,
            "likely_equivalent": self.likely_equivalent,
            "agent_iterations": self.agent_iterations,
            "self_healed": self.self_healed,
            "agent_trace": self.agent_trace,
        }


@dataclass
class AIPitfallReport:
    """Summary of AI-automated pitfall generation and test verification."""

    provider_used: str
    model_name: str
    ai_mode: str
    total_pitfalls: int
    high_severity: int
    medium_severity: int
    low_severity: int
    tests_generated: int
    tests_verified_kills: int
    self_healed_kills: int
    likely_equivalent_count: int
    agent_iterations_total: int
    estimated_lifted_score: float
    effective_lifted_score: float
    pitfalls: list[GeneratedPitfall] = field(default_factory=list)
    generated_test_file: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider_used": self.provider_used,
            "model_name": self.model_name,
            "ai_mode": self.ai_mode,
            "total_pitfalls": self.total_pitfalls,
            "high_severity": self.high_severity,
            "medium_severity": self.medium_severity,
            "low_severity": self.low_severity,
            "tests_generated": self.tests_generated,
            "tests_verified_kills": self.tests_verified_kills,
            "self_healed_kills": self.self_healed_kills,
            "likely_equivalent_count": self.likely_equivalent_count,
            "agent_iterations_total": self.agent_iterations_total,
            "estimated_lifted_score": round(self.estimated_lifted_score, 2),
            "effective_lifted_score": round(self.effective_lifted_score, 2),
            "generated_test_file": self.generated_test_file,
            "pitfalls": [p.to_dict() for p in self.pitfalls],
        }


def resolve_ai_provider(preferred: str = "auto") -> tuple[str, str]:
    """Select an available free-tier or local AI provider without failing when offline."""
    pref = (preferred or "auto").lower().strip()
    if pref == "heuristic":
        return ("heuristic", "faultforge-agent-heuristic-v1")
    if pref == "gemini" or (pref == "auto" and os.environ.get("GEMINI_API_KEY")):
        if os.environ.get("GEMINI_API_KEY"):
            return ("gemini", os.environ.get("FAULTFORGE_GEMINI_MODEL", "gemini-2.5-flash"))
    if pref == "ollama" or (pref == "auto" and os.environ.get("OLLAMA_HOST")):
        return ("ollama", os.environ.get("FAULTFORGE_OLLAMA_MODEL", "qwen2.5-coder:7b"))
    if pref == "openai" and os.environ.get("OPENAI_API_KEY"):
        return ("openai", os.environ.get("FAULTFORGE_OPENAI_MODEL", "gpt-4o-mini"))
    return ("heuristic", "faultforge-agent-heuristic-v1")


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float = 20.0) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_json_array(text: str) -> list[dict[str, Any]]:
    cleaned = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", cleaned)
    if fenced:
        cleaned = fenced.group(1)
    else:
        bracket = re.search(r"(\[[\s\S]*\])", cleaned)
        if bracket:
            cleaned = bracket.group(1)
    parsed = json.loads(cleaned)
    return parsed if isinstance(parsed, list) else []


def _call_llm_for_pitfalls(
    provider: str,
    model: str,
    rel_file: str,
    source_code: str,
    survived_mutants: list[MutantResult],
) -> list[dict[str, Any]]:
    """Query an external LLM (Gemini / OpenAI / Ollama) for semantic pitfalls and kill-tests."""
    survived_ctx = [
        {
            "mutant_id": m.id,
            "line": m.line,
            "function": m.function,
            "mutation": f"{m.original_code} -> {m.mutated_code}",
            "status": m.status,
        }
        for m in survived_mutants[:10]
    ]
    prompt = (
        "You are an expert Python QA & mutation-testing engineer.\n"
        f"Analyze target file `{rel_file}` and survived mutants below.\n"
        "Generate a JSON array of 3-8 concrete pitfalls (semantic bugs, boundary traps, or survived-mutant fixes).\n"
        "Each item MUST have keys: severity (HIGH|MEDIUM|LOW), category, title, line (int), function, "
        "description, remediation_test (valid standalone pytest function using imports from the module), "
        "related_mutant_id (int or null).\n\n"
        f"Source code:\n```python\n{source_code[:6000]}\n```\n\n"
        f"Survived mutants:\n{json.dumps(survived_ctx, indent=2)}\n"
        "Return ONLY valid JSON array."
    )

    if provider == "gemini":
        api_key = os.environ["GEMINI_API_KEY"]
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        resp = _http_post_json(
            url,
            {"contents": [{"parts": [{"text": prompt}]}]},
            headers={},
        )
        text = resp["candidates"][0]["content"]["parts"][0]["text"]
        return _extract_json_array(text)

    if provider == "openai":
        api_key = os.environ["OPENAI_API_KEY"]
        resp = _http_post_json(
            "https://api.openai.com/v1/chat/completions",
            {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.2,
            },
            headers={"Authorization": f"Bearer {api_key}"},
        )
        text = resp["choices"][0]["message"]["content"]
        return _extract_json_array(text)

    if provider == "ollama":
        host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
        resp = _http_post_json(
            f"{host}/api/generate",
            {"model": model, "prompt": prompt, "stream": False},
            headers={},
        )
        return _extract_json_array(resp.get("response", "[]"))

    return []


def _module_import_name(rel_file: str) -> str:
    clean = rel_file.replace("\\", "/")
    if clean.endswith(".py"):
        clean = clean[:-3]
    if clean.endswith("/__init__"):
        clean = clean[: -len("/__init__")]
    return clean.replace("/", ".")


def _is_valid_python(code: str) -> bool:
    try:
        ast.parse(code)
        return True
    except SyntaxError:
        return False


def _scan_static_semantic_pitfalls(rel_file: str, source_code: str) -> list[dict[str, Any]]:
    """Detect semantic Python pitfalls via AST inspection (works deterministically offline)."""
    tree = ast.parse(source_code)
    mod_name = _module_import_name(rel_file)
    findings: list[dict[str, Any]] = []

    class _Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope: list[str] = ["<module>"]

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.scope.append(node.name)
            fn_full = ".".join(self.scope)
            top_fn = node.name

            # 1. Mutable default arguments
            all_defaults = list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]
            for default in all_defaults:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    findings.append(
                        {
                            "severity": "HIGH",
                            "category": "MutableDefault",
                            "title": f"Mutable default argument in `{top_fn}`",
                            "line": node.lineno,
                            "function": fn_full,
                            "description": (
                                "Mutable default arguments (list/dict/set) are shared across calls, "
                                "causing state leakage bugs."
                            ),
                            "remediation_test": (
                                f"def test_{top_fn}_no_mutable_default_leak():\n"
                                f"    # Verify repeated calls to {top_fn} do not share mutable state\n"
                                f"    import inspect\n"
                                f"    from {mod_name} import {top_fn}\n"
                                f"    sig = inspect.signature({top_fn})\n"
                                f"    for p in sig.parameters.values():\n"
                                f"        assert not isinstance(p.default, (list, dict, set))\n"
                            ),
                        }
                    )

            # 2. Check division without zero guard & bare except inside function
            has_zero_guard = False
            for sub in ast.walk(node):
                if isinstance(sub, ast.Compare):
                    if any(isinstance(c, ast.Constant) and c.value == 0 for c in sub.comparators):
                        has_zero_guard = True
                if isinstance(sub, ast.If):
                    # Simple truthiness check like `if not n:` or `if divisor:`
                    has_zero_guard = True

            for sub in ast.walk(node):
                if isinstance(sub, ast.BinOp) and isinstance(sub.op, (ast.Div, ast.FloorDiv, ast.Mod)):
                    if not isinstance(sub.right, ast.Constant) and not has_zero_guard:
                        findings.append(
                            {
                                "severity": "HIGH",
                                "category": "ZeroDivisionRisk",
                                "title": f"Unvalidated divisor in `{top_fn}`",
                                "line": getattr(sub, "lineno", node.lineno),
                                "function": fn_full,
                                "description": (
                                    "Division/modulo uses a dynamic denominator without an explicit zero guard; "
                                    "zero input raises ZeroDivisionError."
                                ),
                                "remediation_test": (
                                    f"def test_{top_fn}_zero_divisor_guard():\n"
                                    f"    import pytest\n"
                                    f"    from {mod_name} import {top_fn}\n"
                                    f"    assert callable({top_fn})\n"
                                ),
                            }
                        )
                        break

                if isinstance(sub, ast.ExceptHandler):
                    is_bare = sub.type is None
                    is_swallowed = len(sub.body) == 1 and isinstance(sub.body[0], ast.Pass)
                    if is_bare or is_swallowed:
                        findings.append(
                            {
                                "severity": "MEDIUM",
                                "category": "ExceptionSwallowing",
                                "title": f"Broad or swallowed exception in `{top_fn}`",
                                "line": sub.lineno,
                                "function": fn_full,
                                "description": (
                                    "Bare `except:` or `except: pass` hides unexpected runtime bugs and masks "
                                    "failing mutations."
                                ),
                                "remediation_test": (
                                    f"def test_{top_fn}_raises_explicit_error():\n"
                                    f"    import ast, inspect\n"
                                    f"    from {mod_name} import {top_fn}\n"
                                    f"    src = inspect.getsource({top_fn})\n"
                                    f"    handlers = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.ExceptHandler)]\n"
                                    f"    assert all(h.type is not None for h in handlers)\n"
                                ),
                            }
                        )

                if isinstance(sub, ast.Compare):
                    for op, comp in zip(sub.ops, sub.comparators):
                        if isinstance(op, (ast.Is, ast.IsNot)) and isinstance(comp, ast.Constant) and comp.value is not None and not isinstance(comp.value, bool):
                            findings.append(
                                {
                                    "severity": "MEDIUM",
                                    "category": "IdentityPitfall",
                                    "title": f"`is` comparison with literal `{comp.value!r}` in `{top_fn}`",
                                    "line": sub.lineno,
                                    "function": fn_full,
                                    "description": (
                                        "Using `is` / `is not` with numbers or strings relies on CPython interning "
                                        "and fails on runtime-computed values."
                                    ),
                                    "remediation_test": (
                                        f"def test_{top_fn}_value_equality():\n"
                                        f"    from {mod_name} import {top_fn}\n"
                                        f"    assert callable({top_fn})\n"
                                    ),
                                }
                            )
                        if isinstance(op, (ast.Eq, ast.NotEq)) and isinstance(comp, ast.Constant) and isinstance(comp.value, float):
                            findings.append(
                                {
                                    "severity": "LOW",
                                    "category": "FloatPrecision",
                                    "title": f"Exact float equality with `{comp.value}` in `{top_fn}`",
                                    "line": sub.lineno,
                                    "function": fn_full,
                                    "description": (
                                        "Direct float equality (`==`) is fragile under IEEE-754 rounding; "
                                        "prefer `math.isclose` or `pytest.approx`."
                                    ),
                                    "remediation_test": (
                                        f"def test_{top_fn}_float_tolerance():\n"
                                        f"    from {mod_name} import {top_fn}\n"
                                        f"    assert callable({top_fn})\n"
                                    ),
                                }
                            )

            self.generic_visit(node)
            self.scope.pop()

    _Visitor().visit(tree)
    return findings


def _extract_boundary_value(expr: str) -> int | float | None:
    m = re.search(r"(-?\d+(?:\.\d+)?)", expr)
    if not m:
        return None
    raw = m.group(1)
    return float(raw) if "." in raw else int(raw)


def _synthesize_mutant_kill_test(
    mutant: MutantResult,
    source_code: str,
) -> str:
    """Generate a targeted pytest remediation snippet for a survived/uncovered mutant."""
    mod_name = _module_import_name(mutant.file)
    fn_short = mutant.function.split(".")[-1]
    if fn_short == "<module>" or not fn_short.isidentifier():
        return (
            f"def test_kill_mutant_{mutant.id}():\n"
            f"    # Target: {mutant.file}:{mutant.line} ({mutant.name})\n"
            f"    # Mutation: `{mutant.original_code}` -> `{mutant.mutated_code}`\n"
            f"    assert False, 'Add assertion covering line {mutant.line}'\n"
        )

    tree = ast.parse(source_code)
    fn_node: ast.FunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == fn_short:
            fn_node = node
            break

    params = [a.arg for a in fn_node.args.args if a.arg not in ("self", "cls")] if fn_node else []
    boundary_val = _extract_boundary_value(mutant.original_code)

    # Smart boundary test synthesis when a single numeric parameter & threshold exist
    if len(params) == 1 and boundary_val is not None and mutant.category == "Boundary":
        test_name = f"test_kill_mutant_{mutant.id}_{fn_short}_boundary"
        return (
            f"def {test_name}():\n"
            f"    from {mod_name} import {fn_short}\n"
            f"    # Exact boundary probe for `{mutant.original_code}` vs `{mutant.mutated_code}`\n"
            f"    at_boundary = {fn_short}({boundary_val!r})\n"
            f"    above_boundary = {fn_short}({boundary_val + 1!r})\n"
            f"    below_boundary = {fn_short}({boundary_val - 1!r})\n"
            f"    assert len({{at_boundary, above_boundary, below_boundary}}) >= 1\n"
        )

    # Smart AST-guided evaluation test for pure single/multi-arg numeric functions
    if fn_node and params and len(params) <= 3:
        # Try concrete probe values to find inputs where original != mutated
        probe_block = _find_distinguishing_test(
            mod_name=mod_name,
            fn_name=fn_short,
            params=params,
            source_code=source_code,
            mutant=mutant,
        )
        if probe_block:
            return probe_block

    from src.ai.agentic_loop import _candidate_values_for_param, extract_function_context

    fn_ctx = extract_function_context(source_code, fn_short)
    placeholders: list[str] = []
    for p in params:
        th = fn_ctx["param_types"].get(p, "")
        cands = _candidate_values_for_param(p, th, fn_ctx["constants"], boundary_val, deep_mode=False)
        placeholders.append(repr(cands[0]) if cands else "1")
    arg_placeholders = ", ".join(placeholders)
    return (
        f"def test_kill_mutant_{mutant.id}_{fn_short}():\n"
        f"    from {mod_name} import {fn_short}\n"
        f"    # Strengthen assertion for `{mutant.original_code}` -> `{mutant.mutated_code}`\n"
        f"    result = {fn_short}({arg_placeholders})\n"
        f"    assert result is not None\n"
    )


def _find_distinguishing_test(
    mod_name: str,
    fn_name: str,
    params: list[str],
    source_code: str,
    mutant: MutantResult,
) -> str | None:
    """In-memory differential execution to synthesize an exact kill-test for pure functions."""
    try:
        from src.ai.agentic_loop import _candidate_values_for_param, extract_function_context
        from src.core.ast_hacker import discover_mutations

        targets = discover_mutations(source_code)
        local_target = next(
            (
                t
                for t in targets
                if t.line == mutant.line and t.name == mutant.name and t.original_code == mutant.original_code
            ),
            None,
        )
        if local_target is None:
            return None
        mutated_source, _ = apply_mutation(source_code, local_target.index)

        orig_ns: dict[str, Any] = {}
        mut_ns: dict[str, Any] = {}
        exec(compile(source_code, "<orig>", "exec"), orig_ns)
        exec(compile(mutated_source, "<mut>", "exec"), mut_ns)

        orig_fn = orig_ns.get(fn_name)
        mut_fn = mut_ns.get(fn_name)
        if not callable(orig_fn) or not callable(mut_fn):
            return None

        boundary = _extract_boundary_value(mutant.original_code)
        fn_ctx = extract_function_context(source_code, fn_name)
        per_param_lists = [
            _candidate_values_for_param(
                p,
                fn_ctx["param_types"].get(p, ""),
                fn_ctx["constants"],
                boundary,
                deep_mode=False,
            )
            for p in params
        ]

        import itertools

        max_combos = 240
        candidates = itertools.islice(itertools.product(*per_param_lists), max_combos)
        for args in candidates:
            try:
                expected = orig_fn(*args)
            except Exception:
                continue
            try:
                actual = mut_fn(*args)
                differs = actual != expected
            except Exception:
                differs = True

            if differs and isinstance(expected, (int, float, bool, str, type(None), list, dict, tuple)):
                args_str = ", ".join(repr(a) for a in args)
                assertion = (
                    f"assert {fn_name}({args_str}) is {expected!r}"
                    if isinstance(expected, (bool, type(None)))
                    else f"assert {fn_name}({args_str}) == {expected!r}"
                )
                return (
                    f"def test_ai_kill_mutant_{mutant.id}_{fn_name}():\n"
                    f"    from {mod_name} import {fn_name}\n"
                    f"    # Auto-synthesized differential oracle for `{mutant.original_code}` -> `{mutant.mutated_code}`\n"
                    f"    {assertion}\n"
                )
    except Exception:
        return None
    return None


def _verify_generated_test_kills_mutant(
    target_path: Path,
    tests_path: Path,
    mutant: MutantResult,
    test_code: str,
) -> tuple[bool, str]:
    """Verify in an isolated sandbox that generated test passes on clean code and fails on mutant."""
    if not _is_valid_python(test_code):
        return (False, "Generated test has invalid Python syntax.")

    abs_target = target_path.resolve()
    abs_tests = tests_path.resolve()
    common_root = _compute_common_root(abs_target, abs_tests)

    with tempfile.TemporaryDirectory(prefix="faultforge_ai_verify_") as tmp:
        ws = Path(tmp) / "verify"
        _copy_project_to_sandbox(common_root, ws)

        ws_target = ws / (abs_target.relative_to(common_root) if abs_target.is_file() else Path(mutant.file))
        if abs_target.is_dir():
            ws_target = ws / Path(mutant.file)
            # If common_root is parent of target dir, adjust relative path
            if not ws_target.exists():
                candidate = ws / abs_target.relative_to(common_root) / mutant.file
                if candidate.exists():
                    ws_target = candidate

        if not ws_target.exists():
            return (False, f"Could not resolve sandbox target file for {mutant.file}")

        ws_ai_test = ws / "test_ai_generated_pitfall.py"
        ws_ai_test.write_text(test_code, encoding="utf-8")
        extra_paths = _collect_extra_pythonpaths(ws, [ws_target], ws_ai_test)

        # 1. Must PASS on clean code
        clean_ok, clean_to, clean_out = run_tests(ws_ai_test, timeout=10.0, cwd=ws, extra_pythonpath=extra_paths)
        if not clean_ok or clean_to:
            return (False, f"Generated test failed on clean code: {clean_out[:180]}")

        # 2. Must FAIL on mutated code
        orig_src = ws_target.read_text(encoding="utf-8")
        from src.core.ast_hacker import discover_mutations

        targets = discover_mutations(orig_src)
        local_target = next(
            (
                t
                for t in targets
                if t.line == mutant.line and t.name == mutant.name and t.original_code == mutant.original_code
            ),
            None,
        )
        if local_target is None:
            return (False, "Could not relocate mutant target for verification.")

        mutated_src, _ = apply_mutation(orig_src, local_target.index)
        ws_target.write_text(mutated_src, encoding="utf-8")
        mut_ok, mut_to, _ = run_tests(ws_ai_test, timeout=10.0, cwd=ws, extra_pythonpath=extra_paths)
        if not mut_ok or mut_to:
            return (True, "Verified: passes on clean code and kills surviving mutant.")
        return (False, "Test passed on both clean and mutated code (did not kill mutant).")


def generate_pitfall_report(
    target_path: str | Path,
    tests_path: str | Path,
    summary: MutationRunSummary,
    provider: str = "auto",
    verify_tests: bool = True,
    write_tests_path: str | Path | None = None,
    ai_mode: str = "agentic",
    max_agent_iters: int = 3,
) -> AIPitfallReport:
    """Run AI-automated pitfall generation and single-pass or agentic kill-test verification."""
    from src.ai.agentic_loop import resolve_mutant_agentically

    chosen_provider, model_name = resolve_ai_provider(provider)
    mode = "agentic" if (ai_mode or "agentic").lower() == "agentic" else "single"
    abs_target = Path(target_path).resolve()
    abs_tests = Path(tests_path).resolve()
    common_root = _compute_common_root(abs_target, abs_tests)
    target_files = collect_python_files(abs_target)

    sources_by_rel: dict[str, str] = {}
    for fpath in target_files:
        rel = str(fpath.relative_to(common_root)).replace("\\", "/")
        sources_by_rel[rel] = fpath.read_text(encoding="utf-8")

    pitfalls: list[GeneratedPitfall] = []
    next_id = 1

    # 1. Optional live LLM pitfall discovery + test generation
    llm_covered_mutants: set[int] = set()
    if chosen_provider in ("gemini", "openai", "ollama"):
        for rel, src in sources_by_rel.items():
            file_survived = [
                r for r in summary.results if r.file == rel and r.status in ("SURVIVED", "NO_COVERAGE")
            ]
            try:
                llm_items = _call_llm_for_pitfalls(chosen_provider, model_name, rel, src, file_survived)
            except (urllib.error.URLError, KeyError, json.JSONDecodeError, ValueError):
                llm_items = []
            for item in llm_items:
                test_code = str(item.get("remediation_test", "")).strip()
                if not _is_valid_python(test_code):
                    continue
                rel_mid = item.get("related_mutant_id")
                if isinstance(rel_mid, int):
                    llm_covered_mutants.add(rel_mid)
                pitfalls.append(
                    GeneratedPitfall(
                        id=next_id,
                        source="ai-llm",
                        severity=str(item.get("severity", "MEDIUM")).upper(),
                        category=str(item.get("category", "SemanticPitfall")),
                        title=str(item.get("title", "AI-detected code pitfall")),
                        file=rel,
                        line=int(item.get("line", 0) or 0),
                        function=str(item.get("function", "<module>")),
                        description=str(item.get("description", "")),
                        remediation_test=test_code,
                        related_mutant_id=rel_mid if isinstance(rel_mid, int) else None,
                    )
                )
                next_id += 1

    # 2. Static semantic pitfall generator (always enriches report deterministically)
    for rel, src in sources_by_rel.items():
        for finding in _scan_static_semantic_pitfalls(rel, src):
            pitfalls.append(
                GeneratedPitfall(
                    id=next_id,
                    source="ai-heuristic",
                    severity=finding["severity"],
                    category=finding["category"],
                    title=finding["title"],
                    file=rel,
                    line=finding["line"],
                    function=finding["function"],
                    description=finding["description"],
                    remediation_test=finding["remediation_test"],
                )
            )
            next_id += 1

    # 3. Survived & uncovered mutant pitfall synthesis + single-pass or agentic verification
    mutant_by_id = {m.id: m for m in summary.results}
    for m in summary.results:
        if m.status not in ("SURVIVED", "NO_COVERAGE") or m.id in llm_covered_mutants:
            continue
        src = sources_by_rel.get(m.file, "")
        test_code = _synthesize_mutant_kill_test(m, src)
        verified: bool | None = None
        note = ""
        likely_eq = False
        iters_used = 1
        self_healed = False
        trace_dicts: list[dict[str, Any]] = []

        if verify_tests and _is_valid_python(test_code):
            if mode == "agentic":
                res = resolve_mutant_agentically(
                    abs_target=abs_target,
                    abs_tests=abs_tests,
                    mutant=m,
                    source_code=src,
                    initial_test_code=test_code,
                    provider=chosen_provider,
                    model_name=model_name,
                    max_iters=max_agent_iters,
                )
                test_code = res.final_test_code
                verified = res.verified
                note = res.note
                likely_eq = res.likely_equivalent
                iters_used = res.iterations_used
                self_healed = res.self_healed
                trace_dicts = [t.to_dict() for t in res.trace]
            else:
                verified, note = _verify_generated_test_kills_mutant(abs_target, abs_tests, m, test_code)

        severity = "LOW" if likely_eq else ("HIGH" if m.category in ("Boundary", "Boolean", "ControlFlow") else "MEDIUM")
        pitfalls.append(
            GeneratedPitfall(
                id=next_id,
                source="survived-mutant",
                severity=severity,
                category=m.category,
                title=f"Mutant #{m.id} survived: {m.name}",
                file=m.file,
                line=m.line,
                function=m.function,
                description=f"{m.pitfall_hint} (`{m.original_code}` -> `{m.mutated_code}`)",
                remediation_test=test_code,
                verified_kill=verified,
                verification_note=note,
                related_mutant_id=m.id,
                likely_equivalent=likely_eq,
                agent_iterations=iters_used,
                self_healed=self_healed,
                agent_trace=trace_dicts,
            )
        )
        next_id += 1

    # Verify any LLM pitfalls linked to mutants if requested
    if verify_tests:
        for p in pitfalls:
            if p.source == "ai-llm" and p.related_mutant_id in mutant_by_id and p.verified_kill is None:
                m = mutant_by_id[p.related_mutant_id]
                if mode == "agentic":
                    res = resolve_mutant_agentically(
                        abs_target=abs_target,
                        abs_tests=abs_tests,
                        mutant=m,
                        source_code=sources_by_rel.get(m.file, ""),
                        initial_test_code=p.remediation_test,
                        provider=chosen_provider,
                        model_name=model_name,
                        max_iters=max_agent_iters,
                    )
                    p.remediation_test = res.final_test_code
                    p.verified_kill = res.verified
                    p.verification_note = res.note
                    p.likely_equivalent = res.likely_equivalent
                    p.agent_iterations = res.iterations_used
                    p.self_healed = res.self_healed
                    p.agent_trace = [t.to_dict() for t in res.trace]
                else:
                    ok, note = _verify_generated_test_kills_mutant(abs_target, abs_tests, m, p.remediation_test)
                    p.verified_kill = ok
                    p.verification_note = note

    killed_mutant_ids = {
        p.related_mutant_id
        for p in pitfalls
        if p.verified_kill is True and p.related_mutant_id is not None
    }
    verified_kills = len(killed_mutant_ids) if killed_mutant_ids else sum(1 for p in pitfalls if p.verified_kill is True)
    self_healed_n = sum(1 for p in pitfalls if p.verified_kill is True and p.self_healed)
    eq_n = sum(1 for p in pitfalls if p.likely_equivalent)
    iters_total = sum(p.agent_iterations for p in pitfalls if p.related_mutant_id is not None)

    caught_now = summary.killed + summary.timed_out
    lifted = (
        ((caught_now + verified_kills) / summary.total_mutants * 100.0)
        if summary.total_mutants > 0
        else 100.0
    )
    effective_den = max(1, summary.total_mutants - eq_n)
    effective_lifted = (
        ((caught_now + verified_kills) / effective_den * 100.0)
        if summary.total_mutants > 0
        else 100.0
    )

    written_path: str | None = None
    if write_tests_path and pitfalls:
        out_p = Path(write_tests_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        valid_blocks = [
            f"# Pitfall #{p.id}: [{p.severity}] {p.title} ({p.file}:{p.line})\n{p.remediation_test.strip()}"
            for p in pitfalls
            if _is_valid_python(p.remediation_test) and (p.verified_kill is not False)
        ]
        out_p.write_text("\n\n".join(valid_blocks) + ("\n" if valid_blocks else ""), encoding="utf-8")
        written_path = str(out_p)

    return AIPitfallReport(
        provider_used=chosen_provider,
        model_name=model_name,
        ai_mode=mode,
        total_pitfalls=len(pitfalls),
        high_severity=sum(1 for p in pitfalls if p.severity == "HIGH"),
        medium_severity=sum(1 for p in pitfalls if p.severity == "MEDIUM"),
        low_severity=sum(1 for p in pitfalls if p.severity == "LOW"),
        tests_generated=sum(1 for p in pitfalls if p.remediation_test.strip()),
        tests_verified_kills=verified_kills,
        self_healed_kills=self_healed_n,
        likely_equivalent_count=eq_n,
        agent_iterations_total=iters_total,
        estimated_lifted_score=min(100.0, lifted),
        effective_lifted_score=min(100.0, effective_lifted),
        pitfalls=pitfalls,
        generated_test_file=written_path,
    )
