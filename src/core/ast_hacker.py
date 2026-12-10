from __future__ import annotations

import ast
import copy
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class MutationTarget:
    """Metadata describing a single AST mutation site."""

    index: int
    category: str
    name: str
    line: int
    col: int
    function: str
    original_code: str
    mutated_code: str
    pitfall_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "category": self.category,
            "name": self.name,
            "line": self.line,
            "col": self.col,
            "function": self.function,
            "original_code": self.original_code,
            "mutated_code": self.mutated_code,
            "pitfall_hint": self.pitfall_hint,
        }


# Operator replacement tables: original AST op class -> (replacement AST op class, display label, category, hint)
BINOP_MUTATIONS: dict[type[ast.operator], tuple[type[ast.operator], str, str, str]] = {
    ast.Add: (ast.Sub, "Arithmetic: '+' -> '-'", "Arithmetic", "Tests may not distinguish addition from subtraction."),
    ast.Sub: (ast.Add, "Arithmetic: '-' -> '+'", "Arithmetic", "Tests may not verify subtraction direction or sign."),
    ast.Mult: (ast.FloorDiv, "Arithmetic: '*' -> '//'", "Arithmetic", "Tests may use identity values (0 or 1) that mask scaling bugs."),
    ast.Div: (ast.Mult, "Arithmetic: '/' -> '*'", "Arithmetic", "Tests may use divisor 1 or symmetric inputs."),
    ast.FloorDiv: (ast.Div, "Arithmetic: '//' -> '/'", "Arithmetic", "Tests may miss integer truncation behavior."),
    ast.Mod: (ast.FloorDiv, "Arithmetic: '%' -> '//'", "Arithmetic", "Tests may miss remainder/modulo edge cases."),
}

AUGASSIGN_MUTATIONS: dict[type[ast.operator], tuple[type[ast.operator], str, str, str]] = {
    ast.Add: (ast.Sub, "AugAssign: '+=' -> '-='", "AugAssign", "Accumulator increment direction is untested."),
    ast.Sub: (ast.Add, "AugAssign: '-=' -> '+='", "AugAssign", "Accumulator decrement direction is untested."),
    ast.Mult: (ast.FloorDiv, "AugAssign: '*=' -> '//='", "AugAssign", "In-place scaling mutation is undetected."),
}

COMPARE_MUTATIONS: dict[type[ast.cmpop], tuple[type[ast.cmpop], str, str, str]] = {
    ast.Gt: (ast.GtE, "Boundary: '>' -> '>='", "Boundary", "Missing exact equality boundary test (x == threshold)."),
    ast.GtE: (ast.Gt, "Boundary: '>=' -> '>'", "Boundary", "Missing exact lower-inclusive boundary test."),
    ast.Lt: (ast.LtE, "Boundary: '<' -> '<='", "Boundary", "Missing exact upper-exclusive boundary test."),
    ast.LtE: (ast.Lt, "Boundary: '<=' -> '<'", "Boundary", "Missing exact upper-inclusive boundary test."),
    ast.Eq: (ast.NotEq, "Comparison: '==' -> '!='", "Comparison", "Equality check outcome is not asserted."),
    ast.NotEq: (ast.Eq, "Comparison: '!=' -> '=='", "Comparison", "Inequality check outcome is not asserted."),
    ast.Is: (ast.IsNot, "Identity: 'is' -> 'is not'", "Identity", "None/identity guard behavior is untested."),
    ast.IsNot: (ast.Is, "Identity: 'is not' -> 'is'", "Identity", "Non-None/identity guard behavior is untested."),
    ast.In: (ast.NotIn, "Membership: 'in' -> 'not in'", "Membership", "Collection membership condition is untested."),
    ast.NotIn: (ast.In, "Membership: 'not in' -> 'in'", "Membership", "Collection exclusion condition is untested."),
}

BOOLOP_MUTATIONS: dict[type[ast.boolop], tuple[type[ast.boolop], str, str, str]] = {
    ast.And: (ast.Or, "Boolean: 'and' -> 'or'", "Boolean", "Tests do not cover partial condition truth tables (True/False vs False/True)."),
    ast.Or: (ast.And, "Boolean: 'or' -> 'and'", "Boolean", "Tests only exercise all-true or all-false paths."),
}


def _collect_skip_node_ids(tree: ast.AST) -> set[int]:
    """Identify AST nodes that should never be mutated (docstrings and type annotations)."""
    skip_ids: set[int] = set()
    for node in ast.walk(tree):
        # Skip module/class/function docstrings
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.body and isinstance(node.body[0], ast.Expr):
                val = node.body[0].value
                if isinstance(val, ast.Constant) and isinstance(val.value, str):
                    skip_ids.add(id(val))
                    skip_ids.add(id(node.body[0]))
        # Skip type annotations
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.returns is not None:
                for sub in ast.walk(node.returns):
                    skip_ids.add(id(sub))
            for arg in (
                list(node.args.posonlyargs)
                + list(node.args.args)
                + list(node.args.kwonlyargs)
                + ([node.args.vararg] if node.args.vararg else [])
                + ([node.args.kwarg] if node.args.kwarg else [])
            ):
                if arg.annotation is not None:
                    for sub in ast.walk(arg.annotation):
                        skip_ids.add(id(sub))
        if isinstance(node, ast.AnnAssign) and node.annotation is not None:
            for sub in ast.walk(node.annotation):
                skip_ids.add(id(sub))
    return skip_ids


def _safe_unparse(node: ast.AST) -> str:
    try:
        return ast.unparse(node).strip()
    except Exception:
        return "<unparseable>"


class _MutationEngineBase(ast.NodeTransformer):
    """Shared AST traversal for discovering and applying mutations consistently."""

    def __init__(self, target_index: int | None = None, mutate_all: bool = False):
        self.target_index = target_index
        self.mutate_all = mutate_all
        self.current_index = 0
        self.mutations_made = 0
        self.targets: list[MutationTarget] = []
        self._scope_stack: list[str] = ["<module>"]
        self._skip_ids: set[int] = set()

    @property
    def total_targets(self) -> int:
        return self.current_index

    @property
    def mutated(self) -> bool:
        return self.mutations_made > 0

    @property
    def mutation_name(self) -> str:
        return self.targets[0].name if self.targets else ""

    @property
    def mutation_info(self) -> MutationTarget | None:
        return self.targets[0] if self.targets else None

    def run(self, tree: ast.AST) -> ast.AST:
        self._skip_ids = _collect_skip_node_ids(tree)
        return self.visit(tree)

    def _should_apply(self) -> bool:
        if self.mutate_all:
            return True
        if self.target_index is None:
            return True
        return self.current_index == self.target_index

    def _record(
        self,
        category: str,
        name: str,
        node: ast.AST,
        original_code: str,
        mutated_code: str,
        pitfall_hint: str,
        applied: bool,
    ) -> None:
        idx = self.current_index
        self.current_index += 1
        target = MutationTarget(
            index=idx,
            category=category,
            name=name,
            line=getattr(node, "lineno", 0) or 0,
            col=getattr(node, "col_offset", 0) or 0,
            function=".".join(self._scope_stack),
            original_code=original_code,
            mutated_code=mutated_code,
            pitfall_hint=pitfall_hint,
        )
        if applied:
            self.mutations_made += 1
            self.targets.append(target)
        elif self.target_index is None and not self.mutate_all:
            # Discovery mode stores all discovered targets
            self.targets.append(target)

    def visit(self, node: ast.AST) -> Any:
        if not self._skip_ids and isinstance(node, ast.Module):
            self._skip_ids = _collect_skip_node_ids(node)
        if id(node) in self._skip_ids:
            return node
        return super().visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.AST:
        self._scope_stack.append(node.name)
        self.generic_visit(node)
        self._scope_stack.pop()
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.AST:
        self._scope_stack.append(node.name)
        self.generic_visit(node)
        self._scope_stack.pop()
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AST:
        self._scope_stack.append(node.name)
        self.generic_visit(node)
        self._scope_stack.pop()
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        spec = BINOP_MUTATIONS.get(type(node.op))
        if spec is not None:
            new_op_cls, name, category, hint = spec
            orig = _safe_unparse(node)
            preview_node = copy.copy(node)
            preview_node.op = new_op_cls()
            mutated_str = _safe_unparse(preview_node)
            apply_now = self._should_apply()
            if apply_now:
                node.op = new_op_cls()
            self._record(category, name, node, orig, mutated_str, hint, apply_now)
        self.generic_visit(node)
        return node

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AST:
        spec = AUGASSIGN_MUTATIONS.get(type(node.op))
        if spec is not None:
            new_op_cls, name, category, hint = spec
            orig = _safe_unparse(node)
            preview_node = copy.copy(node)
            preview_node.op = new_op_cls()
            mutated_str = _safe_unparse(preview_node)
            apply_now = self._should_apply()
            if apply_now:
                node.op = new_op_cls()
            self._record(category, name, node, orig, mutated_str, hint, apply_now)
        self.generic_visit(node)
        return node

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        for op_idx, op in enumerate(list(node.ops)):
            spec = COMPARE_MUTATIONS.get(type(op))
            if spec is not None:
                new_op_cls, name, category, hint = spec
                orig = _safe_unparse(node)
                preview_ops = list(node.ops)
                preview_ops[op_idx] = new_op_cls()
                preview_node = copy.copy(node)
                preview_node.ops = preview_ops
                mutated_str = _safe_unparse(preview_node)
                apply_now = self._should_apply()
                if apply_now:
                    node.ops[op_idx] = new_op_cls()
                self._record(category, name, node, orig, mutated_str, hint, apply_now)
        self.generic_visit(node)
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        spec = BOOLOP_MUTATIONS.get(type(node.op))
        if spec is not None:
            new_op_cls, name, category, hint = spec
            orig = _safe_unparse(node)
            preview_node = copy.copy(node)
            preview_node.op = new_op_cls()
            mutated_str = _safe_unparse(preview_node)
            apply_now = self._should_apply()
            if apply_now:
                node.op = new_op_cls()
            self._record(category, name, node, orig, mutated_str, hint, apply_now)
        self.generic_visit(node)
        return node

    def visit_UnaryOp(self, node: ast.UnaryOp) -> ast.AST:
        if isinstance(node.op, ast.Not):
            orig = _safe_unparse(node)
            mutated_str = _safe_unparse(node.operand)
            apply_now = self._should_apply()
            self._record(
                "Boolean",
                "Unary: remove 'not'",
                node,
                orig,
                mutated_str,
                "Negated branch logic is not exercised by tests.",
                apply_now,
            )
            if apply_now:
                return self.visit(node.operand)
        elif isinstance(node.op, ast.USub):
            orig = _safe_unparse(node)
            mutated_str = _safe_unparse(node.operand)
            apply_now = self._should_apply()
            self._record(
                "Arithmetic",
                "Unary: remove '-'",
                node,
                orig,
                mutated_str,
                "Sign inversion is not verified by tests.",
                apply_now,
            )
            if apply_now:
                return self.visit(node.operand)
        self.generic_visit(node)
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if id(node) in self._skip_ids:
            return node
        # Check bool BEFORE int because bool subclasses int in Python
        if isinstance(node.value, bool):
            orig = repr(node.value)
            new_val = not node.value
            apply_now = self._should_apply()
            if apply_now:
                node.value = new_val
            self._record(
                "Constant",
                f"Boolean literal: {orig} -> {repr(new_val)}",
                node,
                orig,
                repr(new_val),
                "Hardcoded boolean branch/return flag is untested.",
                apply_now,
            )
        elif isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            orig = repr(node.value)
            new_val = 1 if node.value == 0 else (node.value + 1 if isinstance(node.value, int) else round(node.value + 1.0, 6))
            apply_now = self._should_apply()
            if apply_now:
                node.value = new_val
            self._record(
                "Constant",
                f"Numeric constant: {orig} -> {repr(new_val)}",
                node,
                orig,
                repr(new_val),
                "Numeric threshold or magic constant is not pinpointed by assertions.",
                apply_now,
            )
        return node

    def visit_Return(self, node: ast.Return) -> ast.AST:
        if node.value is not None and not (
            isinstance(node.value, ast.Constant) and node.value.value is None
        ):
            orig = _safe_unparse(node)
            apply_now = self._should_apply()
            self._record(
                "ControlFlow",
                "Return: replace value with None",
                node,
                orig,
                "return None",
                "Caller or tests ignore the return value of this path.",
                apply_now,
            )
            if apply_now:
                node.value = ast.Constant(value=None)
                return node
        self.generic_visit(node)
        return node


class MutationDiscoverer(_MutationEngineBase):
    """Walks an AST without modifying it and collects all MutationTarget sites."""

    def __init__(self):
        super().__init__(target_index=None, mutate_all=False)

    def _should_apply(self) -> bool:
        return False


class OperatorMutator(_MutationEngineBase):
    """Applies either a specific mutation target_index or all targets if omitted."""

    def __init__(self, target_index: int | None = None):
        super().__init__(target_index=target_index, mutate_all=(target_index is None))


def discover_mutations(source_code: str) -> list[MutationTarget]:
    """Parse source_code and return all discovered mutation targets."""
    tree = ast.parse(source_code)
    discoverer = MutationDiscoverer()
    discoverer.run(tree)
    return discoverer.targets


def apply_mutation(source_code: str, target_index: int) -> tuple[str, MutationTarget]:
    """Return mutated source code and metadata for a single target_index."""
    tree = ast.parse(source_code)
    mutator = OperatorMutator(target_index=target_index)
    mutated_tree = mutator.run(tree)
    ast.fix_missing_locations(mutated_tree)
    if not mutator.targets:
        raise IndexError(f"Mutation target index {target_index} out of range")
    return ast.unparse(mutated_tree), mutator.targets[0]
