from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from src.ai.pitfall_generator import generate_pitfall_report
from src.core.benchmark import run_benchmark
from src.core.engine import execute_mutation_suite
from src.reporters.console import print_failure, print_info, print_success, print_summary_table
from src.reporters.html_report import generate_report
from src.reporters.json_report import generate_json_report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="faultforge",
        description="FaultForge v3.0 — Sandboxed AST Mutation Testing & AI Pitfall Automation",
    )
    parser.add_argument("--target", help="Python source file or directory to mutate")
    parser.add_argument("--tests", help="Pytest test file or directory")
    parser.add_argument("--workers", type=int, default=None, help="Parallel sandbox workers (default: auto)")
    parser.add_argument("--timeout", type=float, default=None, help="Per-mutant timeout in seconds")
    parser.add_argument(
        "--no-coverage-filter",
        action="store_true",
        help="Run pytest even on mutants located on uncovered lines",
    )
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.0,
        help="CI quality gate: exit non-zero if mutation score is below threshold",
    )
    parser.add_argument(
        "--ai-pitfalls",
        action="store_true",
        help="Run AI-automated pitfall generation and kill-test synthesis",
    )
    parser.add_argument(
        "--ai-provider",
        choices=["auto", "gemini", "ollama", "heuristic", "openai"],
        default="auto",
        help="AI backend (default: auto uses free Gemini/Ollama or offline agent)",
    )
    parser.add_argument(
        "--ai-mode",
        choices=["agentic", "single"],
        default="agentic",
        help="Use multi-step self-healing agentic loop or single-pass generation (default: agentic)",
    )
    parser.add_argument(
        "--agent-max-iters",
        type=int,
        default=3,
        help="Max Plan->Verify->Refine iterations per mutant in agentic mode (default: 3)",
    )
    parser.add_argument(
        "--no-verify-ai-tests",
        action="store_true",
        help="Skip sandbox verification of AI-generated kill-tests",
    )
    parser.add_argument(
        "--write-ai-tests",
        default=None,
        help="Write valid AI-generated pytest remediations to a file",
    )
    parser.add_argument(
        "--html-out",
        default="mutation_report.html",
        help="Output path for HTML dashboard",
    )
    parser.add_argument(
        "--json-out",
        default="mutation_report.json",
        help="Output path for structured JSON report",
    )
    parser.add_argument(
        "--no-open",
        action="store_true",
        help="Do not open the HTML report in a browser automatically",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="Run sequential vs. parallel + AI-lift benchmark and output benchmark_report.json",
    )
    parser.add_argument(
        "--ui",
        action="store_true",
        help="Launch the interactive FastAPI Web UI studio (http://127.0.0.1:8000)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for the FastAPI Web UI server (default: 8000)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.ui:
        import webbrowser
        from src.api import start_ui_server

        url = f"http://127.0.0.1:{args.port}"
        print_info(f"Starting FaultForge FastAPI Web UI at {url} ...")
        if not args.no_open and not os.environ.get("CI"):
            webbrowser.open(url)
        start_ui_server(host="127.0.0.1", port=args.port)
        return 0

    if args.benchmark:
        target = args.target or "examples/order_pricing/pricing_engine.py"
        tests = args.tests or "examples/order_pricing/test_pricing_engine.py"
        print_info(f"Running FaultForge benchmark on {target} with {args.workers or 4} workers...")
        bench = run_benchmark(
            target_path=target,
            tests_path=tests,
            workers=args.workers or 4,
            ai_provider=args.ai_provider,
        )
        print(json.dumps(bench, indent=2))
        print_success("Benchmark saved to benchmark_report.json")
        return 0

    if not args.target or not args.tests:
        parser.error("--target and --tests are required unless --benchmark or --ui is specified.")

    if not Path(args.target).exists() or not Path(args.tests).exists():
        print_failure("Error: Target or Test path not found.")
        return 1

    print_info("Starting FaultForge v3.0 (Sandboxed Parallel Mutation Engine)...")
    try:
        summary = execute_mutation_suite(
            target_path=args.target,
            tests_path=args.tests,
            workers=args.workers,
            timeout=args.timeout,
            coverage_filter=not args.no_coverage_filter,
            progress_cb=print_info,
        )
    except Exception as exc:
        print_failure(str(exc))
        return 1

    ai_report = None
    if args.ai_pitfalls:
        print_info(
            f"Running AI pitfall generator (mode={args.ai_mode}, provider={args.ai_provider})..."
        )
        ai_report = generate_pitfall_report(
            target_path=args.target,
            tests_path=args.tests,
            summary=summary,
            provider=args.ai_provider,
            verify_tests=not args.no_verify_ai_tests,
            write_tests_path=args.write_ai_tests,
            ai_mode=args.ai_mode,
            max_agent_iters=args.agent_max_iters,
        )

    print_summary_table(summary, ai_report=ai_report)

    is_ci = bool(os.environ.get("CI"))
    html_path = generate_report(
        target_file=args.target,
        results=summary,
        output_path=args.html_out,
        ai_report=ai_report,
        auto_open=(not args.no_open and not is_ci),
    )
    json_path = generate_json_report(
        summary=summary,
        output_path=args.json_out,
        ai_report=ai_report,
    )
    print_success(f"HTML dashboard generated: {html_path}")
    print_success(f"JSON telemetry generated: {json_path}")

    if args.min_score > 0 and summary.mutation_score < args.min_score:
        print_failure(
            f"Quality gate failed: mutation score {summary.mutation_score:.1f}% "
            f"is below --min-score {args.min_score:.1f}%."
        )
        return 2

    return 0


if __name__ == "__main__":
    sys.exit(main())
