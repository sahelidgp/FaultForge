from __future__ import annotations

import ast
import itertools
import json
import os
import re
import subprocess
import sys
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
    run_tests_detailed,
)


@dataclass
class AgentTraceStep:
    """Single Plan -> Act -> Observe step recorded by the LangGraph agent."""

    iteration: int
    strategy: str
    observation: str
    outcome: str  # KILLED | CLEAN_FAIL | SURVIVED_BOTH | MUTANT_TIMEOUT | INVALID_FAILURE | LIKELY_EQUIVALENT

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
    tools_invoked: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutant_id": self.mutant_id,
            "verified": self.verified,
            "likely_equivalent": self.likely_equivalent,
            "iterations_used": self.iterations_used,
            "self_healed": self.self_healed,
            "final_test_code": self.final_test_code,
            "note": self.note,
            "tools_invoked": self.tools_invoked,
            "trace": [t.to_dict() for t in self.trace],
        }


class AgentState(TypedDict):
    """Shared LangGraph state passed between Planner, Generator, Verifier, and Equivalence nodes."""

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
    tools_invoked: list[str]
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


def _encode_typed_value(val: Any) -> Any:
    """Serialize Python values with explicit type tags so tuples/sets survive JSON round-trips."""
    if isinstance(val, tuple):
        return {"__t__": "tuple", "items": [_encode_typed_value(x) for x in val]}
    if isinstance(val, list):
        return {"__t__": "list", "items": [_encode_typed_value(x) for x in val]}
    if isinstance(val, set):
        return {"__t__": "set", "items": [_encode_typed_value(x) for x in sorted(val, key=repr)]}
    if isinstance(val, dict):
        return {"__t__": "dict", "items": [[_encode_typed_value(k), _encode_typed_value(v)] for k, v in val.items()]}
    if val is None or isinstance(val, (bool, int, float, str)):
        return {"__t__": "prim", "val": val}
    raise TypeError(f"Unsupported value type for differential oracle: {type(val).__name__}")


def _decode_typed_value(obj: Any) -> Any:
    """Reconstruct exact Python values (including tuples and sets) from type-tagged JSON."""
    if not isinstance(obj, dict) or "__t__" not in obj:
        return obj
    kind = obj["__t__"]
    if kind == "tuple":
        return tuple(_decode_typed_value(x) for x in obj["items"])
    if kind == "list":
        return [_decode_typed_value(x) for x in obj["items"]]
    if kind == "set":
        return {_decode_typed_value(x) for x in obj["items"]}
    if kind == "dict":
        return {_decode_typed_value(k): _decode_typed_value(v) for k, v in obj["items"]}
    return obj.get("val")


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
    """Run differential probing inside a short-lived child Python process with timeout."""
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

    probe_runner = """
import itertools, json, sys

def encode_typed(val):
    if isinstance(val, tuple):
        return {"__t__": "tuple", "items": [encode_typed(x) for x in val]}
    if isinstance(val, list):
        return {"__t__": "list", "items": [encode_typed(x) for x in val]}
    if isinstance(val, set):
        return {"__t__": "set", "items": [encode_typed(x) for x in sorted(val, key=repr)]}
    if isinstance(val, dict):
        return {"__t__": "dict", "items": [[encode_typed(k), encode_typed(v)] for k, v in val.items()]}
    if val is None or isinstance(val, (bool, int, float, str)):
        return {"__t__": "prim", "val": val}
    raise TypeError("unsupported")

def decode_typed(obj):
    if not isinstance(obj, dict) or "__t__" not in obj:
        return obj
    t = obj["__t__"]
    if t == "tuple":
        return tuple(decode_typed(x) for x in obj["items"])
    if t == "list":
        return [decode_typed(x) for x in obj["items"]]
    if t == "set":
        return {decode_typed(x) for x in obj["items"]}
    if t == "dict":
        return {decode_typed(k): decode_typed(v) for k, v in obj["items"]}
    return obj.get("val")

payload = json.loads(sys.stdin.read())
orig_ns, mut_ns = {}, {}
exec(compile(payload["orig_src"], "<orig>", "exec"), orig_ns)
exec(compile(payload["mut_src"], "<mut>", "exec"), mut_ns)
orig_fn = orig_ns.get(payload["fn_name"])
mut_fn = mut_ns.get(payload["fn_name"])
if not callable(orig_fn) or not callable(mut_fn):
    print(json.dumps({"found": False, "probes": 0}))
    sys.exit(0)

param_lists = [[decode_typed(v) for v in plist] for plist in payload["param_lists_typed"]]
probes = 0
for args in itertools.islice(itertools.product(*param_lists), payload["max_probes"]):
    probes += 1
    co = [list(a) if isinstance(a, list) else a for a in args]
    cm = [list(a) if isinstance(a, list) else a for a in args]
    try:
        expected = orig_fn(*co)
    except Exception:
        continue
    try:
        actual = mut_fn(*cm)
        differs = actual != expected
    except Exception:
        differs = True
    if differs:
        try:
            encoded_expected = encode_typed(expected)
            encoded_args = encode_typed(tuple(args))
        except TypeError:
            continue
        print(json.dumps({
            "found": True,
            "args_typed": encoded_args,
            "expected_typed": encoded_expected,
            "probes": probes,
        }))
        sys.exit(0)

print(json.dumps({"found": False, "probes": probes}))
""".strip()

    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    stdin_data = json.dumps(
        {
            "orig_src": source_code,
            "mut_src": mutated_source,
            "fn_name": fn_name,
            "param_lists_typed": [[_encode_typed_value(v) for v in plist] for plist in per_param_lists],
            "max_probes": max_probes,
        }
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe_runner],
            input=stdin_data,
            env=env,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return (None, 0)
        res = json.loads(proc.stdout.strip().splitlines()[-1])
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError):
        return (None, 0)

    probes_run = int(res.get("probes", 0))
    if not res.get("found"):
        return (None, probes_run)

    args = _decode_typed_value(res["args_typed"])
    expected = _decode_typed_value(res["expected_typed"])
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


def _extract_pytest_traceback_frames(output: str) -> list[tuple[str, int, str]]:
    """Parse (file_basename, lineno, func_name) frames from pytest --tb=short output."""
    frames: list[tuple[str, int, str]] = []
    for m in re.finditer(r"([^\s:]+\.py):(\d+):\s+in\s+([A-Za-z_<>][A-Za-z0-9_<>]*)", output):
        frames.append((Path(m.group(1)).name, int(m.group(2)), m.group(3)))
    return frames


def _get_function_line_span(source_code: str, fn_short: str) -> tuple[int, int] | None:
    """Return (start_line, end_line) of fn_short in source_code, if present."""
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == fn_short:
            start = getattr(node, "lineno", 0) or 0
            end = getattr(node, "end_lineno", start) or start
            return (start, end)
    return None


def _sandbox_verify_with_observation(
    abs_target: Path,
    abs_tests: Path,
    mutant_dict: dict[str, Any],
    test_code: str,
) -> tuple[str, str]:
    """Run test_code in an isolated temporary workspace and strictly validate the failure cause."""
    try:
        ast.parse(test_code)
    except SyntaxError as exc:
        return ("CLEAN_FAIL", f"SyntaxError in generated test: {exc}")

    common_root = _compute_common_root(abs_target, abs_tests)
    with tempfile.TemporaryDirectory(prefix="faultforge_agent_") as tmp:
        ws = Path(tmp) / "workspace"
        _copy_project_to_sandbox(common_root, ws)

        ws_target = ws / Path(mutant_dict["file"])
        if not ws_target.exists() and abs_target.is_file():
            ws_target = ws / abs_target.relative_to(common_root)
        if not ws_target.exists():
            return ("CLEAN_FAIL", f"Target file not found in temporary workspace: {mutant_dict['file']}")

        ws_ai_test = ws / "test_agent_candidate.py"
        ws_ai_test.write_text(test_code, encoding="utf-8")
        extra_paths = _collect_extra_pythonpaths(ws, [ws_target], ws_ai_test)

        # 1. Must PASS cleanly on unmutated code
        clean_res = run_tests_detailed(ws_ai_test, timeout=8.0, cwd=ws, extra_pythonpath=extra_paths)
        if not clean_res.passed or clean_res.timed_out:
            return ("CLEAN_FAIL", f"[{clean_res.failure_kind}] {clean_res.output[-350:]}")

        # 2. Inject ONLY the intended mutant into temporary workspace copy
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
            return ("CLEAN_FAIL", "Could not relocate target mutant inside temporary workspace file.")

        mutated_src, _ = apply_mutation(orig_src, local_target.index)
        ws_target.write_text(mutated_src, encoding="utf-8")
        mut_res = run_tests_detailed(ws_ai_test, timeout=8.0, cwd=ws, extra_pythonpath=extra_paths)

        if mut_res.passed:
            return ("SURVIVED_BOTH", f"Test passed on both clean and mutated code.\n{mut_res.output[-200:]}")
        if mut_res.timed_out:
            return ("MUTANT_TIMEOUT", "Mutant timed out; not counted as a verified assertion kill.")
        if mut_res.failure_kind in ("COLLECTION_ERROR", "IMPORT_ERROR", "SYNTAX_ERROR", "NO_TESTS", "INTERNAL_ERROR"):
            return (
                "INVALID_FAILURE",
                f"Rejected false-positive failure ({mut_res.failure_kind}): {mut_res.output[-250:]}",
            )
        if mut_res.failure_kind == "ASSERTION_FAILURE":
            return (
                "KILLED",
                "Verified assertion kill: test passed on clean code and failed AssertionError on mutant.",
            )
        # Runtime exceptions are only accepted when the deepest raising frame is inside the mutated function itself
        if mut_res.failure_kind == "RUNTIME_EXCEPTION":
            invalid_exc = any(
                tok in mut_res.output for tok in ("NameError", "AttributeError", "ImportError", "SyntaxError")
            )
            frames = _extract_pytest_traceback_frames(mut_res.output)
            fn_short = str(mutant_dict.get("function", "<module>")).split(".")[-1]
            span = _get_function_line_span(mutated_src, fn_short) if fn_short.isidentifier() else None
            if not invalid_exc and frames:
                raise_file, raise_line, raise_func = frames[-1]
                in_target_file = raise_file == ws_target.name
                in_target_func = fn_short == "<module>" or raise_func == fn_short
                in_line_span = span is None or (span[0] <= raise_line <= span[1])
                if in_target_file and in_target_func and in_line_span:
                    return (
                        "KILLED",
                        f"Verified runtime fault kill at {raise_file}:{raise_line} in {raise_func} after passing clean code.",
                    )
        return (
            "INVALID_FAILURE",
            f"Unrelated failure ({mut_res.failure_kind}); not attributable to assertion or mutated function: {mut_res.output[-250:]}",
        )


# ---------------------------------------------------------------------------
# LangChain @tool definitions (actively invoked by LangGraph nodes via .invoke)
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
    """Run subprocess differential probes across mined branch inputs to find a kill assertion."""
    mutant_dict = json.loads(mutant_json)
    fn_ctx = json.loads(fn_ctx_json)
    code, probes = _differential_probe_search(source_code, mutant_dict, fn_ctx, mod_name, fn_name, deep_mode=deep_mode)
    return json.dumps({"code": code, "probes": probes})


@tool
def sandbox_verify_tool(abs_target: str, abs_tests: str, mutant_json: str, test_code: str) -> str:
    """Run candidate pytest code in an isolated temporary workspace against clean and mutated code."""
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
    """Optional free-tier Gemini / local Ollama reflection step using workspace observation."""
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
        f"Workspace observation:\n{observation}\n\n"
        "Write ONE valid standalone pytest function (`def test_...():`) that imports from "
        f"`{mod_name}`, passes on the unmutated function, and FAILS with an AssertionError on the mutated function. "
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
# LangGraph Nodes & Conditional Router (Invoking @tool objects directly)
# ---------------------------------------------------------------------------


def planner_node(state: AgentState) -> dict[str, Any]:
    """Node 1 (Planner): Invoke ast_context_tool to inspect target function parameters & constants."""
    fn_short = state["fn_short"]
    tools_invoked = list(state.get("tools_invoked", []))
    if fn_short.isidentifier():
        raw_ctx = ast_context_tool.invoke(
            {"source_code": state["source_code"], "function_name": fn_short}
        )
        ctx = json.loads(raw_ctx)
        tools_invoked.append("ast_context_tool")
    else:
        ctx = {"found": False, "params": [], "param_types": {}, "constants": [], "source_segment": ""}
    return {"fn_ctx": ctx, "iteration": 0, "total_probes": 0, "trace": [], "tools_invoked": tools_invoked}


def generator_node(state: AgentState) -> dict[str, Any]:
    """Node 2 (Generator / Reflector): Invoke differential_probe_tool or free LLM repair."""
    it = state["iteration"] + 1
    current_test = state["current_test"]
    best_test = state["best_test"]
    total_probes = state["total_probes"]
    mutant_dict = state["mutant"]
    tools_invoked = list(state.get("tools_invoked", []))

    if it == 1:
        if "assert len(" in current_test or "assert result is not None" in current_test:
            raw_probe = differential_probe_tool.invoke(
                {
                    "source_code": state["source_code"],
                    "mutant_json": json.dumps(mutant_dict),
                    "fn_ctx_json": json.dumps(state["fn_ctx"], default=str),
                    "mod_name": state["mod_name"],
                    "fn_name": state["fn_short"],
                    "deep_mode": False,
                }
            )
            tools_invoked.append("differential_probe_tool")
            probe_res = json.loads(raw_probe)
            total_probes += int(probe_res.get("probes", 0))
            strategy = "ast-branch-constant-miner"
            if probe_res.get("code"):
                current_test = probe_res["code"]
                best_test = current_test
        else:
            strategy = "initial-oracle-verify"
    elif it == 2:
        strategy = "deep-differential-explorer"
        raw_probe = differential_probe_tool.invoke(
            {
                "source_code": state["source_code"],
                "mutant_json": json.dumps(mutant_dict),
                "fn_ctx_json": json.dumps(state["fn_ctx"], default=str),
                "mod_name": state["mod_name"],
                "fn_name": state["fn_short"],
                "deep_mode": True,
            }
        )
        tools_invoked.append("differential_probe_tool")
        probe_res = json.loads(raw_probe)
        total_probes += int(probe_res.get("probes", 0))
        if probe_res.get("code"):
            current_test = probe_res["code"]
            best_test = current_test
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
        "tools_invoked": tools_invoked,
    }


def verifier_node(state: AgentState) -> dict[str, Any]:
    """Node 3 (Workspace Verifier): Invoke sandbox_verify_tool to verify assertion kill."""
    tools_invoked = list(state.get("tools_invoked", []))
    raw_verify = sandbox_verify_tool.invoke(
        {
            "abs_target": state["abs_target"],
            "abs_tests": state["abs_tests"],
            "mutant_json": json.dumps(state["mutant"]),
            "test_code": state["current_test"],
        }
    )
    tools_invoked.append("sandbox_verify_tool")
    verify_res = json.loads(raw_verify)
    status = verify_res["status"]
    obs = verify_res["observation"]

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
        "tools_invoked": tools_invoked,
        "verified": verified,
        "note": note,
    }


def equivalence_node(state: AgentState) -> dict[str, Any]:
    """Node 4 (Heuristic Equivalence Classifier): Tag mutants identical across finite domain probes."""
    total_probes = state["total_probes"]
    trace = list(state["trace"])
    ran_deep_explorer = any(step["strategy"] == "deep-differential-explorer" for step in trace)
    likely_eq = (total_probes >= 200 or (ran_deep_explorer and total_probes > 0)) and all(
        step["outcome"] in ("SURVIVED_BOTH", "CLEAN_FAIL", "INVALID_FAILURE") for step in trace
    )
    if likely_eq:
        trace.append(
            {
                "iteration": state["iteration"],
                "strategy": "heuristic-equivalence-classifier",
                "observation": f"Outputs matched across {total_probes} finite AST-guided probes (heuristic, not formal proof).",
                "outcome": "LIKELY_EQUIVALENT",
            }
        )
        note = f"Likely equivalent or unreachable branch ({total_probes} finite probes identical; heuristic)."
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
        "tools_invoked": [],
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
        tools_invoked=list(final_state.get("tools_invoked", [])),
    )
