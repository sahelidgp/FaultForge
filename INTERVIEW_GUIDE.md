# 🎓 FaultForge Interview Guide (Mapped to TechSimPlus GenAI Playlist)

This guide explains **every single part of FaultForge** using the exact concepts taught in the **TechSimPlus GenAI Series (Python → Prompts/Structured Output → LangChain `@tool` → LangGraph `StateGraph` → FastAPI)**.

---

## 1. The 30-Second Elevator Pitch (Say This First!)
> *"FaultForge is a Python quality-assurance and Agentic AI tool built with **LangGraph** and **FastAPI**. Traditional testing checks **Line Coverage**—meaning did a test run a line—which often gives false confidence. FaultForge injects controlled bugs into the code's syntax tree, measures how many bugs your tests actually catch (**Mutation Score**), and then uses a **LangGraph StateGraph agent** with sandbox tools to automatically generate, test, and verify missing `pytest` cases until those bugs are killed."*

---

## 2. How Every TechSimPlus Playlist Topic Maps to FaultForge

| TechSimPlus Playlist Topic | Where It Lives in FaultForge | How to Explain It Simply |
| --- | --- | --- |
| **Python + `TypedDict` / `Pydantic`** | `AgentState` in [src/ai/agentic_loop.py](src/ai/agentic_loop.py), `AnalyzeRequest` in [src/api.py](src/api.py) | `AgentState` stores the agent's shared memory (`current_test`, `observation`, `iteration`, `verified`, `trace`). Pydantic validates incoming FastAPI payloads cleanly. |
| **Prompts & Structured Output** | `_call_llm_for_pitfalls` & `_free_llm_repair_attempt` | Prompts pass the target function, mutated diff, and sandbox traceback to **Google Gemini (Free Tier)** or **Ollama** and parse strict Python/JSON outputs. |
| **LangChain `@tool`** | `ast_context_tool`, `differential_probe_tool`, `sandbox_verify_tool` in [src/ai/agentic_loop.py](src/ai/agentic_loop.py) | Reusable tools that let the agent inspect function parameters/constants, search edge-case inputs, and execute `pytest` in a safe temp folder. |
| **LangGraph `StateGraph` + Conditional Edges** | `build_kill_agent_graph()` in [src/ai/agentic_loop.py](src/ai/agentic_loop.py) | 4-node workflow: `planner` → `generator` → `verifier` → conditional router (`KILLED` → `END`, retry → `generator`, max retries → `equivalence_classifier` → `END`). |
| **Free / Offline Routing** | `resolve_ai_provider("auto")` in [src/ai/pitfall_generator.py](src/ai/pitfall_generator.py) | Tiered zero-cost design: runs a built-in AST + differential agent first (zero API cost), and optionally escalates stubborn mutants to free **Gemini Flash** or local **Ollama**. |
| **FastAPI + Web UI** | [src/api.py](src/api.py) (`python -m src.cli --ui`) | Serves an interactive browser studio (`GET /`) and REST endpoint (`POST /api/analyze`) where anyone can paste Python code + tests and run the LangGraph pipeline live. |

---

## 3. Two Non-GenAI Concepts Made Simple (1-Minute Read)

### A. What is AST Mutation (`src/core/ast_hacker.py`)?
- Instead of editing source files with fragile regex search-and-replace, Python's built-in `ast` module converts code into a tree of expressions.
- FaultForge swaps operators cleanly inside that tree (e.g., `>` → `>=`, `+` → `-`, `and` → `or`) while skipping comments, docstrings, and type hints.

### B. Why Sandboxing + Line Coverage (`src/core/engine.py`)?
- **Temp Sandboxes + `-B` flag:** Never modifies your real files in-place and disables `.pyc` cache files so parallel workers never read stale bytecode.
- **Line Coverage vs. Mutation Score:** Running baseline tests once shows which lines executed (`97.5%` on our pricing benchmark). FaultForge skips mutating unexecuted lines (`NO_COVERAGE`) for a **3.18× speedup** and exposes the **+47.5% Blind-Spot Gap** (`97.5%` line coverage vs. `50.0%` mutation score).

---

## 4. Top 5 Interview Questions & Crisp Answers

1. **Q: Why use LangGraph instead of a single LLM call?**
   > *"Single-shot LLM test generation often fails on clean code or misses edge-case thresholds. With LangGraph's `StateGraph` and conditional routing, the `verifier` node executes `pytest` in a sandbox and feeds the exact observation back to `generator` to self-heal across iterations—lifting our pricing benchmark from 50.0% to 84.6% (100% effective score excluding equivalent mutants)."*

2. **Q: How do you prevent AI hallucinations in generated tests?**
   > *"Every AI-generated test must pass a two-gate sandbox check: it must **PASS** on the original code and **FAIL** on the mutated code. If it fails both gates, it's never counted as a verified kill."*

3. **Q: What if the user has no paid OpenAI/cloud API credits?**
   > *"FaultForge is 100% free by default. Its `auto` provider uses our offline LangGraph AST/differential agent with zero API keys, and optionally supports Google AI Studio's free tier (`GEMINI_API_KEY`) or local Ollama (`qwen2.5-coder:7b`)."*

4. **Q: What happens if a mutation creates an infinite loop?**
   > *"Each sandbox subprocess runs with a configurable timeout (`--timeout`) and is classified as `TIMEOUT` (caught), so worker threads never hang."*

5. **Q: What is an `equivalent mutant`?**
   > *"A syntax change that never alters program behavior (for example, an unreachable threshold branch). After exhausting targeted probes, LangGraph routes it to `equivalence_classifier` and tags it `LIKELY_EQUIVALENT` instead of reporting noisy false alarms."*
