import ast

from src.core.ast_hacker import (
    MutationDiscoverer,
    OperatorMutator,
    apply_mutation,
    discover_mutations,
)


def test_addition_mutation():
    source_code = "a + b"
    tree = ast.parse(source_code)

    mutator = OperatorMutator()
    mutated_tree = mutator.visit(tree)

    mutated_code = ast.unparse(mutated_tree).strip()
    assert mutated_code == "a - b"
    assert mutator.mutations_made == 1


def test_greater_than_mutation():
    source_code = "if x > 5: pass"
    tree = ast.parse(source_code)

    mutator = OperatorMutator(target_index=0)
    mutated_tree = mutator.visit(tree)

    mutated_code = ast.unparse(mutated_tree).strip()
    assert "x >= 5" in mutated_code
    assert mutator.mutations_made == 1


def test_skips_docstrings_and_annotations():
    source_code = '''
def add(a: int, b: int = 0) -> int:
    """Return sum of two numbers."""
    return a + b
'''
    targets = discover_mutations(source_code)
    # Should discover: b=0 constant, a + b, return statement; never the docstring
    assert all("Return sum" not in t.original_code for t in targets)
    assert any(t.name == "Arithmetic: '+' -> '-'" and t.function == "<module>.add" for t in targets)


def test_bool_constant_mutated_as_bool_not_int():
    source_code = "flag = True\nzero = 0\n"
    targets = discover_mutations(source_code)
    names = [t.name for t in targets]
    assert "Boolean literal: True -> False" in names
    assert "Numeric constant: 0 -> 1" in names


def test_chained_comparison_and_boolop_discovery():
    source_code = "ok = (0 < x < 10) and active\n"
    targets = discover_mutations(source_code)
    categories = [t.category for t in targets]
    assert categories.count("Boundary") == 2
    assert "Boolean" in categories

    mutated_src, meta = apply_mutation(source_code, 0)
    assert meta.line == 1
    assert mutated_src != source_code


def test_discoverer_and_isolated_target_index():
    source_code = "def f(x):\n    return x + 1\n"
    discoverer = MutationDiscoverer()
    discoverer.run(ast.parse(source_code))
    assert discoverer.total_targets == 3  # return, +, 1
    mutated_src, info = apply_mutation(source_code, 0)
    assert info.category in ("Arithmetic", "Constant", "ControlFlow")
    assert "def f(x):" in mutated_src
