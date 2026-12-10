from pathlib import Path

from src.ai.pitfall_generator import generate_pitfall_report, resolve_ai_provider
from src.core.engine import execute_mutation_suite


def test_ai_pitfall_generator_detects_semantic_and_kills_survived_mutants(tmp_path: Path):
    target = tmp_path / "sample.py"
    tests = tmp_path / "test_sample.py"
    target.write_text(
        "def is_adult(age):\n"
        "    return age > 18\n\n"
        "def append_item(val, bucket=[]):\n"
        "    bucket.append(val)\n"
        "    return bucket\n",
        encoding="utf-8",
    )
    tests.write_text(
        "from sample import is_adult, append_item\n"
        "def test_adult():\n"
        "    assert is_adult(25) is True\n"
        "    assert is_adult(10) is False\n"
        "def test_append():\n"
        "    assert append_item(1, []) == [1]\n",
        encoding="utf-8",
    )

    summary = execute_mutation_suite(target, tests, workers=2)
    out_tests = tmp_path / "test_ai_remediation.py"
    ai_report = generate_pitfall_report(
        target_path=target,
        tests_path=tests,
        summary=summary,
        provider="heuristic",
        verify_tests=True,
        write_tests_path=out_tests,
        ai_mode="agentic",
        max_agent_iters=3,
    )

    assert ai_report.provider_used == "heuristic"
    assert ai_report.ai_mode == "agentic"
    assert any(p.category == "MutableDefault" for p in ai_report.pitfalls)
    assert ai_report.tests_verified_kills >= 1
    assert ai_report.estimated_lifted_score > summary.mutation_score
    assert out_tests.exists()


def test_agentic_loop_mines_large_branch_constants_missed_by_single_pass(tmp_path: Path):
    target = tmp_path / "risk.py"
    tests = tmp_path / "test_risk.py"
    target.write_text(
        "def approve(amount: float, retries: int, mismatch: bool) -> str:\n"
        "    if amount > 5000.0 and mismatch:\n"
        "        return 'BLOCK'\n"
        "    if retries >= 3:\n"
        "        return 'REVIEW'\n"
        "    return 'ALLOW'\n",
        encoding="utf-8",
    )
    tests.write_text(
        "from risk import approve\n"
        "def test_basic():\n"
        "    assert approve(6000.0, 0, True) == 'BLOCK'\n"
        "    assert approve(50.0, 0, False) == 'ALLOW'\n",
        encoding="utf-8",
    )

    summary = execute_mutation_suite(target, tests, workers=2)
    single = generate_pitfall_report(target, tests, summary, provider="heuristic", ai_mode="single")
    agentic = generate_pitfall_report(
        target, tests, summary, provider="heuristic", ai_mode="agentic", max_agent_iters=3
    )

    assert agentic.tests_verified_kills >= single.tests_verified_kills
    assert agentic.tests_verified_kills >= 2


def test_auto_provider_never_picks_paid_openai_by_default(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dummy-paid")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    provider, _ = resolve_ai_provider("auto")
    assert provider == "heuristic"
