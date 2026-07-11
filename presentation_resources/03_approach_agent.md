# Approach 2 — Agent Pipeline (`agent_pipeline.py`)

## Why a New Approach Was Needed

The fixed loop has one fundamental weakness: **the LLM cannot act between
the compile and run steps.** It receives the trace after the fact and can
only rewrite the checker.

Real scenarios it cannot handle:

| Scenario | What an engineer would do | What the fixed loop does |
|---|---|---|
| Precondition never exercised in 60s | Run a longer simulation | Rewrites the checker forever |
| INCONCLUSIVE — did the state actually exist? | `grep EjectState trace.txt` | Guesses from the full trace in the prompt |
| About to declare NOT_IMPLEMENTED | `grep dispenseBeverage design.sysml` | Asserts from memory (wrong) |
| Wants to confirm a PASS | Reads the relevant trace lines | Trusts the marker |

The agent pipeline gives the LLM exactly those capabilities as callable tools.

---

## The Five Tools

```python
install_check_function(c_code)      # inject check fn into main.c, write to disk
compile_code()                      # make via MSYS2; returns SUCCESS or errors
run_simulation(timeout_seconds)     # run.x with variable timeout; returns stdout
read_trace(pattern, max_lines)      # filter trace.txt by keyword
search_design(keyword)              # search SysML design text for a state/channel
```

### `read_trace` in action

```python
# Agent calls:
read_trace(pattern='state=EjectState')

# Returns:
"#7 time=50.007 block=CoffeeMachine type=state_entering state=EjectState"
```

This answers "was EjectState actually entered?" without the agent having to
read the entire trace through its context window.

### `search_design` in action

```python
# Agent calls before declaring NOT_IMPLEMENTED:
search_design(keyword='AlarmDuration')

# Returns:
"'AlarmDuration' NOT found in the SysML design.
The design may genuinely lack this capability — TEST_NOT_IMPLEMENTED may be justified."
```

---

## ReAct Agent Loop

The agent is a LangGraph `create_react_agent`. At each step it:

1. Reasons about what it knows.
2. Picks a tool to call.
3. Receives the tool result.
4. Repeats until it decides it is done.

Cap: `MAX_AGENT_STEPS = 60` tool calls per invocation.

A typical sequence for a passing requirement:

```
Agent: install_check_function(c_code)          → "OK — iteration 1"
Agent: compile_code()                          → "SUCCESS"
Agent: run_simulation()                        → "TEST_INCONCLUSIVE:req_eject_on_timeout ..."
Agent: read_trace(pattern='EjectState')        → (no matching lines)
Agent: run_simulation(timeout_seconds=120)     → "TEST_PASS:req_eject_on_timeout ..."
```

---

## The Supervisor / Guardrail Loop

After each agent invocation, a **supervisor** checks the results:

```
Supervisor reads ALL stdout files written during the round
    → builds best_verdicts = {req_id: best verdict seen across ALL runs}
    → checks: any FAIL? any INCONCLUSIVE? any NOT_IMPLEMENTED with < 3 confirmations?
    → if all clear: done
    → else: send correction message, re-invoke agent
```

Max supervisor rounds: `MAX_GUARD_ROUNDS = 5`.

### Best-Seen Registry

Verdicts only improve — a PASS from any run is never overwritten:

```python
VERDICT_PRIORITY = {"INCONCLUSIVE": 0, "FAIL": 1, "NOT_IMPLEMENTED": 2, "PASS": 3}

# If run 1 says FAIL and run 2 says PASS for the same req:
# → best_verdicts[req_id] = "PASS"  (never regresses back to FAIL)
```

This is critical because AVATAR simulations are probabilistic: the same
check function may give INCONCLUSIVE on one run and PASS on another depending
on thread scheduling.

---

## NOT_IMPLEMENTED Stress Test

Declaring `NOT_IMPLEMENTED` is a **strong claim** — it means the design is
broken, not just that this run was unlucky. The supervisor enforces:

1. `run_simulation(timeout_seconds=120)` must be called at least **3 times**
   with all runs confirming absence of the precondition/outcome.
2. `search_design(keyword)` must be called with **multiple relevant keywords**
   and all must return "not found".

Only after both conditions are met does the supervisor accept the verdict.

```
[BEST]  NI pending: ['req_alarms_duration_300ms'] (need 3 confirmations)
        (confirmed 1/3 times)
→ supervisor sends correction: "run more simulations and search_design before accepting"
```

---

## Conversation History Trimming

Between guardrail rounds, the full tool-call history (potentially hundreds of
messages and thousands of tokens) is replaced with just 3 messages:

```
1. Original user message (requirements + design context)
2. Assistant summary: "Round N: verdicts so far + last paragraph"
3. Supervisor correction: "still unresolved: [...], locked: [...], NI pending: [...]"
```

Why: the OpenAI TPM (tokens-per-minute) rate limit is hit quickly when a
full multi-tool conversation is resent. Trimming drops 95% of the tokens
while keeping all the information the agent needs.

---

## The Correction Message

When the supervisor re-invokes the agent it sends a structured message:

```
⛔ GUARDRAIL: You stopped before all requirements are fully verified.

⛔ UNRESOLVED — still FAIL or INCONCLUSIVE:
  • INCONCLUSIVE:req_eject_on_timeout
  • FAIL:req_requirements_of_the_coffee_machine

  For each one:
    a. Call read_trace(pattern='...') to inspect the trace.
    b. Call run_simulation(timeout_seconds=120) if precondition not observed.
    c. Call search_design(keyword='...') before escalating to NOT_IMPLEMENTED.
    d. Fix ONLY that requirement's check logic, reinstall, recompile, rerun.

━━━ LOCKED — do NOT modify their check logic ━━━
  ✓ PASS:req_a_wallet_must_never_contain_a
  ✓ PASS:req_the_coffee_machine_never_has_one

━━━ REQ IDs ARE FROZEN ━━━
  req_eject_on_timeout, req_wallet_nonneg, ...
```

The locked section is critical: it prevents the agent from accidentally
"fixing" a passing requirement while working on a failing one.

---

## When to Use Approach 2

- Models with probabilistic/conditional requirements (timing, optional paths).
- When you need `NOT_IMPLEMENTED` claims to be rigorously verified.
- When `INCONCLUSIVE` is common because preconditions are rarely scheduled.
- When you can afford higher token cost for higher confidence.
