from __future__ import annotations

import html
import os
import re
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from src.ai.pitfall_generator import AIPitfallReport
    from src.core.engine import MutationRunSummary


def _score_style(score: float) -> tuple[str, str]:
    if score >= 80:
        return ("#2ea043", "Strong")
    if score >= 50:
        return ("#d29922", "Moderate")
    return ("#f85149", "Weak")


def _render_inline_code(text: str) -> str:
    """Escape HTML safely and render markdown backtick spans as <code> elements."""
    escaped = html.escape(text)
    return re.sub(r"`([^`]+)`", r'<code class="inline-code">\1</code>', escaped)


def generate_report(
    target_file: str,
    results: list[dict[str, Any]] | MutationRunSummary,
    output_path: str | Path = "mutation_report.html",
    ai_report: AIPitfallReport | None = None,
    auto_open: bool = False,
) -> str:
    """Generate an interactive, XSS-safe HTML dashboard for mutation and AI pitfall results."""
    if hasattr(results, "to_dict"):
        summary_dict = results.to_dict()
        mutant_rows = summary_dict["results"]
        total_mutations = summary_dict["total_mutants"]
        killed_count = summary_dict["killed"] + summary_dict["timed_out"]
        survived_count = summary_dict["survived"]
        nocov_count = summary_dict["no_coverage"]
        mutation_score = summary_dict["mutation_score"]
        line_cov = summary_dict["line_coverage_pct"]
        gap = summary_dict["coverage_vs_mutation_gap"]
        duration_s = summary_dict["total_duration_s"]
        throughput = summary_dict["mutants_per_sec"]
        cat_breakdown = summary_dict["category_breakdown"]
    else:
        mutant_rows = list(results)
        total_mutations = len(mutant_rows)
        killed_count = sum(1 for r in mutant_rows if r.get("status") in ("KILLED", "TIMEOUT"))
        survived_count = sum(1 for r in mutant_rows if r.get("status") == "SURVIVED")
        nocov_count = sum(1 for r in mutant_rows if r.get("status") == "NO_COVERAGE")
        mutation_score = round((killed_count / total_mutations) * 100.0, 1) if total_mutations > 0 else 100.0
        line_cov = 0.0
        gap = 0.0
        duration_s = 0.0
        throughput = 0.0
        cat_breakdown = {}

    status_color, score_label = _score_style(mutation_score)

    insight_html = ""
    if survived_count > 0 or nocov_count > 0:
        insight_html = (
            f'<div class="insight-box">'
            f"<strong>Test Blind-Spot Detected:</strong> {survived_count} mutant(s) survived and "
            f"{nocov_count} had no test coverage. Line coverage ({line_cov:.1f}%) overstates actual "
            f"fault-detection ({mutation_score:.1f}%) by <strong>{gap:+.1f}%</strong>."
            f"</div>"
        )

    cat_bars_html = ""
    if cat_breakdown:
        bars = []
        for cat, counts in sorted(cat_breakdown.items()):
            tot = max(1, counts.get("total", 0))
            caught = counts.get("killed", 0) + counts.get("timeout", 0)
            pct = int(round((caught / tot) * 100))
            bars.append(
                f'<div class="cat-row">'
                f'<span class="cat-name">{html.escape(cat)}</span>'
                f'<div class="cat-bar-bg"><div class="cat-bar-fill" style="width:{pct}%"></div></div>'
                f'<span class="cat-val">{caught}/{tot} ({pct}%)</span>'
                f"</div>"
            )
        cat_bars_html = (
            '<div class="details-section" style="margin-bottom:24px;">'
            '<div class="details-header">Mutation Kill Rate by Operator Category</div>'
            f'<div class="cat-grid">{"".join(bars)}</div>'
            "</div>"
        )

    row_fragments: list[str] = []
    for res in mutant_rows:
        status = str(res.get("status", "UNKNOWN"))
        badge_map = {
            "KILLED": "status-killed",
            "TIMEOUT": "status-timeout",
            "SURVIVED": "status-survived",
            "NO_COVERAGE": "status-nocov",
            "ERROR": "status-survived",
        }
        badge_class = badge_map.get(status, "status-survived")
        loc = f"{res.get('file', target_file)}:{res.get('line', '-')}"
        fn_name = str(res.get("function", "<module>"))
        orig_c = str(res.get("original_code", ""))
        mut_c = str(res.get("mutated_code", ""))
        diff_html = ""
        if orig_c or mut_c:
            diff_html = (
                f'<div class="diff-line">'
                f'<span class="diff-orig">- {html.escape(orig_c)}</span>'
                f'<span class="diff-mut">+ {html.escape(mut_c)}</span>'
                f"</div>"
            )
        reason_html = ""
        if res.get("reason"):
            reason_html = f'<div class="reason-text">{html.escape(str(res["reason"]))}</div>'

        row_fragments.append(
            f'<tr data-status="{html.escape(status)}">'
            f"<td>#{html.escape(str(res.get('id', '')))}</td>"
            f'<td><span class="loc-pill">{html.escape(loc)}</span>'
            f'<div class="reason-text">{html.escape(fn_name)}</div></td>'
            f"<td><span class=\"code-block\">{html.escape(str(res.get('name', '')))}</span>"
            f"{diff_html}{reason_html}</td>"
            f'<td><span class="status-badge {badge_class}">{html.escape(status)}</span></td>'
            f"</tr>"
        )

    ai_section_html = ""
    if ai_report is not None:
        pit_cards: list[str] = []
        for p in ai_report.pitfalls:
            sev_cls = f"sev-{p.severity.lower()}"
            verify_badge = ""
            if p.verified_kill is True:
                heal_tag = " (SELF-HEALED)" if getattr(p, "self_healed", False) else ""
                verify_badge = f'<span class="status-badge status-killed">VERIFIED KILL{heal_tag}</span>'
            elif getattr(p, "likely_equivalent", False):
                verify_badge = '<span class="status-badge status-timeout">LIKELY EQUIVALENT</span>'
            elif p.verified_kill is False:
                verify_badge = '<span class="status-badge status-nocov">UNVERIFIED</span>'
            trace_html = ""
            agent_trace = getattr(p, "agent_trace", [])
            if agent_trace:
                steps_txt = " &rarr; ".join(
                    f"Iter {s.get('iteration')}: {html.escape(str(s.get('strategy')))} [{html.escape(str(s.get('outcome')))}]"
                    for s in agent_trace
                )
                trace_html = f'<div class="reason-text">Agent Trace: {steps_txt}</div>'
            pit_cards.append(
                f'<div class="pitfall-card">'
                f'<div class="pitfall-head">'
                f'<span class="sev-badge {sev_cls}">{html.escape(p.severity)}</span>'
                f"<strong>{_render_inline_code(p.title)}</strong>"
                f'<span class="loc-pill">{html.escape(p.file)}:{p.line}</span>'
                f"{verify_badge}"
                f"</div>"
                f'<p class="pitfall-desc">{_render_inline_code(p.description)}</p>'
                f"{trace_html}"
                f'<pre class="code-pre"><code>{html.escape(p.remediation_test)}</code></pre>'
                f"</div>"
            )
        ai_section_html = (
            '<div class="details-section" style="margin-top:24px;">'
            f'<div class="details-header">AI Automated Pitfalls &amp; Verified Kill-Tests '
            f'({html.escape(ai_report.provider_used)}/{html.escape(ai_report.ai_mode)} | '
            f'{ai_report.tests_verified_kills}/{ai_report.tests_generated} verified, '
            f'{ai_report.self_healed_kills} self-healed, {ai_report.likely_equivalent_count} equiv | '
            f'Lifted: {ai_report.estimated_lifted_score:.1f}%)</div>'
            f'<div class="pitfall-list">{"".join(pit_cards) if pit_cards else "<p style=\'padding:16px\'>No pitfalls detected.</p>"}</div>'
            "</div>"
        )

    safe_target = html.escape(str(target_file))
    html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>FaultForge Report | {safe_target}</title>
<style>
:root {{
    --bg: #0d1117;
    --card-bg: #161b22;
    --border: #30363d;
    --text-main: #c9d1d9;
    --text-muted: #8b949e;
    --green: #2ea043;
    --red: #f85149;
    --yellow: #d29922;
    --blue: #58a6ff;
}}
body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    background-color: var(--bg);
    color: var(--text-main);
    padding: 32px;
    margin: 0;
    display: flex;
    justify-content: center;
}}
.dashboard {{ width: 100%; max-width: 1080px; }}
.header {{
    display: flex; justify-content: space-between; align-items: flex-end;
    border-bottom: 1px solid var(--border); padding-bottom: 14px; margin-bottom: 24px;
}}
.header h1 {{ margin: 0; font-size: 22px; }}
.meta {{ color: var(--text-muted); font-size: 13px; }}
.metrics-grid {{
    display: grid; grid-template-columns: repeat(6, 1fr); gap: 12px; margin-bottom: 20px;
}}
.metric-card {{
    background: var(--card-bg); border: 1px solid var(--border);
    border-radius: 8px; padding: 16px; text-align: center;
}}
.metric-value {{ font-size: 26px; font-weight: 700; margin: 8px 0 2px 0; }}
.metric-label {{ font-size: 11px; color: var(--text-muted); text-transform: uppercase; letter-spacing: 0.7px; }}
.score-card {{ border-color: {status_color}; box-shadow: 0 0 14px {status_color}25; }}
.score-card .metric-value {{ color: {status_color}; }}
.insight-box {{
    margin-bottom: 20px; padding: 14px 16px; border: 1px solid var(--yellow);
    border-radius: 8px; background: #161b22; font-size: 14px;
}}
.details-section {{
    background: var(--card-bg); border: 1px solid var(--border);
    border-radius: 8px; overflow: hidden;
}}
.details-header {{
    background: #010409; padding: 12px 18px; font-weight: 600; font-size: 14px;
    border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center;
}}
.filter-bar button {{
    background: #21262d; color: var(--text-main); border: 1px solid var(--border);
    border-radius: 6px; padding: 4px 10px; font-size: 12px; cursor: pointer; margin-left: 6px;
}}
.filter-bar button.active {{ border-color: var(--blue); color: var(--blue); }}
table {{ width: 100%; border-collapse: collapse; }}
th, td {{ padding: 11px 16px; border-bottom: 1px solid var(--border); font-size: 13px; text-align: left; vertical-align: top; }}
th {{ color: var(--text-muted); font-weight: 600; }}
.code-block {{
    background: #0d1117; padding: 3px 7px; border-radius: 4px;
    font-family: ui-monospace, SFMono-Regular, monospace; color: #ff7b72; border: 1px solid var(--border);
}}
.diff-line {{ margin-top: 6px; font-family: ui-monospace, monospace; font-size: 12px; display: flex; gap: 10px; flex-wrap: wrap; }}
.diff-orig {{ color: #ffa198; background: #49020255; padding: 2px 6px; border-radius: 4px; }}
.diff-mut {{ color: #7ee787; background: #0f532355; padding: 2px 6px; border-radius: 4px; }}
.loc-pill {{ font-family: monospace; font-size: 12px; color: var(--blue); }}
.reason-text {{ color: var(--text-muted); font-size: 12px; margin-top: 4px; }}
.status-badge {{ padding: 3px 9px; border-radius: 12px; font-size: 11px; font-weight: 700; display: inline-block; }}
.status-killed {{ background: var(--green); color: #fff; }}
.status-timeout {{ background: #1f6feb; color: #fff; }}
.status-survived {{ background: var(--red); color: #fff; }}
.status-nocov {{ background: var(--yellow); color: #0d1117; }}
.cat-grid {{ padding: 14px 18px; display: grid; gap: 10px; }}
.cat-row {{ display: grid; grid-template-columns: 140px 1fr 110px; align-items: center; gap: 12px; font-size: 13px; }}
.cat-bar-bg {{ height: 10px; background: #0d1117; border-radius: 6px; overflow: hidden; border: 1px solid var(--border); }}
.cat-bar-fill {{ height: 100%; background: var(--green); }}
.cat-val {{ text-align: right; color: var(--text-muted); font-family: monospace; }}
.pitfall-list {{ padding: 16px; display: grid; gap: 14px; }}
.pitfall-card {{ border: 1px solid var(--border); border-radius: 8px; padding: 14px; background: #0d1117; }}
.pitfall-head {{ display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }}
.pitfall-desc {{ margin: 8px 0; font-size: 13px; color: var(--text-muted); }}
.code-pre {{ margin: 8px 0 0 0; padding: 10px; background: #161b22; border: 1px solid var(--border); border-radius: 6px; overflow-x: auto; font-size: 12px; }}
.inline-code {{ background: #161b22; border: 1px solid var(--border); border-radius: 4px; padding: 1px 5px; font-family: ui-monospace, monospace; color: #79c0ff; font-size: 90%; }}
.sev-badge {{ padding: 2px 7px; border-radius: 4px; font-size: 11px; font-weight: 700; }}
.sev-high {{ background: #f8514933; color: #ff7b72; border: 1px solid #f85149; }}
.sev-medium {{ background: #d2992233; color: #e3b341; border: 1px solid #d29922; }}
.sev-low {{ background: #58a6ff33; color: #79c0ff; border: 1px solid #58a6ff; }}
@media (max-width: 900px) {{ .metrics-grid {{ grid-template-columns: repeat(2, 1fr); }} }}
</style>
</head>
<body>
<div class="dashboard">
<div class="header">
    <h1>FaultForge Mutation &amp; Pitfall Dashboard</h1>
    <div class="meta">
        Target: <strong>{safe_target}</strong> |
        Generated: {datetime.now().strftime("%Y-%m-%d %H:%M")} |
        Runtime: {duration_s:.2f}s ({throughput:.2f} mutants/s)
    </div>
</div>

<div class="metrics-grid">
    <div class="metric-card score-card">
        <div class="metric-label">Mutation Score ({score_label})</div>
        <div class="metric-value">{mutation_score:.1f}%</div>
    </div>
    <div class="metric-card">
        <div class="metric-label">Line Coverage</div>
        <div class="metric-value" style="color: var(--blue);">{line_cov:.1f}%</div>
    </div>
    <div class="metric-card">
        <div class="metric-label">Blind-Spot Gap</div>
        <div class="metric-value" style="color: var(--yellow);">{gap:+.1f}%</div>
    </div>
    <div class="metric-card">
        <div class="metric-label">Total Mutants</div>
        <div class="metric-value">{total_mutations}</div>
    </div>
    <div class="metric-card">
        <div class="metric-label">Killed / Timeout</div>
        <div class="metric-value" style="color: var(--green);">{killed_count}</div>
    </div>
    <div class="metric-card">
        <div class="metric-label">Survived / Uncov</div>
        <div class="metric-value" style="color: var(--red);">{survived_count + nocov_count}</div>
    </div>
</div>

{insight_html}
{cat_bars_html}

<div class="details-section">
    <div class="details-header">
        <span>Detailed Mutant Execution Log</span>
        <div class="filter-bar">
            <button class="active" onclick="filterRows('ALL', this)">All</button>
            <button onclick="filterRows('SURVIVED', this)">Survived</button>
            <button onclick="filterRows('NO_COVERAGE', this)">Uncovered</button>
            <button onclick="filterRows('KILLED', this)">Killed</button>
        </div>
    </div>
    <table>
        <thead>
            <tr>
                <th>ID</th>
                <th>Location &amp; Scope</th>
                <th>Mutation &amp; Pitfall Insight</th>
                <th>Status</th>
            </tr>
        </thead>
        <tbody id="mutant-tbody">
            {"".join(row_fragments)}
        </tbody>
    </table>
</div>

{ai_section_html}

</div>
<script>
function filterRows(status, btn) {{
    document.querySelectorAll('.filter-bar button').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    document.querySelectorAll('#mutant-tbody tr').forEach(tr => {{
        tr.style.display = (status === 'ALL' || tr.dataset.status === status) ? '' : 'none';
    }});
}}
</script>
</body>
</html>
"""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html_content, encoding="utf-8")

    if auto_open:
        webbrowser.open(f"file://{os.path.abspath(str(out))}")

    return str(out)
