from pathlib import Path

from src.ai.agentic_loop import (
    _differential_probe_search,
    _sandbox_verify_with_observation,
    extract_function_context,
    resolve_mutant_agentically,
)
from src.core.engine import MutantResult, classify_pytest_failure, run_tests_detailed


def test_classify_pytest_failure_distinguishes_errors_from_assertion_kills(tmp_path: Path):
    assert classify_pytest_failure(0, False, "") == "NONE"
    assert classify_pytest_failure(1, True, "") == "TIMEOUT"
    assert classify_pytest_failure(5, False, "no tests ran") == "NO_TESTS"
    assert classify_pytest_failure(2, False, "SyntaxError: invalid syntax") == "SYNTAX_ERROR"
    assert classify_pytest_failure(1, False, "ImportError: cannot import name 'x'") == "IMPORT_ERROR"
    assert classify_pytest_failure(2, False, "ERROR collecting test_x.py") == "COLLECTION_ERROR"
    assert classify_pytest_failure(1, False, "E   AssertionError: assert 1 == 2") == "ASSERTION_FAILURE"
    assert classify_pytest_failure(1, False, ">   assert 1 == 2\nE   assert 1 == 2") == "ASSERTION_FAILURE"
    assert classify_pytest_failure(1, False, "E   ValueError: unrelated crash") == "RUNTIME_EXCEPTION"
    # Regression: `assert` in the failing source line must NOT mask a ValueError
    assert (
        classify_pytest_failure(1, False, ">   assert calculate(10) == 20\nE   ValueError: bad input")
        == "RUNTIME_EXCEPTION"
    )

    # Real pytest subprocess verification of ValueError raised inside an assert expression
    test_file = tmp_path / "test_value_err_in_assert.py"
    test_file.write_text(
        "def calculate(x):\n"
        "    raise ValueError('bad input')\n\n"
        "def test_calc():\n"
        "    assert calculate(10) == 20\n",
        encoding="utf-8",
    )
    outcome = run_tests_detailed(test_file, timeout=10.0, cwd=tmp_path)
    assert outcome.passed is False
    assert outcome.failure_kind == "RUNTIME_EXCEPTION"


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


def test_differential_probe_preserves_tuple_return_types(tmp_path: Path):
    source_code = "def pair(x: int) -> tuple[int, int]:\n    return (x, x + 1)\n"
    target = tmp_path / "pair_mod.py"
    tests = tmp_path / "test_pair_mod.py"
    target.write_text(source_code, encoding="utf-8")
    tests.write_text("from pair_mod import pair\ndef test_p():\n    assert pair(0) is not None\n", encoding="utf-8")

    mutant = MutantResult(
        id=1,
        file="pair_mod.py",
        line=2,
        col=15,
        function="<module>.pair",
        category="Arithmetic",
        name="Arithmetic: '+' -> '-'",
        original_code="x + 1",
        mutated_code="x - 1",
        status="SURVIVED",
        duration_ms=5.0,
        pitfall_hint="tuple return",
    )
    fn_ctx = extract_function_context(source_code, "pair")
    code, probes = _differential_probe_search(
        source_code=source_code,
        mutant_dict=mutant.to_dict(),
        fn_ctx=fn_ctx,
        mod_name="pair_mod",
        fn_name="pair",
    )
    assert probes >= 1
    assert code is not None
    assert "== (" in code
    status, _ = _sandbox_verify_with_observation(target, tests, mutant.to_dict(), code)
    assert status == "KILLED"


def test_runtime_exception_attribution_checks_raising_frame(tmp_path: Path):
    source_code = (
        "def safe_div(a: int, b: int) -> float:\n"
        "    if b == 0:\n"
        "        return 0.0\n"
        "    return a / b\n\n"
        "def helper_bad():\n"
        "    raise ValueError('unrelated helper error')\n"
    )
    target = tmp_path / "div_mod.py"
    tests = tmp_path / "test_div_mod.py"
    target.write_text(source_code, encoding="utf-8")
    tests.write_text("from div_mod import safe_div\ndef test_d():\n    assert safe_div(4, 2) == 2.0\n", encoding="utf-8")

    # Mutate `b == 0` -> `b != 0` so safe_div(4, 0) executes `a / b` and raises ZeroDivisionError inside safe_div
    mutant = MutantResult(
        id=1,
        file="div_mod.py",
        line=2,
        col=7,
        function="<module>.safe_div",
        category="Comparison",
        name="Comparison: '==' -> '!='",
        original_code="b == 0",
        mutated_code="b != 0",
        status="SURVIVED",
        duration_ms=5.0,
        pitfall_hint="zero guard",
    )

    # 1. Runtime error raised in test file / helper_bad (NOT inside safe_div) must be rejected
    unrelated_test = (
        "def test_unrelated_exc():\n"
        "    from div_mod import safe_div, helper_bad\n"
        "    if safe_div(4, 2) == 0.0:\n"
        "        helper_bad()\n"
    )
    status_bad, _ = _sandbox_verify_with_observation(target, tests, mutant.to_dict(), unrelated_test)
    assert status_bad == "INVALID_FAILURE"

    # 2. ZeroDivisionError raised directly inside mutated safe_div is attributed and accepted
    target_fault_test = (
        "def test_div_zero():\n"
        "    from div_mod import safe_div\n"
        "    assert safe_div(4, 0) == 0.0\n"
    )
    status_good, obs_good = _sandbox_verify_with_observation(target, tests, mutant.to_dict(), target_fault_test)
    assert status_good == "KILLED"
    assert "div_mod.py:" in obs_good
    assert "in safe_div" in obs_good
