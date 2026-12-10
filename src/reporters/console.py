from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.ai.pitfall_generator import AIPitfallReport
    from src.core.engine import MutationRunSummary


def print_success(msg: str) -> None:
    print(f"[+] {msg}")


def print_failure(msg: str) -> None:
    print(f"[!] {msg}")


def print_info(msg: str) -> None:
    print(f"[*] {msg}")


def print_summary_table(
    summary: MutationRunSummary,
    ai_report: AIPitfallReport | None = None,
) -> None:
    """Print an executive metrics summary to stdout."""
    print("\n" + "=" * 68)
    print(" FAULTFORGE MUTATION & PITFALL INTELLIGENCE SUMMARY")
    print("=" * 68)
    print(f" Target               : {summary.target}")
    print(f" Tests                : {summary.tests}")
    print(f" Line Coverage        : {summary.line_coverage_pct:.1f}%")
    print(f" Mutation Score       : {summary.mutation_score:.1f}% (Covered: {summary.covered_mutation_score:.1f}%)")
    print(f" Test Blind-Spot Gap  : {summary.coverage_vs_mutation_gap:+.1f}% (Line Coverage - Mutation Score)")
    print("-" * 68)
    print(
        f" Mutants: {summary.total_mutants} total | "
        f"{summary.killed} KILLED | {summary.timed_out} TIMEOUT | "
        f"{summary.survived} SURVIVED | {summary.no_coverage} NO_COVERAGE"
    )
    print(
        f" Throughput: {summary.mutants_per_sec:.2f} mutants/sec | "
        f"Duration: {summary.total_duration_s:.2f}s (workers={summary.workers})"
    )

    if summary.category_breakdown:
        print("-" * 68)
        print(f" {'Category':<16} {'Total':>6} {'Killed':>7} {'Survived':>9} {'Uncovered':>10}")
        for cat, counts in sorted(summary.category_breakdown.items()):
            caught = counts.get("killed", 0) + counts.get("timeout", 0)
            print(
                f" {cat:<16} {counts.get('total', 0):>6} {caught:>7} "
                f"{counts.get('survived', 0):>9} {counts.get('no_coverage', 0):>10}"
            )

    if ai_report is not None:
        print("-" * 68)
        print(
            f" AI Pitfall Engine    : {ai_report.provider_used} | mode={ai_report.ai_mode} ({ai_report.model_name})"
        )
        print(
            f" Pitfalls Generated   : {ai_report.total_pitfalls} "
            f"(HIGH={ai_report.high_severity}, MED={ai_report.medium_severity}, LOW={ai_report.low_severity})"
        )
        print(
            f" AI Kill-Tests        : {ai_report.tests_generated} generated, "
            f"{ai_report.tests_verified_kills} verified kills "
            f"(self-healed={ai_report.self_healed_kills}, likely_eq={ai_report.likely_equivalent_count})"
        )
        print(
            f" Lifted Mutation Score: {ai_report.estimated_lifted_score:.1f}% "
            f"(Effective excl. equiv: {ai_report.effective_lifted_score:.1f}%)"
        )
        if ai_report.generated_test_file:
            print(f" Remediation File     : {ai_report.generated_test_file}")

    print("=" * 68 + "\n")
