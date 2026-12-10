from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.ai.pitfall_generator import AIPitfallReport
    from src.core.engine import MutationRunSummary


def generate_json_report(
    summary: MutationRunSummary,
    output_path: str | Path = "mutation_report.json",
    ai_report: AIPitfallReport | None = None,
) -> str:
    """Write structured JSON telemetry for CI/CD, benchmarking, and dashboards."""
    payload: dict[str, Any] = {
        "schema_version": "2.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": summary.to_dict(),
        "ai_pitfalls": ai_report.to_dict() if ai_report is not None else None,
    }
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return str(out)
