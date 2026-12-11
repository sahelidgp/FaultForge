from __future__ import annotations

import ast
import itertools
import json
import os
import re
import tempfile
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypedDict

from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph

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
    """Single Plan -> Act -> Observe step recorded by the LangGraph agent."""

    iteration: int
    strategy: str
    observation: str
    outcome: str  # KILLED | CLEAN_FAIL | SURVIVED_BOTH | LIKELY_EQUIVALENT

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": self.iteration,
            "strategy": self.strategy,
            "observation": self.observation,
            "outcome": self.outcome,
        }


@dataclass
class AgenticResolution:
    """Final resolution returned by the LangGraph workflow for one mutant."""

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


class AgentState(TypedDict):
    """Shared LangGraph state passed between Planner, Generator, Verifier, and Reflector nodes."""

    abs_target: str
    abs_tests: str
    source_code: str
    mutant: dict[str, Any]
    fn_short: str
    mod_name: str
    provider: str
    model_name: str
    max_iters: int
    iteration: int
    fn_ctx: dict[str, Any]
    current_test: str
    best_test: str
    strategy: str
    verify_status: str
    observation: str
    total_probes: int
    trace: list[dict[str, Any]]
    verified: bool
    likely_equivalent: bool
    note: str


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
    """Inspect enclosing function AST for parameter types and exact branch constants."""
    tree = ast.parse(source_code)
    fn_node: ast.FunctionDef | None = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == fn_short:
            fn_node = node
            break

    if fn_node is None:
        return {"found": False, "params": [], "param_types": {}, "constants": [], "source_segment": ""}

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
                constants.extend(
                    [val, round(val - 1.0, 4), round(val + 1.0, 4), round(val - 0.01, 4), round(val + 0.01, 4)]
                )
            elif isinstance(val, str) and len(val) <= 32:
                constants.append(val)
        elif isinstance(sub, ast.UnaryOp) and isinstance(sub.op, ast.USub) and isinstance(sub.operand, ast.Constant):
            v = sub.operand.value
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                constants.append(-v)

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
    """Build type-appropriate candidate inputs from parameter annotations & AST constants."""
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

    is_int_only = type_hint == "int" or param_name in (
        "quantity",
        "count",
        "items_count",
        "failed_attempts",
        "balance",
        "earned",
        "age",
    )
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
    mutant_dict: dict[str, Any],
    fn_ctx: dict[str, Any],
    mod_name: str,
    fn_name: str,
    deep_mode: bool = False,
) -> tuple[str | None, int]:
    """Run in-memory differential checks to find inputs where original != mutated."""
    params = fn_ctx.get("params", [])
    if not params or len(params) > 4:
        return (None, 0)

    targets = discover_mutations(source_code)
    local_target = next(
        (
            t
            for t in targets
            if t.line == mutant_dict["line"]
            and t.name == mutant_dict["name"]
            and t.original_code == mutant_dict["original_code"]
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

    boundary_val = _extract_boundary_value(mutant_dict["original_code"])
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
        call_orig_args = [list(a) if isinstance(a, list) else a for a in args]
        call_mut_args = [list(a) if isinstance(a, list) else a for a in args]
        try:
            expected = orig_fn(*call_orig_args)
        except Exception:
            continue
        try:
            actual = mut_fn(*call_mut_args)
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
                f"def test_agent_kill_mutant_{mutant_dict['id']}_{fn_name}():\n"
                f"    from {mod_name} import {fn_name}\n"
                f"    # Agent-verified oracle for `{mutant_dict['original_code']}` -> `{mutant_dict['mutated_code']}`\n"
                f"    {assertion}\n"
            )
            return (code, probes_run)

    return (None, probes_run)


def _sandbox_verify_with_observation(
    abs_target: Path,
    abs_tests: Path,
    mutant_dict: dict[str, Any],
    test_code: str,
) -> tuple[str, str]:
    """Execute test_code inside an isolated sandbox against clean & mutated code."""
    try:
        ast.parse(test_code)
    except SyntaxError as exc:
        return ("CLEAN_FAIL", f"SyntaxError in generated test: {exc}")

    common_root = _compute_common_root(abs_target, abs_tests)
    with tempfile.TemporaryDirectory(prefix="faultforge_agent_") as tmp:
        ws = Path(tmp) / "sandbox"
        _copy_project_to_sandbox(common_root, ws)

        ws_target = ws / Path(mutant_dict["file"])
        if not ws_target.exists() and abs_target.is_file():
            ws_target = ws / abs_target.relative_to(common_root)
        if not ws_target.exists():
            return ("CLEAN_FAIL", f"Target file not found in sandbox: {mutant_dict['file']}")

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
                if t.line == mutant_dict["line"]
                and t.name == mutant_dict["name"]
                and t.original_code == mutant_dict["original_code"]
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


# ---------------------------------------------------------------------------
# LangChain @tool definitions (directly inspectable & reusable by agents)
# ---------------------------------------------------------------------------


@tool
def ast_context_tool(source_code: str, function_name: str) -> str:
    """Extract parameter types and branch constants from a Python function's AST."""
    ctx = extract_function_context(source_code, function_name)
    return json.dumps(ctx, default=str)


@tool
def differential_probe_tool(
    source_code: str,
    mutant_json: str,
    fn_ctx_json: str,
    mod_name: str,
    fn_name: str,
    deep_mode: bool = False,
) -> str:
    """Search mined branch inputs in-memory to find a distinguishing pytest assertion."""
    mutant_dict = json.loads(mutant_json)
    fn_ctx = json.loads(fn_ctx_json)
    code, probes = _differential_probe_search(source_code, mutant_dict, fn_ctx, mod_name, fn_name, deep_mode=deep_mode)
    return json.dumps({"code": code, "probes": probes})


@tool
def sandbox_verify_tool(abs_target: str, abs_tests: str, mutant_json: str, test_code: str) -> str:
    """Run candidate pytest code in an isolated sandbox against clean and mutated code."""
    mutant_dict = json.loads(mutant_json)
    status, obs = _sandbox_verify_with_observation(Path(abs_target), Path(abs_tests), mutant_dict, test_code)
    return json.dumps({"status": status, "observation": obs})


def _free_llm_repair_attempt(
    provider: str,
    model: str,
    rel_file: str,
    fn_source: str,
    mutant_dict: dict[str, Any],
    prev_test: str,
    observation: str,
) -> str | None:
    """Optional free-tier Gemini / local Ollama reflection step using sandbox traceback."""
    if provider not in ("gemini", "ollama"):
        return None
    from src.ai.pitfall_generator import _http_post_json

    mod_name = _module_import_name(rel_file)
    prompt = (
        "You are an autonomous Python pytest agent.\n"
        f"Target module import path: `{mod_name}`\n"
        f"Function code:\n```python\n{fn_source}\n```\n"
        f"Surviving mutant #{mutant_dict['id']} at line {mutant_dict['line']}: "
        f"`{mutant_dict['original_code']}` -> `{mutant_dict['mutated_code']}` ({mutant_dict['name']}).\n"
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


# ---------------------------------------------------------------------------
# LangGraph Nodes & Conditional Router
# ---------------------------------------------------------------------------


def planner_node(state: AgentState) -> dict[str, Any]:
    """Node 1 (Planner): Inspect target function AST to mine branch constants & parameter types."""
    fn_short = state["fn_short"]
    ctx = (
        extract_function_context(state["source_code"], fn_short)
        if fn_short.isidentifier()
        else {"found": False, "params": [], "param_types": {}, "constants": [], "source_segment": ""}
    )
    return {"fn_ctx": ctx, "iteration": 0, "total_probes": 0, "trace": []}


def generator_node(state: AgentState) -> dict[str, Any]:
    """Node 2 (Generator / Reflector): Synthesize or repair a pytest kill-test for this iteration."""
    it = state["iteration"] + 1
    current_test = state["current_test"]
    best_test = state["best_test"]
    total_probes = state["total_probes"]
    mutant_dict = state["mutant"]

    if it == 1:
        if "assert len(" in current_test or "assert result is not None" in current_test:
            synth, n_probes = _differential_probe_search(
                state["source_code"],
                mutant_dict,
                state["fn_ctx"],
                state["mod_name"],
                state["fn_short"],
                deep_mode=False,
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
            state["source_code"],
            mutant_dict,
            state["fn_ctx"],
            state["mod_name"],
            state["fn_short"],
            deep_mode=True,
        )
        total_probes += n_probes
        if synth:
            current_test = synth
            best_test = synth
    else:
        provider = state["provider"]
        strategy = (
            f"free-llm-reflection ({provider})"
            if provider in ("gemini", "ollama")
            else "edge-state-reflection"
        )
        repaired = _free_llm_repair_attempt(
            provider=provider,
            model=state["model_name"],
            rel_file=mutant_dict["file"],
            fn_source=state["fn_ctx"].get("source_segment", state["source_code"][:2000]),
            mutant_dict=mutant_dict,
            prev_test=current_test,
            observation=state["observation"],
        )
        if repaired:
            current_test = repaired
            best_test = repaired

    return {
        "iteration": it,
        "strategy": strategy,
        "current_test": current_test,
        "best_test": best_test,
        "total_probes": total_probes,
    }


def verifier_node(state: AgentState) -> dict[str, Any]:
    """Node 3 (Sandbox Verifier): Execute candidate test against clean & mutated code."""
    status, obs = _sandbox_verify_with_observation(
        Path(state["abs_target"]),
        Path(state["abs_tests"]),
        state["mutant"],
        state["current_test"],
    )
    step = {
        "iteration": state["iteration"],
        "strategy": state["strategy"],
        "observation": obs,
        "outcome": status,
    }
    trace = list(state["trace"]) + [step]
    verified = status == "KILLED"
    note = (
        f"Verified kill in iteration {state['iteration']} via {state['strategy']}."
        if verified
        else state["note"]
    )
    return {
        "verify_status": status,
        "observation": obs,
        "trace": trace,
        "verified": verified,
        "note": note,
    }


def equivalence_node(state: AgentState) -> dict[str, Any]:
    """Node 4 (Equivalence Classifier): Flag mutants that behave identically across deep probes."""
    total_probes = state["total_probes"]
    trace = list(state["trace"])
    likely_eq = total_probes >= 200 and all(
        step["outcome"] in ("SURVIVED_BOTH", "CLEAN_FAIL") for step in trace
    )
    if likely_eq:
        trace.append(
            {
                "iteration": state["iteration"],
                "strategy": "equivalence-classifier",
                "observation": f"Outputs identical across {total_probes} AST-guided domain probes.",
                "outcome": "LIKELY_EQUIVALENT",
            }
        )
        note = f"Likely equivalent or unreachable branch ({total_probes} probes identical)."
    else:
        note = f"Unverified after {state['iteration']} LangGraph agent iterations."
    return {
        "likely_equivalent": likely_eq,
        "trace": trace,
        "note": note,
    }


def route_after_verify(state: AgentState) -> str:
    """Conditional edge: stop when KILLED, retry Generator if budget remains, else classify."""
    if state["verify_status"] == "KILLED":
        return END
    if state["iteration"] < state["max_iters"]:
        return "generator"
    return "equivalence_classifier"


def build_kill_agent_graph():
    """Compile the LangGraph StateGraph for FaultForge's self-healing agent."""
    graph = StateGraph(AgentState)
    graph.add_node("planner", planner_node)
    graph.add_node("generator", generator_node)
    graph.add_node("verifier", verifier_node)
    graph.add_node("equivalence_classifier", equivalence_node)

    graph.add_edge(START, "planner")
    graph.add_edge("planner", "generator")
    graph.add_edge("generator", "verifier")
    graph.add_conditional_edges(
        "verifier",
        route_after_verify,
        {
            END: END,
            "generator": "generator",
            "equivalence_classifier": "equivalence_classifier",
        },
    )
    graph.add_edge("equivalence_classifier", END)
    return graph.compile()


_COMPILED_AGENT_GRAPH = build_kill_agent_graph()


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
    """Invoke the compiled LangGraph StateGraph to resolve a surviving mutant."""
    initial_state: AgentState = {
        "abs_target": str(abs_target),
        "abs_tests": str(abs_tests),
        "source_code": source_code,
        "mutant": mutant.to_dict(),
        "fn_short": mutant.function.split(".")[-1],
        "mod_name": _module_import_name(mutant.file),
        "provider": provider,
        "model_name": model_name,
        "max_iters": max(1, max_iters),
        "iteration": 0,
        "fn_ctx": {},
        "current_test": initial_test_code,
        "best_test": initial_test_code,
        "strategy": "",
        "verify_status": "",
        "observation": "",
        "total_probes": 0,
        "trace": [],
        "verified": False,
        "likely_equivalent": False,
        "note": "",
    }

    final_state = _COMPILED_AGENT_GRAPH.invoke(initial_state)
    steps = [
        AgentTraceStep(
            iteration=int(s["iteration"]),
            strategy=str(s["strategy"]),
            observation=str(s["observation"]),
            outcome=str(s["outcome"]),
        )
        for s in final_state["trace"]
    ]
    iters_used = int(final_state["iteration"])
    verified = bool(final_state["verified"])

    return AgenticResolution(
        mutant_id=mutant.id,
        verified=verified,
        likely_equivalent=bool(final_state["likely_equivalent"]),
        iterations_used=iters_used,
        self_healed=(verified and iters_used > 1),
        final_test_code=str(final_state["best_test"]),
        note=str(final_state["note"]),
        trace=steps,
    )
