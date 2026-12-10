# 🧬 FaultForge v3.0: Sandboxed Mutation Testing & AI Pitfall Automation

> 🚀 FaultForge measures whether your tests actually catch real bugs—exposing test blind spots hidden behind high line coverage, and automatically generating AI-verified pitfalls and remediation tests.

FaultForge parses Python modules into Abstract Syntax Trees (AST), injects isolated logical faults across **6 operator categories**, executes your `pytest` suite in **bytecode-disabled temporary sandboxes** (`-B`), measures the **Line Coverage vs. Mutation Score Blind-Spot Gap**, and uses an **AI Pitfall Automation Engine** to discover semantic traps and synthesize sandbox-verified kill-tests.

---

## 📊 Verified Benchmark Results (`examples/order_pricing/pricing_engine.py`)

Measured locally with `python -m src.cli --benchmark --workers 4`:

| Metric | Baseline | Upgraded / Agentic | Impact |
| --- | --- | --- | --- |
| **Execution Time (78 mutants)** | `108.32s` (`0.72 mutants/s`, 1 worker) | `34.01s` (`2.29 mutants/s`, 4 workers + cov filter) | **3.18× speedup** |
| **Coverage vs. Mutation Score** | `97.5%` line coverage | `50.0%` mutation score (`39` killed, `38` survived, `1` uncovered) | **+47.5% Blind-Spot Gap exposed** |
| **Single-Pass AI Automation** | `40` pitfalls generated | `20` sandbox-verified kill-tests | **Mutation Score `50.0%` → `75.64%` (+25.64%)** |
| **Free Agentic AI Loop (`--ai-mode agentic`)** | `65` total agent iterations (`heuristic` offline) | `26` verified kills (`+6` vs single-pass) & `12` likely-equivalent | **Mutation Score `50.0%` → `83.33%` (`98.48%` excl. equiv)** |

*(With repeating-decimal list probe refinement, the latest agentic CLI run verified **27/40 kills**, lifting the Mutation Score to **84.6%** and **100.0% effective score** excluding equivalent mutants.)*

---

## 🖥️ Interactive Execution Dashboard (`mutation_report.html`)

![FaultForge v3.0 Dashboard](assets/faultforge_v3_dashboard.png)

---

## 🚀 Key Improvements & Engineering Architecture

1. **Multi-Category AST Mutation Engine (`src/core/ast_hacker.py`)**
   - Supports **Arithmetic** (`+`, `-`, `*`, `/`, `//`, `%`, unary `-`), **Boundary & Comparison** (`>`, `>=`, `<`, `<=`, `==`, `!=`, chained comparisons), **Boolean** (`and`, `or`, `not`), **Identity & Membership** (`is`, `is not`, `in`, `not in`), **Augmented Assignment** (`+=`, `-=`, `*=`), **Constants** (`True`/`False` handled before `int` subclass check, numeric perturbations), and **Control Flow** (`return x` → `return None`).
   - Automatically skips **docstrings** and **type annotations** to prevent false-positive survived mutants.
   - Captures exact file, line, column, enclosing function scope, and `- original / + mutated` diff snippets.

2. **Sandboxed Parallel Execution & Coverage Engine (`src/core/engine.py`)**
   - **Zero Workspace Corruption:** Never mutates your working files in-place; clones into isolated temp sandboxes per worker.
   - **Zero `__pycache__` Stale Bytecode Bugs:** Runs `python -B` (`PYTHONDONTWRITEBYTECODE=1`) in isolated worker sandboxes.
   - **Baseline Validation:** Aborts immediately if baseline tests fail on clean code (eliminating false 100% mutation scores).
   - **Timeout & Infinite-Loop Protection:** Classifies hanging mutants as `TIMEOUT` instead of stalling CI.
   - **Coverage-Guided Pruning:** Uses lightweight `sys.settrace` + `dis.findlinestarts` bytecode line tables to compute Line Coverage % and skip running `pytest` on uncovered lines (`NO_COVERAGE`).
   - **Multi-File / Directory Support:** Accepts single `.py` files or package directories.

3. **100%-Free Agentic AI Pitfall & Kill-Test Loop (`src/ai/pitfall_generator.py`, `src/ai/agentic_loop.py`)**
   - **Zero-Cost Pluggable Backends:** Defaults strictly to free layers: offline **AST + Differential Execution Agent** (`faultforge-agent-heuristic-v1`), optional **Google Gemini Free Tier** (`GEMINI_API_KEY`), or local **Ollama** (`OLLAMA_HOST` with `qwen2.5-coder:7b`).
   - **Multi-Step Agentic Loop (`--ai-mode agentic`):** Runs Plan → AST Branch-Constant Mining → Differential Probe Search → Isolated Sandbox Verification → Traceback Reflection/Equivalence Classification across up to `--agent-max-iters` turns.
   - **Semantic Pitfall Discovery:** Detects mutable default arguments, unguarded division-by-zero, bare/swallowed exceptions, `is` literal identity bugs, and exact float equality traps.

4. **Interactive HTML, JSON & CI Quality Gates (`src/reporters/`)**
   - XSS-safe HTML dashboard (`mutation_report.html`) with Coverage-vs-Mutation cards, category kill-rate bars, status filters, inline code diffs, and AI pitfall cards.
   - Structured JSON telemetry (`mutation_report.json`) and `--min-score` CI exit gate (`.github/workflows/faultforge.yml`).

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

### 1. Run Mutation Analysis + AI Pitfall Automation
```bash
python -m src.cli \
  --target examples/order_pricing/pricing_engine.py \
  --tests examples/order_pricing/test_pricing_engine.py \
  --ai-pitfalls \
  --write-ai-tests examples/order_pricing/test_ai_remediations.py \
  --no-open
```

### 2. Use Live LLM Provider (Optional)
```bash
# Gemini
export GEMINI_API_KEY="your-key"
python -m src.cli --target ... --tests ... --ai-pitfalls --ai-provider gemini

# OpenAI or local Ollama
export OPENAI_API_KEY="your-key"
python -m src.cli --target ... --tests ... --ai-pitfalls --ai-provider openai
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
