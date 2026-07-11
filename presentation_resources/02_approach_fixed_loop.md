# Approach 1 — Fixed Feedback Loop (`pipeline.py`)

## Overview

The first approach is a deterministic pipeline with two LLM roles that
alternate in a fixed sequence until a PASS verdict is reached.

```
┌────────────────────────────────────────────────────────┐
│  Iteration N                                           │
│                                                        │
│  1. LLM Generator  →  check_requirements() C code     │
│  2. assemble_test_main()  →  inject into main.c        │
│  3. MSYS2 make            →  compile run.x             │
│  4. run.x trace.txt       →  capture stdout + trace    │
│  5. LLM Analyzer          →  verdict + FIXES section   │
│                                                        │
│  If PASS → stop.  Else → pass FIXES to Generator → N+1│
└────────────────────────────────────────────────────────┘
Max iterations: 8
```

---

## The Generator Prompt

The generator receives:

- Full AVATAR requirements text
- SysML V2 design + UPPAAL pragmas
- (from iteration 2+) the previous check function + FIXES from the analyzer
- (from iteration 2+) the actual trace from the previous run (first 150 lines)
- The locked req ID list (frozen after first successful run)

It outputs **only** `void check_requirements(const char *trace_file)` —
no includes, no `main()`, no markdown fences.

Key prompt constraints:
```
- Use only stdio.h + string.h (fopen, fgets, fclose, printf, strstr, strtod)
- Per requirement: declare precond_<id>=0 and outcome_<id>=0
- ALWAYS qualify events by block: strstr(line,"block=X") && strstr(line,"state=Y")
- Timing: use gap > 51.0 (NOT 50.0) for 50-unit timeout checks
- Never use req0/req1 — use snake_case semantic names like req_eject_on_timeout
- Emit exactly: TEST_PASS:<id> | TEST_FAIL:<id> | TEST_INCONCLUSIVE:<id> | TEST_NOT_IMPLEMENTED:<id>
```

---

## The Analyzer Prompt

The analyzer receives:

- Requirements + SysML design
- Program stdout (contains the TEST_* markers)
- First 120 + last 80 lines of the trace

It must produce a structured response:
```
OVERALL: PASS | FAIL
DETAILS: <per-requirement breakdown>
FIXES: <concrete changes needed in the C check function>
```

---

## The Strict Verdict Guardrail

The analyzer's free-text verdict is **overridden** by a marker count:

```python
markers = re.findall(r"TEST_(PASS|FAIL|INCONCLUSIVE|NOT_IMPLEMENTED):(\w+)", stdout)
kinds = {kind for kind, _ in markers}

if kinds <= {"PASS", "NOT_IMPLEMENTED"}:
    verdict = "PASS"
else:
    verdict = "FAIL"   # any FAIL or INCONCLUSIVE → keep iterating
```

Why this matters: the LLM occasionally hallucinates `OVERALL: PASS` when two
requirements are still `INCONCLUSIVE`. The guardrail catches this every time.

If the LLM declared PASS but markers say FAIL, a message is printed:
```
[GUARDRAIL] LLM said PASS, marker count says FAIL (requirements still ['INCONCLUSIVE'] — keep iterating)
```

---

## Req ID Locking

After the first run that emits any markers, the req ID list is frozen:

```python
locked_req_ids = ["req_eject_on_timeout", "req_wallet_nonneg", ...]
```

The generator is told: *"You MUST emit exactly these req_ids, no more and
no fewer."* This prevents the LLM from renaming requirements between
iterations (e.g. `req_eject` → `req_coin_eject`), which would make the
per-ID tracking meaningless.

---

## Failure Modes Discovered (and Fixed)

### 1. Hallucinated PASS verdict
**Symptom:** LLM said OVERALL: PASS but two markers were INCONCLUSIVE.  
**Fix:** Strict marker-count guardrail overrides LLM verdict.

### 2. Cross-block name collision
**Symptom:** Both `Wallet` and `CoffeeMachine` have an `nbOfCoins` variable.
The checker matched the wrong one, giving false PASS on the wallet invariant.  
**Fix:** Prompt rule: every `strstr` must include `block=<Component>`.

### 3. Timing false negatives
**Symptom:** Eject timeout expected at t=50.0 but appeared at t=50.007 in
trace. `gap > 50.0` was true, but `gap > 50.001` caused issues in edge runs.  
**Fix:** All timeout checks use `gap > 51.0` (1-second tolerance).

### 4. No agency between steps
**Symptom:** When the eject precondition was never scheduled in a 60s run,
the LLM could only keep rewriting the checker. It could not ask for a longer
simulation. This caused up to 5 wasted iterations.  
**Root cause:** The fixed loop gives the LLM no tools.  
**Solution:** → Approach 2 (agent pipeline).

### 5. Req ID drift
**Symptom:** Generator renamed `req_eject_on_timeout` to `req_coin_eject`
in iteration 3. Analyzer's per-ID report became meaningless.  
**Fix:** Req ID locking mechanism.

---

## When to Use Approach 1

- Simple models where all requirement preconditions are reliably exercised
  in a single 60s simulation run.
- When you want minimal token cost (two focused prompts per iteration).
- When the local Qwen model is used (smaller context budget).
