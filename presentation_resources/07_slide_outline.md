# Presentation Slide Outline

Suggested structure for a 20-minute presentation.
Each section has a title, talking points, and a "show" suggestion.

---

## Slide 1 — Title

**"AI-Driven Test Generation for TTool AVATAR Models"**

- Your name, EURECOM, June 2026
- One-line hook: *"The model already encodes the intent — we made the LLM read it."*

---

## Slide 2 — The Problem (2 min)

**"Manual testing of generated C doesn't scale"**

- TTool generates C simulation code — who writes the tests?
- Engineer reads thousands of trace lines manually — tedious, error-prone.
- Tests drift from the model over time.
- The model already has formal requirements, SysML design, and UPPAAL properties.
  Nobody was using them for test generation.

**Show:** A snippet of a raw TTool trace file (50 lines, dense, no obvious structure).
*"This is what you have to read to verify one requirement."*

---

## Slide 3 — The Insight (1 min)

**"Let the model be its own specification"**

- AVATAR XML + SysML V2 + UPPAAL CTL = three formal encodings of the same intent.
- An LLM with that context can write the trace-checker itself.
- And judge its own results.
- And fix itself when wrong.

**Show:** The 3-source extractor diagram from `01_architecture.md`.

---

## Slide 4 — System Architecture (2 min)

**"The pipeline in 5 steps"**

1. Extract context (3 sources)
2. LLM generates `check_requirements()` C function
3. Inject into `main.c`, compile, run
4. Parse `TEST_*` markers from stdout
5. Loop with feedback until PASS

**Show:** The architecture diagram from `01_architecture.md`.

**Key detail to explain:** the injection mechanism — replacing `pthread_join`
with `sleep + cancel + check_requirements(argv[1])`.

---

## Slide 5 — The Verdict Model (2 min)

**"FAIL ≠ INCONCLUSIVE — and the difference matters"**

Show the table:

| Precondition met | Outcome observed | Verdict |
|:---:|:---:|---|
| ✓ | ✓ | TEST_PASS |
| ✓ | ✗ | TEST_FAIL |
| ✗ | — | TEST_INCONCLUSIVE |

**Concrete example:** "A coin idle 50s must be ejected"
- If the simulation never scheduled that path → INCONCLUSIVE (not FAIL).
- The checker was right; the run was unlucky.

**Show:** The C code snippet for the eject requirement from `04_verdict_model.md`.

---

## Slide 6 — Approach 1: Fixed Loop (2 min)

**"`pipeline.py` — deterministic, two LLM roles"**

Diagram: Generator → assemble → compile → run → Analyzer → (feedback) → Generator

**Key mechanisms:**
- Strict guardrail: marker count overrides LLM verdict.
- Req ID locking after first run.

**Limitation to set up Approach 2:**
- LLM cannot ask for a longer simulation.
- LLM cannot check if a state exists in the design before declaring NOT_IMPLEMENTED.
- 4+ wasted iterations on the CoffeeMachine eject requirement.

---

## Slide 7 — Approach 2: Agent Pipeline (3 min)

**"`agent_pipeline.py` — LLM decides what to do next"**

Show the 5 tools as a table. Explain each in one sentence.

**The key scenario:** eject requirement INCONCLUSIVE in iteration 1.

```
Agent: run_simulation(timeout_seconds=120)  ← couldn't do this in fixed loop
Agent: read_trace(pattern='EjectState')     ← confirms it was scheduled
Agent: TEST_PASS:req_eject_on_timeout       ← done in 2 iterations
```

**The supervisor loop:** explain best-seen registry and correction message.

**The NOT_IMPLEMENTED stress test:** 3 confirmed runs + search_design.

---

## Slide 8 — Results: CoffeeMachine (2 min)

**"6/6 PASS in 2 guardrail rounds"**

Show the iteration table from `05_results.md`.

Highlight:
- Iteration 1: INCONCLUSIVE (eject) + FAIL (compound req).
- Agent called `run_simulation(120)` → PASS on iteration 2.
- Block qualifier fix resolved the compound req.

---

## Slide 9 — Results: SmokeDetector (2 min)

**"5/6 PASS + 1 genuine design gap found"**

Show the iteration table.

**The interesting finding:** `req_alarms_duration_is_300ms`

- The model says the alarm fires but specifies no duration.
- Agent searched `'duration'`, `'300'`, `'AlarmDuration'`, `'timeout'`, `'ms'` — all absent.
- Ran 3 × 120s simulations — no duration behavior ever appeared.
- Correctly classified as `NOT_IMPLEMENTED`.

**Key message:** the system found a specification gap that a human reviewer
might have missed. The design "works" in all other respects — only this
requirement has no corresponding design element.

---

## Slide 10 — Key Technical Challenges (1 min)

**"12 bugs, all documented"** (refer audience to `06_challenges.md`)

Pick 3 to mention:
1. UPPAAL pragma XML parsing — ElementTree collapsed newlines.
2. Cross-block name collision — `nbOfCoins` in both Wallet and CoffeeMachine.
3. Timing jitter — `gap > 51.0` not `gap > 50.0`.

---

## Slide 11 — Comparison (1 min)

**"Fixed loop vs. agent — when to use which"**

| | Fixed Loop | Agent |
|---|---|---|
| Token cost | Lower | Higher |
| Probabilistic reqs | Struggles | Handles well |
| NOT_IMPLEMENTED | LLM assertion | 3-run + design check |
| When to use | Simple models | Complex / timing-heavy |

---

## Slide 12 — Limitations (1 min)

- Single simulation per iteration (no multi-seed).
- Passive checker (no stimulus injection to force preconditions).
- Context budget on local model (4K → truncation).
- Req IDs are functional but not clean.

---

## Slide 13 — Vision (1 min)

**"Closing the synthesis ↔ verification loop"**

- Today: LLM verifies what the model does.
- Next: LLM audits the model (finds specification gaps like the 300ms alarm).
- Future: LLM synthesizes AVATAR fragments from natural-language requirements.
- Long-term: fine-tune a small model on verdict+trace history → cheap, private, fast.

---

## Demo Suggestion (if time allows)

Run `agent_pipeline.py --mine --repo_name CoffeeMachine_Avatar.ttool` live
and show the terminal output iteration by iteration. The audience can see
the agent calling tools and the supervisor sending corrections in real time.

Alternatively: show the `temp/CoffeeMachine_Avatar/` folder — walk through
`agent_iter01_stdout_run1.txt` (INCONCLUSIVE) →
`agent_iter02_stdout_run1.txt` (PASS) → `agent_final_report.txt`.

---

## Timing Guide

| Section | Slides | Time |
|---|---|---|
| Problem + Insight | 2–3 | 3 min |
| Architecture + Verdict model | 4–5 | 4 min |
| Approach 1 | 6 | 2 min |
| Approach 2 | 7 | 3 min |
| Results | 8–9 | 4 min |
| Challenges + Comparison | 10–11 | 2 min |
| Limitations + Vision | 12–13 | 2 min |
| **Total** | | **~20 min** |
