from pathlib import Path

from src.ai.agentic_loop import _sandbox_verify_with_observation, resolve_mutant_agentically
from src.core.engine import MutantResult, classify_pytest_failure


def test_classify_pytest_failure_distinguishes_errors_from_assertion_kills():
    assert classify_pytest_failure(0, False, "") == "NONE"
    assert classify_pytest_failure(1, True, "") == "TIMEOUT"
    assert classify_pytest_failure(5, False, "no tests ran") == "NO_TESTS"
    assert classify_pytest_failure(2, False, "SyntaxError: invalid syntax") == "SYNTAX_ERROR"
    assert classify_pytest_failure(1, False, "ImportError: cannot import name 'x'") == "IMPORT_ERROR"
    assert classify_pytest_failure(2, False, "ERROR collecting test_x.py") == "COLLECTION_ERROR"
    assert classify_pytest_failure(1, False, "E   AssertionError: assert 1 == 2") == "ASSERTION_FAILURE"
    assert classify_pytest_failure(1, False, "E   ValueError: unrelated crash") == "RUNTIME_EXCEPTION"


def test_verifier_rejects_import_error_and_unrelated_name_error(tmp_path: Path):
    target = tmp_path / "mod.py"
    tests = tmp_path / "test_mod.py"
    target.write_text("def inc(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    tests.write_text("from mod import inc\ndef test_i():\n    assert inc(1) == 2\n", encoding="utf-8")

    mutant = MutantResult(
        id=1,
        file="mod.py",
        line=2,
        col=11,
        function="<module>.inc",
        category="Arithmetic",
        name="Arithmetic: '+' -> '-'",
        original_code="x + 1",
        mutated_code="x - 1",
        status="SURVIVED",
        duration_ms=10.0,
        pitfall_hint="test",
    )

    # 1. SyntaxError test must fail CLEAN_FAIL
    status_syn, _ = _sandbox_verify_with_observation(target, tests, mutant.to_dict(), "def test_bad(:\n pass\n")
    assert status_syn == "CLEAN_FAIL"

    # 2. Test importing non-existent module conditionally only when mutated result differs (simulated via NameError)
    # Using a test that passes clean via branch? Even simpler: verify monkeypatched/invalid failure rejection
    bad_runtime_test = (
        "def test_bad_attr():\n"
        "    from mod import inc\n"
        "    if inc(5) == 4:\n"
        "        raise NameError('unrelated_missing_var')\n"
    )
    status_inv, note_inv = _sandbox_verify_with_observation(target, tests, mutant.to_dict(), bad_runtime_test)
    assert status_inv == "INVALID_FAILURE"
    assert "Unrelated failure" in note_inv or "Rejected" in note_inv

    # 3. Genuine AssertionError kill is accepted
    good_test = "def test_good():\n    from mod import inc\n    assert inc(5) == 6\n"
    status_ok, _ = _sandbox_verify_with_observation(target, tests, mutant.to_dict(), good_test)
    assert status_ok == "KILLED"


def test_verifier_rejects_timeout_as_verified_assertion_kill(tmp_path: Path):
    target = tmp_path / "stepper.py"
    tests = tmp_path / "test_stepper.py"
    target.write_text(
        "def walk(n: int) -> int:\n"
        "    steps = 0\n"
        "    while n > 0:\n"
        "        n -= 1\n"
        "        steps += 1\n"
        "    return steps\n",
        encoding="utf-8",
    )
    tests.write_text("from stepper import walk\ndef test_w():\n    assert walk(0) == 0\n", encoding="utf-8")

    # Mutating n -= 1 to n += 1 causes infinite loop when walk(2) is called
    mutant = MutantResult(
        id=1,
        file="stepper.py",
        line=4,
        col=8,
        function="<module>.walk",
        category="AugAssign",
        name="AugAssign: '-=' -> '+='",
        original_code="n -= 1",
        mutated_code="n += 1",
        status="SURVIVED",
        duration_ms=10.0,
        pitfall_hint="loop direction",
    )
    loop_test = "def test_loop():\n    from stepper import walk\n    assert walk(2) == 2\n"
    status, _ = _sandbox_verify_with_observation(target, tests, mutant.to_dict(), loop_test)
    assert status == "MUTANT_TIMEOUT"


def test_langgraph_invokes_tools_and_classifies_equivalent_mutant(tmp_path: Path):
    target = tmp_path / "eq.py"
    tests = tmp_path / "test_eq.py"
    target.write_text(
        "def clamp(x: int) -> int:\n"
        "    if False:\n"
        "        return 999\n"
        "    return x\n",
        encoding="utf-8",
    )
    tests.write_text("from eq import clamp\ndef test_c():\n    assert clamp(5) == 5\n", encoding="utf-8")

    # Mutate `return 999` -> `return None` inside unreachable `if False:` block
    mutant = MutantResult(
        id=1,
        file="eq.py",
        line=3,
        col=8,
        function="<module>.clamp",
        category="ControlFlow",
        name="Return: replace value with None",
        original_code="return 999",
        mutated_code="return None",
        status="SURVIVED",
        duration_ms=5.0,
        pitfall_hint="unreachable return",
    )
    initial_test = "def test_placeholder():\n    from eq import clamp\n    result = clamp(1)\n    assert result is not None\n"
    res = resolve_mutant_agentically(
        abs_target=target,
        abs_tests=tests,
        mutant=mutant,
        source_code=target.read_text(encoding="utf-8"),
        initial_test_code=initial_test,
        provider="heuristic",
        max_iters=2,
    )

    assert "ast_context_tool" in res.tools_invoked
    assert "differential_probe_tool" in res.tools_invoked
    assert "sandbox_verify_tool" in res.tools_invoked
    assert res.verified is False
    assert res.likely_equivalent is True
