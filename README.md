# 🧬 FaultForge v3.1: Sandboxed Mutation Testing, LangGraph Agentic AI & FastAPI Studio

> 🚀 FaultForge measures whether your tests actually catch real bugs—exposing test blind spots hidden behind high line coverage, and automatically generating **LangGraph-verified** pitfalls and remediation tests (100% free stack).

FaultForge parses Python modules into Abstract Syntax Trees (AST), injects isolated logical faults across **6 operator categories**, executes your `pytest` suite in **bytecode-disabled temporary sandboxes** (`-B`), measures the **Line Coverage vs. Mutation Score Blind-Spot Gap**, and uses a **LangGraph `StateGraph` agent** (`planner` → `generator` → `verifier` → conditional retry / `equivalence_classifier`) to synthesize sandbox-verified kill-tests—exposed via CLI, HTML dashboard, and a live **FastAPI Studio Web UI**.

---

## 📊 Example Benchmark (`examples/order_pricing/pricing_engine.py`)

Measured locally on this repository's pricing benchmark (`python -m src.cli --benchmark --workers 4`; timings and scores depend on the target suite and host CPU):

| Metric | Baseline | Upgraded / Agentic | Impact |
| --- | --- | --- | --- |
| **Execution Time (78 mutants)** | `108.32s` (`0.72 mutants/s`, 1 worker) | `34.01s` (`2.29 mutants/s`, 4 workers + cov filter) | **3.18× speedup** |
| **Coverage vs. Mutation Score** | `97.5%` line coverage | `50.0%` mutation score (`39` killed, `38` survived, `1` uncovered) | **+47.5% Blind-Spot Gap exposed** |
| **Single-Pass AI Automation** | `40` pitfalls generated | `20` verified assertion kills | **Mutation Score `50.0%` → `75.64%` (+25.64%)** |
| **Free Agentic AI Loop (`--ai-mode agentic`)** | `65` total agent iterations (`heuristic` offline) | `26` verified kills (`+6` vs single-pass) & `12` likely-equivalent | **Mutation Score `50.0%` → `83.33%` (`98.48%` excl. equiv)** |

*(With repeating-decimal list probe refinement, the latest agentic CLI run verified **27/40 kills**, lifting the Mutation Score to **84.6%** and **100.0% effective score** excluding `LIKELY_EQUIVALENT` mutants.)*

### Metric Definitions & Engineering Boundaries
- **Mutation Score Formula:** `MS = (Killed + TimedOut) / TotalMutants × 100` (timeouts count as caught faults because infinite loops are detected by the test runner; `CoveredMS` excludes `NO_COVERAGE` mutants from the denominator).
- **Strict Failure Classification:** `pytest` exits are parsed into `ASSERTION_FAILURE`, `RUNTIME_EXCEPTION`, `IMPORT_ERROR`, `SYNTAX_ERROR`, `COLLECTION_ERROR`, or `TIMEOUT`—preventing collection/import/syntax/timeout accidents from counting as verified AI kills.
- **Heuristic Equivalence:** `LIKELY_EQUIVALENT` indicates identical outputs across finite AST-guided domain probes (general program equivalence is undecidable; this is a practical heuristic, not a formal proof).
- **Workspace Isolation (Not a Security Sandbox):** FaultForge isolates file writes in temporary directories (`-B` / no `.pyc` cache) and runs differential probes in child subprocesses, preventing repo corruption. It is **not** a security sandbox for untrusted code (use OS containers/Docker for untrusted inputs).

---

## 🖥️ Live FastAPI Studio UI (`python -m src.cli --ui`)

![FaultForge v3.1 FastAPI Studio](assets/faultforge_fastapi_studio.png)

---

## 📊 Interactive HTML Execution Dashboard (`mutation_report.html`)

![FaultForge v3.0 Dashboard](assets/faultforge_v3_dashboard.png)

---

## 🚀 Key Improvements & Engineering Architecture

1. **Multi-Category AST Mutation Engine (`src/core/ast_hacker.py`)**
   - Supports **Arithmetic** (`+`, `-`, `*`, `/`, `//`, `%`, unary `-`), **Boundary & Comparison** (`>`, `>=`, `<`, `<=`, `==`, `!=`, chained comparisons), **Boolean** (`and`, `or`, `not`), **Identity & Membership** (`is`, `is not`, `in`, `not in`), **Augmented Assignment** (`+=`, `-=`, `*=`), **Constants** (`True`/`False` handled before `int` subclass check, numeric perturbations), and **Control Flow** (`return x` → `return None`).
   - Automatically skips **docstrings** and **type annotations** to prevent false-positive survived mutants.
   - Captures exact file, line, column, enclosing function scope, and `- original / + mutated` diff snippets.

2. **Isolated Parallel Execution & Coverage Engine (`src/core/engine.py`)**
   - **Zero Workspace Corruption:** Never mutates your working files in-place; clones into isolated temporary workspaces per worker.
   - **Zero `__pycache__` Stale Bytecode Bugs:** Runs `python -B` (`PYTHONDONTWRITEBYTECODE=1`) in isolated worker workspaces.
   - **Baseline Validation & Failure Classification:** Aborts if baseline tests fail and separates `ASSERTION_FAILURE` from `COLLECTION_ERROR`, `IMPORT_ERROR`, `SYNTAX_ERROR`, and `TIMEOUT`.
   - **Coverage-Guided Pruning:** Uses `sys.settrace` + `dis.findlinestarts` bytecode line tables to compute Line Coverage % and skip running `pytest` on uncovered lines (`NO_COVERAGE`).
   - **Multi-File / Directory Support:** Accepts single `.py` files or package directories.

3. **LangGraph Agentic AI & Tool-Use Loop (`src/ai/agentic_loop.py`, `src/ai/pitfall_generator.py`)**
   - **Real `langgraph.graph.StateGraph` Invoking `@tool` Objects:** `planner` invokes `ast_context_tool`, `generator` invokes subprocess-isolated `differential_probe_tool`, and `verifier` invokes `sandbox_verify_tool` across conditional retry edges (`KILLED` → `END`, retry → `generator`, max retries → `equivalence_classifier` → `END`).
   - **Zero-Cost Pluggable Backends:** Defaults strictly to free layers: offline **LangGraph AST + Differential Agent** (`faultforge-agent-heuristic-v1`), optional **Google Gemini Free Tier** (`GEMINI_API_KEY`), or local **Ollama** (`OLLAMA_HOST` with `qwen2.5-coder:7b`).
   - **Semantic Pitfall Discovery:** Detects mutable default arguments, unguarded division-by-zero, bare/swallowed exceptions, `is` literal identity bugs, and exact float equality traps.

4. **FastAPI Web UI, HTML Dashboard & CI Gates (`src/api.py`, `src/reporters/`)**
   - **Live FastAPI Studio (`python -m src.cli --ui`):** Paste Python code & tests in the browser (`http://127.0.0.1:8000`) and run LangGraph mutation + pitfall analysis via `POST /api/analyze`.
   - XSS-safe HTML dashboard (`mutation_report.html`) with Coverage-vs-Mutation cards, category kill-rate bars, status filters, inline code diffs, and AI pitfall cards.
   - Structured JSON telemetry (`mutation_report.json`) and `--min-score` CI exit gate (`.github/workflows/faultforge.yml`).
   - See [INTERVIEW_GUIDE.md](INTERVIEW_GUIDE.md) for a plain-English walkthrough mapped to GenAI / LangGraph / FastAPI concepts.

---

## 🛠️ Installation & Setup

```bash
git clone https://github.com/sahelidgp/FaultForge.git
cd FaultForge
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# Linux / macOS: source .venv/bin/activate
pip install -r requirements.txt
```

---

## 💻 Usage

### 0. Launch the FastAPI Web UI Studio
```bash
python -m src.cli --ui --port 8000
```

### 1. Run Mutation Analysis + AI Pitfall Automation
```bash
python -m src.cli \
  --target examples/order_pricing/pricing_engine.py \
  --tests examples/order_pricing/test_pricing_engine.py \
  --ai-pitfalls \
  --write-ai-tests ai_generated_tests/test_ai_remediations.py \
  --no-open
```

### 2. Use Optional Free Live LLM Provider (Gemini Free Tier / Local Ollama)
```bash
# Google AI Studio Free Tier (Gemini)
export GEMINI_API_KEY="your-key"
python -m src.cli --target ... --tests ... --ai-pitfalls --ai-provider gemini

# Local Ollama (Zero API Cost)
export OLLAMA_HOST="http://localhost:11434"
python -m src.cli --target ... --tests ... --ai-pitfalls --ai-provider ollama
```

### 3. Run Sequential vs. Parallel Benchmark
```bash
python -m src.cli --benchmark --workers 4
```

### 4. Enforce CI Quality Gate
```bash
python -m src.cli --target src/core --tests tests --min-score 70 --no-open
```

---

## 🧪 Running Tests

```bash
python -m pytest tests/ examples/ -v
```

---

## 👩‍💻 Author

**Saheli Mahanty** — Computer Science & Engineering @ NIT Durgapur
