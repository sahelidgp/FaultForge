from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from src.ai.pitfall_generator import generate_pitfall_report
from src.core.engine import execute_mutation_suite


def run_benchmark(
    target_path: str | Path = "examples/order_pricing/pricing_engine.py",
    tests_path: str | Path = "examples/order_pricing/test_pricing_engine.py",
    workers: int = 4,
    ai_provider: str = "auto",
    output_json: str | Path = "benchmark_report.json",
) -> dict[str, Any]:
    """Benchmark sequential vs. parallel execution and Single-Pass vs. Agentic AI lift."""
    seq_summary = execute_mutation_suite(
        target_path=target_path,
        tests_path=tests_path,
        workers=1,
        coverage_filter=False,
    )
    par_summary = execute_mutation_suite(
        target_path=target_path,
        tests_path=tests_path,
        workers=workers,
        coverage_filter=True,
    )
    single_ai = generate_pitfall_report(
        target_path=target_path,
        tests_path=tests_path,
        summary=par_summary,
        provider=ai_provider,
        verify_tests=True,
        ai_mode="single",
    )
    agentic_ai = generate_pitfall_report(
        target_path=target_path,
        tests_path=tests_path,
        summary=par_summary,
        provider=ai_provider,
        verify_tests=True,
        ai_mode="agentic",
        max_agent_iters=3,
    )

    speedup = (
        seq_summary.total_duration_s / par_summary.total_duration_s
        if par_summary.total_duration_s > 0
        else 1.0
    )

    report = {
        "target": str(target_path),
        "tests": str(tests_path),
        "baseline_sequential": {
            "workers": 1,
            "coverage_filter": False,
            "duration_s": round(seq_summary.total_duration_s, 3),
            "mutants_per_sec": round(seq_summary.mutants_per_sec, 2),
        },
        "optimized_parallel": {
            "workers": par_summary.workers,
            "coverage_filter": True,
            "duration_s": round(par_summary.total_duration_s, 3),
            "mutants_per_sec": round(par_summary.mutants_per_sec, 2),
            "speedup_factor": round(speedup, 2),
        },
        "quality_metrics": {
            "total_mutants": par_summary.total_mutants,
            "line_coverage_pct": round(par_summary.line_coverage_pct, 2),
            "mutation_score_pct": round(par_summary.mutation_score, 2),
            "blind_spot_gap_pct": round(par_summary.coverage_vs_mutation_gap, 2),
            "killed": par_summary.killed,
            "timed_out": par_summary.timed_out,
            "survived": par_summary.survived,
            "no_coverage": par_summary.no_coverage,
        },
        "ai_single_pass": {
            "provider": single_ai.provider_used,
            "model": single_ai.model_name,
            "pitfalls_generated": single_ai.total_pitfalls,
            "verified_kills": single_ai.tests_verified_kills,
            "lifted_mutation_score_pct": round(single_ai.estimated_lifted_score, 2),
            "score_lift_pct": round(single_ai.estimated_lifted_score - par_summary.mutation_score, 2),
        },
        "ai_agentic_loop": {
            "provider": agentic_ai.provider_used,
            "model": agentic_ai.model_name,
            "pitfalls_generated": agentic_ai.total_pitfalls,
            "verified_kills": agentic_ai.tests_verified_kills,
            "self_healed_kills": agentic_ai.self_healed_kills,
            "likely_equivalent": agentic_ai.likely_equivalent_count,
            "total_agent_iterations": agentic_ai.agent_iterations_total,
            "lifted_mutation_score_pct": round(agentic_ai.estimated_lifted_score, 2),
            "effective_mutation_score_pct": round(agentic_ai.effective_lifted_score, 2),
            "score_lift_pct": round(agentic_ai.estimated_lifted_score - par_summary.mutation_score, 2),
            "agentic_advantage_kills": agentic_ai.tests_verified_kills - single_ai.tests_verified_kills,
        },
    }

    out = Path(output_json)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report
