from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from src.ai.pitfall_generator import generate_pitfall_report
from src.core.engine import execute_mutation_suite

app = FastAPI(
    title="FaultForge API & Web UI",
    version="3.1.0",
    description="Sandboxed Python AST Mutation Testing with LangGraph Agentic AI",
)

SAMPLE_TARGET = '''def calculate_bulk_discount(unit_price: float, quantity: int, is_vip: bool = False) -> float:
    if quantity <= 0 or unit_price < 0:
        return 0.0
    discount_rate = 0.0
    if quantity >= 20:
        discount_rate = 0.20
    elif quantity >= 10:
        discount_rate = 0.10
    if is_vip and quantity >= 5:
        discount_rate += 0.15
    return round(unit_price * quantity * (1.0 - discount_rate), 2)
'''

SAMPLE_TESTS = '''from target_module import calculate_bulk_discount

def test_bulk_discount_paths():
    assert calculate_bulk_discount(10.0, 0) == 0.0
    assert calculate_bulk_discount(10.0, 25, is_vip=True) == 162.5
    assert calculate_bulk_discount(10.0, 12, is_vip=False) == 108.0
'''


class AnalyzeRequest(BaseModel):
    """Pydantic request schema for FastAPI mutation & LangGraph agent execution."""

    target_code: str = Field(..., min_length=1, description="Python source code to mutate")
    test_code: str = Field(..., min_length=1, description="Pytest test suite importing from target_module")
    ai_pitfalls: bool = True
    ai_mode: Literal["agentic", "single"] = "agentic"
    ai_provider: Literal["auto", "heuristic", "gemini", "ollama", "openai"] = "auto"
    max_agent_iters: int = Field(default=3, ge=1, le=5)
    workers: int = Field(default=2, ge=1, le=8)


@app.get("/api/health")
def health_check() -> dict[str, str]:
    return {"status": "ok", "version": "3.1.0", "agent_engine": "langgraph-stategraph"}


@app.post("/api/analyze")
def analyze_code(req: AnalyzeRequest) -> dict[str, Any]:
    """Run FaultForge mutation testing and LangGraph agentic pitfall synthesis in a sandbox."""
    with tempfile.TemporaryDirectory(prefix="faultforge_ui_") as tmp:
        ws = Path(tmp)
        target_file = ws / "target_module.py"
        test_file = ws / "test_target_module.py"
        target_file.write_text(req.target_code, encoding="utf-8")
        test_file.write_text(req.test_code, encoding="utf-8")

        try:
            summary = execute_mutation_suite(
                target_path=target_file,
                tests_path=test_file,
                workers=req.workers,
                coverage_filter=True,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        ai_report = None
        if req.ai_pitfalls:
            ai_report = generate_pitfall_report(
                target_path=target_file,
                tests_path=test_file,
                summary=summary,
                provider=req.ai_provider,
                verify_tests=True,
                ai_mode=req.ai_mode,
                max_agent_iters=req.max_agent_iters,
            )

        return {
            "summary": summary.to_dict(),
            "ai_pitfalls": ai_report.to_dict() if ai_report is not None else None,
        }


@app.get("/", response_class=HTMLResponse)
def web_ui() -> str:
    """Serve the interactive FaultForge FastAPI Web UI."""
    default_target = SAMPLE_TARGET.replace("</script>", "<\\/script>")
    default_tests = SAMPLE_TESTS.replace("</script>", "<\\/script>")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>FaultForge v3.1 | LangGraph + FastAPI Studio</title>
<style>
:root {{
    --bg: #0d1117; --card: #161b22; --border: #30363d;
    --text: #c9d1d9; --muted: #8b949e; --green: #2ea043;
    --red: #f85149; --yellow: #d29922; --blue: #58a6ff;
}}
* {{ box-sizing: border-box; }}
body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: var(--bg); color: var(--text); margin: 0; padding: 24px; }}
.wrap {{ max-width: 1180px; margin: 0 auto; }}
.top {{ display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid var(--border); padding-bottom: 14px; margin-bottom: 20px; flex-wrap: wrap; gap: 10px; }}
.top h1 {{ margin: 0; font-size: 22px; }}
.pill {{ font-size: 12px; padding: 4px 10px; border: 1px solid var(--border); border-radius: 999px; color: var(--blue); background: var(--card); }}
.editors {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 16px; }}
.panel {{ background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px; }}
.panel label {{ display: block; font-size: 12px; color: var(--muted); text-transform: uppercase; margin-bottom: 8px; font-weight: 600; }}
textarea {{ width: 100%; height: 240px; background: #0d1117; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 10px; font-family: ui-monospace, monospace; font-size: 13px; resize: vertical; }}
.controls {{ display: flex; gap: 12px; align-items: center; flex-wrap: wrap; margin-bottom: 20px; background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 12px 16px; }}
select, button {{ background: #21262d; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 8px 12px; font-size: 13px; cursor: pointer; }}
button.primary {{ background: var(--green); border-color: var(--green); color: #fff; font-weight: 600; }}
button.primary:disabled {{ opacity: 0.6; cursor: wait; }}
.cards {{ display: grid; grid-template-columns: repeat(5, 1fr); gap: 12px; margin-bottom: 20px; }}
.card {{ background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px; text-align: center; }}
.card .val {{ font-size: 26px; font-weight: 700; margin-top: 6px; }}
.card .lbl {{ font-size: 11px; color: var(--muted); text-transform: uppercase; }}
.results {{ display: grid; gap: 16px; }}
.item {{ background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px; }}
pre {{ background: #0d1117; border: 1px solid var(--border); border-radius: 6px; padding: 10px; overflow-x: auto; font-size: 12px; margin: 8px 0 0 0; }}
.badge {{ padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 700; margin-left: 8px; }}
.b-killed {{ background: var(--green); color: #fff; }}
.b-equiv {{ background: #1f6feb; color: #fff; }}
.b-unv {{ background: var(--yellow); color: #0d1117; }}
.err {{ color: var(--red); background: #49020255; border: 1px solid var(--red); padding: 12px; border-radius: 8px; display: none; margin-bottom: 16px; }}
@media (max-width: 850px) {{ .editors, .cards {{ grid-template-columns: 1fr; }} }}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div>
      <h1>FaultForge v3.1 Studio</h1>
      <span style="color:var(--muted);font-size:13px;">Sandboxed AST Mutation Testing + LangGraph Agentic AI (FastAPI UI)</span>
    </div>
    <span class="pill">LangGraph StateGraph &bull; 100% Free Stack</span>
  </div>

  <div class="editors">
    <div class="panel">
      <label>Target Python Module (<code>target_module.py</code>)</label>
      <textarea id="target-code">{default_target}</textarea>
    </div>
    <div class="panel">
      <label>Pytest Suite (<code>test_target_module.py</code>)</label>
      <textarea id="test-code">{default_tests}</textarea>
    </div>
  </div>

  <div class="controls">
    <label>AI Mode:
      <select id="ai-mode">
        <option value="agentic" selected>LangGraph Agentic Loop</option>
        <option value="single">Single-Pass</option>
      </select>
    </label>
    <label>Provider:
      <select id="ai-provider">
        <option value="auto" selected>Auto (Free Tier / Offline)</option>
        <option value="heuristic">Offline Heuristic Agent</option>
        <option value="gemini">Gemini Free Tier</option>
        <option value="ollama">Local Ollama</option>
      </select>
    </label>
    <button class="primary" id="run-btn" onclick="runFaultForge()">Run Mutation + LangGraph Agent</button>
    <span id="status-txt" style="color:var(--muted);font-size:13px;"></span>
  </div>

  <div id="err-box" class="err"></div>

  <div id="output" style="display:none;">
    <div class="cards">
      <div class="card"><div class="lbl">Mutation Score</div><div class="val" id="m-score" style="color:var(--yellow)">-</div></div>
      <div class="card"><div class="lbl">Line Coverage</div><div class="val" id="l-cov" style="color:var(--blue)">-</div></div>
      <div class="card"><div class="lbl">Blind-Spot Gap</div><div class="val" id="b-gap" style="color:var(--red)">-</div></div>
      <div class="card"><div class="lbl">Verified Kills</div><div class="val" id="v-kills" style="color:var(--green)">-</div></div>
      <div class="card"><div class="lbl">Lifted Score</div><div class="val" id="l-score" style="color:var(--green)">-</div></div>
    </div>
    <div class="results" id="pitfalls-list"></div>
  </div>
</div>

<script>
function esc(s) {{
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}}

async function runFaultForge() {{
  const btn = document.getElementById('run-btn');
  const status = document.getElementById('status-txt');
  const errBox = document.getElementById('err-box');
  errBox.style.display = 'none';
  btn.disabled = true;
  status.textContent = 'Running sandboxed mutations & LangGraph agent...';

  try {{
    const resp = await fetch('/api/analyze', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{
        target_code: document.getElementById('target-code').value,
        test_code: document.getElementById('test-code').value,
        ai_pitfalls: true,
        ai_mode: document.getElementById('ai-mode').value,
        ai_provider: document.getElementById('ai-provider').value,
        max_agent_iters: 3,
        workers: 2
      }})
    }});
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || 'Execution failed');

    const s = data.summary;
    const ai = data.ai_pitfalls;
    document.getElementById('m-score').textContent = s.mutation_score.toFixed(1) + '%';
    document.getElementById('l-cov').textContent = s.line_coverage_pct.toFixed(1) + '%';
    document.getElementById('b-gap').textContent = (s.coverage_vs_mutation_gap >= 0 ? '+' : '') + s.coverage_vs_mutation_gap.toFixed(1) + '%';
    document.getElementById('v-kills').textContent = ai ? ai.tests_verified_kills : 0;
    document.getElementById('l-score').textContent = ai ? ai.estimated_lifted_score.toFixed(1) + '%' : '-';

    const list = document.getElementById('pitfalls-list');
    list.innerHTML = '';
    if (ai && ai.pitfalls) {{
      for (const p of ai.pitfalls) {{
        let badge = '';
        if (p.verified_kill === true) badge = '<span class="badge b-killed">VERIFIED KILL</span>';
        else if (p.likely_equivalent) badge = '<span class="badge b-equiv">LIKELY EQUIVALENT</span>';
        else if (p.verified_kill === false) badge = '<span class="badge b-unv">UNVERIFIED</span>';
        const trace = (p.agent_trace || []).map(t => `Iter ${{t.iteration}}: ${{esc(t.strategy)}} [${{esc(t.outcome)}}]`).join(' &rarr; ');
        const div = document.createElement('div');
        div.className = 'item';
        div.innerHTML = `<strong>[${{esc(p.severity)}}] ${{esc(p.title)}}</strong>${{badge}}
          <div style="color:var(--muted);font-size:12px;margin-top:4px;">${{esc(p.description)}}</div>
          ${{trace ? `<div style="color:var(--blue);font-size:12px;margin-top:4px;">LangGraph Trace: ${{trace}}</div>` : ''}}
          <pre><code>${{esc(p.remediation_test)}}</code></pre>`;
        list.appendChild(div);
      }}
    }}
    document.getElementById('output').style.display = 'block';
    status.textContent = `Done in ${{s.total_duration_s.toFixed(2)}}s (${{s.total_mutants}} mutants).`;
  }} catch (err) {{
    errBox.textContent = err.message;
    errBox.style.display = 'block';
    status.textContent = 'Error';
  }} finally {{
    btn.disabled = false;
  }}
}}
</script>
</body>
</html>"""


def start_ui_server(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Launch the FaultForge FastAPI Web UI server."""
    import uvicorn

    uvicorn.run(app, host=host, port=port)
