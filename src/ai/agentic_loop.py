from __future__ import annotations

import ast
import itertools
import os
import re
import tempfile
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.core.ast_hacker import apply_mutation, discover_mutations
from src.core.engine import (
    MutantResult,
    _collect_extra_pythonpaths,
    _compute_common_root,
    _copy_project_to_sandbox,
    run_tests,
)


@dataclass
class AgentTraceStep:
    """Single Plan -> Act -> Observe step recorded by the agentic loop."""

    iteration: int
    strategy: str
    observation: str
    outcome: str  # KILLED | CLEAN_FAIL | SURVIVED_BOTH | NO_CANDIDATE | LIKELY_EQUIVALENT

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": self.iteration,
            "strategy": self.strategy,
            "observation": self.observation,
            "outcome": self.outcome,
        }


@dataclass
class AgenticResolution:
    """Final resolution for a single survived/uncovered mutant after agentic iterations."""

    mutant_id: int
    verified: bool
    likely_equivalent: bool
    iterations_used: int
    self_healed: bool
    final_test_code: str
    note: str
    trace: list[AgentTraceStep] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "verified": self.verified,
            "likely_equivalent": self.likely_equivalent,
            "iterations_used": self.iterations_used,
            "self_healed": self.self_healed,
            "final_test_code": self.final_test_code,
            "note": self.note,
            "trace": [t.to_dict() for t in self.trace],
        }


def _module_import_name(rel_file: str) -> str:
    clean = rel_file.replace("\\", "/")
    if clean.endswith(".py"):
        clean = clean[:-3]
    if clean.endswith("/__init__"):
        clean = clean[: -len("/__init__")]
    return clean.replace("/", ".")


def _annotation_name(ann: ast.AST | None) -> str:
    if ann is None:
        return ""
    try:
        return ast.unparse(ann).lower()
    except Exception:
        return ""


def extract_function_context(source_code: str, fn_short: str) -> dict[str, Any]:
    """Tool 1: Inspect enclosing function AST for parameter types and exact branch constants."""
    tree = ast.parse(source_code)
    fn_node: ast.FunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == fn_short:
            fn_node = node
            break

    if fn_node is None:
        return {"found": False, "params": [], "param_types": {}, "constants": []}

    params: list[str] = []
    param_types: dict[str, str] = {}
    for arg in fn_node.args.args:
        if arg.arg in ("self", "cls"):
            continue
        params.append(arg.arg)
        param_types[arg.arg] = _annotation_name(arg.annotation)

    constants: list[Any] = []
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Constant):
            val = sub.value
            if isinstance(val, bool):
                constants.extend([True, False])
            elif isinstance(val, int):
                constants.extend([val, val - 1, val + 1])
            elif isinstance(val, float):
                constants.extend([val, round(val - 1.0, 4), round(val + 1.0, 4), round(val - 0.01, 4), round(val + 0.01, 4)])
            elif isinstance(val, str) and len(val) <= 32:
                constants.append(val)
        elif isinstance(sub, ast.UnaryOp) and isinstance(sub.op, ast.USub) and isinstance(sub.operand, ast.Constant):
            v = sub.operand.value
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                constants.append(-v)

    # Deduplicate preserving order
    deduped: list[Any] = []
    seen: set[tuple[type, Any]] = set()
    for item in constants:
        key = (type(item), item)
        if key not in seen:
            seen.add(key)
            deduped.append(item)

    return {
        "found": True,
        "params": params,
        "param_types": param_types,
        "constants": deduped,
        "source_segment": ast.get_source_segment(source_code, fn_node) or "",
    }


def _candidate_values_for_param(
    param_name: str,
    type_hint: str,
    mined_constants: list[Any],
    boundary_val: int | float | None,
    deep_mode: bool = False,
) -> list[Any]:
    """Build targeted candidate values for a parameter using AST type hints & mined constants."""
    if "bool" in type_hint or param_name.startswith(("is_", "has_", "allow_", "bonus", "express", "country_")):
        return [False, True]
    if "list" in type_hint or param_name in ("totals", "items", "values", "nums", "history"):
        base_lists: list[Any] = [[], [0.0], [1.0, 1.0, 2.0], [10.0, 20.0]]
        if deep_mode:
            base_lists.extend([[1.0], [-5.0, 5.0], [10.0, 20.0, 30.0]])
        return base_lists
    if "str" in type_hint or param_name in ("name", "text", "mode", "code", "status"):
        strs = [c for c in mined_constants if isinstance(c, str)]
        return strs[:4] + ["", "test"]

    nums = [c for c in mined_constants if isinstance(c, (int, float)) and not isinstance(c, bool)]
    ordered: list[Any] = []
    if boundary_val is not None:
        ordered.extend([boundary_val, boundary_val - 1, boundary_val + 1])
        if isinstance(boundary_val, float):
            ordered.extend([round(boundary_val - 0.01, 4), round(boundary_val + 0.01, 4)])
    ordered.extend(nums)
    ordered.extend([0, 1, -1, 2, 10])
    if deep_mode:
        ordered.extend([0.0, 0.5, -5, 50, 1000])

    # Narrow int params to ints when annotated as int
    is_int_only = type_hint == "int" or param_name in ("quantity", "count", "items_count", "failed_attempts", "balance", "earned", "age")
    result: list[Any] = []
    seen: set[tuple[type, Any]] = set()
    for v in ordered:
        if is_int_only and isinstance(v, float):
            if v.is_integer():
                v = int(v)
            else:
                continue
        k = (type(v), v)
        if k not in seen:
            seen.add(k)
            result.append(v)
    return result[: (14 if deep_mode else 9)]


def _extract_boundary_value(expr: str) -> int | float | None:
    m = re.search(r"(-?\d+(?:\.\d+)?)", expr)
    if not m:
        return None
    raw = m.group(1)
    return float(raw) if "." in raw else int(raw)


def _differential_probe_search(
    source_code: str,
    mutant: MutantResult,
    fn_ctx: dict[str, Any],
    mod_name: str,
    fn_name: str,
    deep_mode: bool = False,
) -> tuple[str | None, int]:
    """Tool 2: Run differential execution across mined domain inputs to find a distinguishing assertion."""
    params = fn_ctx["params"]
    if not params or len(params) > 4:
        return (None, 0)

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
        return (None, 0)

    mutated_source, _ = apply_mutation(source_code, local_target.index)
    orig_ns: dict[str, Any] = {}
    mut_ns: dict[str, Any] = {}
    try:
        exec(compile(source_code, "<orig>", "exec"), orig_ns)
        exec(compile(mutated_source, "<mut>", "exec"), mut_ns)
    except Exception:
        return (None, 0)

    orig_fn = orig_ns.get(fn_name)
    mut_fn = mut_ns.get(fn_name)
    if not callable(orig_fn) or not callable(mut_fn):
        return (None, 0)

    boundary_val = _extract_boundary_value(mutant.original_code)
    per_param_lists = [
        _candidate_values_for_param(
            p,
            fn_ctx["param_types"].get(p, ""),
            fn_ctx["constants"],
            boundary_val,
            deep_mode=deep_mode,
        )
        for p in params
    ]

    max_probes = 1200 if deep_mode else 400
    probes_run = 0
    for args in itertools.islice(itertools.product(*per_param_lists), max_probes):
        probes_run += 1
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
            code = (
                f"def test_agent_kill_mutant_{mutant.id}_{fn_name}():\n"
                f"    from {mod_name} import {fn_name}\n"
                f"    # Agent-verified oracle for `{mutant.original_code}` -> `{mutant.mutated_code}`\n"
                f"    {assertion}\n"
            )
            return (code, probes_run)

    return (None, probes_run)


def _sandbox_verify_with_observation(
    abs_target: Path,
    abs_tests: Path,
    mutant: MutantResult,
    test_code: str,
) -> tuple[str, str]:
    """Tool 3: Execute test_code in sandbox against clean and mutated code, returning (status, observation)."""
    try:
        ast.parse(test_code)
    except SyntaxError as exc:
        return ("CLEAN_FAIL", f"SyntaxError in generated test: {exc}")

    common_root = _compute_common_root(abs_target, abs_tests)
    with tempfile.TemporaryDirectory(prefix="faultforge_agent_") as tmp:
        ws = Path(tmp) / "sandbox"
        _copy_project_to_sandbox(common_root, ws)

        ws_target = ws / Path(mutant.file)
        if not ws_target.exists() and abs_target.is_file():
            ws_target = ws / abs_target.relative_to(common_root)
        if not ws_target.exists():
            return ("CLEAN_FAIL", f"Target file not found in sandbox: {mutant.file}")

        ws_ai_test = ws / "test_agent_candidate.py"
        ws_ai_test.write_text(test_code, encoding="utf-8")
        extra_paths = _collect_extra_pythonpaths(ws, [ws_target], ws_ai_test)

        clean_ok, clean_to, clean_out = run_tests(ws_ai_test, timeout=8.0, cwd=ws, extra_pythonpath=extra_paths)
        if not clean_ok or clean_to:
            return ("CLEAN_FAIL", clean_out[-350:])

        orig_src = ws_target.read_text(encoding="utf-8")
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
            return ("CLEAN_FAIL", "Could not relocate target mutant inside sandbox file.")

        mutated_src, _ = apply_mutation(orig_src, local_target.index)
        ws_target.write_text(mutated_src, encoding="utf-8")
        mut_ok, mut_to, mut_out = run_tests(ws_ai_test, timeout=8.0, cwd=ws, extra_pythonpath=extra_paths)
        if not mut_ok or mut_to:
            return ("KILLED", "Test passed on clean code and killed mutant in sandbox.")
        return ("SURVIVED_BOTH", f"Test passed on both clean and mutated code.\n{mut_out[-200:]}")


def _free_llm_repair_attempt(
    provider: str,
    model: str,
    rel_file: str,
    fn_source: str,
    mutant: MutantResult,
    prev_test: str,
    observation: str,
) -> str | None:
    """Tool 4 (Optional Free-Tier Gemini / Local Ollama): Repair or synthesize test from traceback."""
    if provider not in ("gemini", "ollama"):
        return None
    from src.ai.pitfall_generator import _http_post_json

    mod_name = _module_import_name(rel_file)
    prompt = (
        "You are an autonomous Python pytest agent.\n"
        f"Target module import path: `{mod_name}`\n"
        f"Function code:\n```python\n{fn_source}\n```\n"
        f"Surviving mutant #{mutant.id} at line {mutant.line}: "
        f"`{mutant.original_code}` -> `{mutant.mutated_code}` ({mutant.name}).\n"
        f"Previous attempt:\n```python\n{prev_test}\n```\n"
        f"Sandbox observation:\n{observation}\n\n"
        "Write ONE valid standalone pytest function (`def test_...():`) that imports from "
        f"`{mod_name}`, passes on the unmutated function, and FAILS on the mutated function. "
        "Return ONLY Python code with no markdown explanation."
    )

    try:
        if provider == "gemini":
            api_key = os.environ.get("GEMINI_API_KEY")
            if not api_key:
                return None
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
            resp = _http_post_json(url, {"contents": [{"parts": [{"text": prompt}]}]}, headers={})
            raw = resp["candidates"][0]["content"]["parts"][0]["text"]
        else:
            host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
            resp = _http_post_json(
                f"{host}/api/generate",
                {"model": model, "prompt": prompt, "stream": False},
                headers={},
            )
            raw = resp.get("response", "")

        fenced = re.search(r"```(?:python)?\s*([\s\S]*?)```", raw)
        code = (fenced.group(1) if fenced else raw).strip()
        ast.parse(code)
        return code
    except (urllib.error.URLError, KeyError, IndexError, SyntaxError, ValueError):
        return None


def resolve_mutant_agentically(
    abs_target: Path,
    abs_tests: Path,
    mutant: MutantResult,
    source_code: str,
    initial_test_code: str,
    provider: str = "heuristic",
    model_name: str = "faultforge-agent-heuristic-v1",
    max_iters: int = 3,
) -> AgenticResolution:
    """Run a bounded Observe -> Reflect -> Refine agentic loop for a surviving mutant."""
    trace: list[AgentTraceStep] = []
    fn_short = mutant.function.split(".")[-1]
    mod_name = _module_import_name(mutant.file)
    fn_ctx = extract_function_context(source_code, fn_short) if fn_short.isidentifier() else {"found": False, "params": [], "param_types": {}, "constants": []}

    current_test = initial_test_code
    best_test = initial_test_code
    total_probes = 0

    for it in range(1, max_iters + 1):
        # Iteration 1: verify initial test OR synthesize AST-mined probe first if initial is weak placeholder
        if it == 1:
            if "assert len(" in current_test or "assert result is not None" in current_test:
                synth, n_probes = _differential_probe_search(
                    source_code, mutant, fn_ctx, mod_name, fn_short, deep_mode=False
                )
                total_probes += n_probes
                strategy = "ast-branch-constant-miner"
                if synth:
                    current_test = synth
                    best_test = synth
            else:
                strategy = "initial-oracle-verify"
        elif it == 2:
            strategy = "deep-differential-explorer"
            synth, n_probes = _differential_probe_search(
                source_code, mutant, fn_ctx, mod_name, fn_short, deep_mode=True
            )
            total_probes += n_probes
            if synth:
                current_test = synth
                best_test = synth
        else:
            strategy = f"free-llm-reflection ({provider})" if provider in ("gemini", "ollama") else "edge-state-reflection"
            last_obs = trace[-1].observation if trace else ""
            repaired = _free_llm_repair_attempt(
                provider=provider,
                model=model_name,
                rel_file=mutant.file,
                fn_source=fn_ctx.get("source_segment", source_code[:2000]),
                mutant=mutant,
                prev_test=current_test,
                observation=last_obs,
            )
            if repaired:
                current_test = repaired
                best_test = repaired

        status, obs = _sandbox_verify_with_observation(abs_target, abs_tests, mutant, current_test)
        trace.append(AgentTraceStep(iteration=it, strategy=strategy, observation=obs, outcome=status))

        if status == "KILLED":
            return AgenticResolution(
                mutant_id=mutant.id,
                verified=True,
                likely_equivalent=False,
                iterations_used=it,
                self_healed=(it > 1),
                final_test_code=current_test,
                note=f"Verified kill in iteration {it} via {strategy}.",
                trace=trace,
            )

    # Exhausted budget: check if mutant behaved identically across deep probes (likely equivalent / unreachable)
    likely_eq = total_probes >= 200 and all(step.outcome in ("SURVIVED_BOTH", "CLEAN_FAIL") for step in trace)
    if likely_eq:
        trace.append(
            AgentTraceStep(
                iteration=max_iters,
                strategy="equivalence-classifier",
                observation=f"Outputs identical across {total_probes} AST-guided domain probes.",
                outcome="LIKELY_EQUIVALENT",
            )
        )
    return AgenticResolution(
        mutant_id=mutant.id,
        verified=False,
        likely_equivalent=likely_eq,
        iterations_used=max_iters,
        self_healed=False,
        final_test_code=best_test,
        note=(
            f"Likely equivalent or unreachable branch ({total_probes} probes identical)."
            if likely_eq
            else f"Unverified after {max_iters} agent iterations."
        ),
        trace=trace,
    )
