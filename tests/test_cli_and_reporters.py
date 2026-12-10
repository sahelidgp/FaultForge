import json
from pathlib import Path

from src.cli import main as cli_main
from src.reporters.html_report import generate_report


def test_html_report_escapes_html_tags(tmp_path: Path):
    out_html = tmp_path / "report.html"
    results = [
        {
            "id": 1,
            "file": "<script>alert(1)</script>.py",
            "line": 1,
            "function": "<module>",
            "name": "Boundary: '>' -> '>='",
            "original_code": "x > 0",
            "mutated_code": "x >= 0",
            "status": "SURVIVED",
            "reason": "Missing <0> test",
        }
    ]
    generate_report("<img src=x>", results, output_path=out_html, auto_open=False)
    content = out_html.read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in content
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in content


def test_cli_end_to_end_with_quality_gate(tmp_path: Path):
    target = tmp_path / "logic.py"
    tests = tmp_path / "test_logic.py"
    target.write_text("def check(x):\n    return x > 10\n", encoding="utf-8")
    tests.write_text("from logic import check\ndef test_c():\n    assert check(20) is True\n", encoding="utf-8")

    html_out = tmp_path / "out.html"
    json_out = tmp_path / "out.json"

    rc = cli_main(
        [
            "--target",
            str(target),
            "--tests",
            str(tests),
            "--ai-pitfalls",
            "--ai-provider",
            "heuristic",
            "--html-out",
            str(html_out),
            "--json-out",
            str(json_out),
            "--no-open",
            "--min-score",
            "99",
        ]
    )
    # Weak test leaves boundary mutant alive -> fails min-score 99 gate cleanly with exit code 2
    assert rc == 2
    assert html_out.exists()
    data = json.loads(json_out.read_text(encoding="utf-8"))
    assert data["schema_version"] == "2.0"
    assert data["ai_pitfalls"]["tests_verified_kills"] >= 1
