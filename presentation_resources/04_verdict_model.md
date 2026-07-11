# The Three-Part Verdict Model

## The Core Problem

A naive checker for "IF coin sits idle 50s THEN eject" would look like:

```c
if (eject_state_entered) {
    printf("TEST_PASS:req_eject\n");
} else {
    printf("TEST_FAIL:req_eject\n");  // ← WRONG
}
```

But what if the simulation never scheduled the 50s idle path? A second coin
arrived at t=30s and the machine moved on normally. The eject requirement is
**untested**, not **failed**.

Reporting FAIL in that case is a false negative. It wastes iterations rewriting
a checker that is actually correct.

---

## The Solution: Precondition / Outcome / Verdict

Every requirement is decomposed into three parts:

```
PRECONDITION:  the trace pattern that proves this scenario was exercised
OUTCOME:       what must happen once the precondition holds
VERDICT:       combine both
```

| Precondition met | Outcome observed | Verdict |
|:---:|:---:|---|
| ✓ | ✓ | `TEST_PASS:<id>` |
| ✓ | ✗ | `TEST_FAIL:<id>` |
| ✗ | — | `TEST_INCONCLUSIVE:<id>` |
| design absent | — | `TEST_NOT_IMPLEMENTED:<id>` |

---

## Example: Eject Timeout Requirement

**Requirement text:** "A coin not used within 50 seconds must be ejected."

**UPPAAL formal property:** `F CoffeeMachine.WaitingForFirstCoin --> CoffeeMachine.EjectState`

```c
// Precondition: machine entered WaitingForFirstCoin (coin was inserted)
if (strstr(line,"block=CoffeeMachine") && strstr(line,"state=WaitingForFirstCoin"))
    t_waiting = strtod(strstr(line,"time=")+5, NULL);  // record when waiting started

// Outcome: EjectState entered at least 51s later
if (strstr(line,"block=CoffeeMachine") && strstr(line,"state=EjectState"))
    t_eject = strtod(strstr(line,"time=")+5, NULL);

// Verdict
if (t_waiting < 0) {
    printf("TEST_INCONCLUSIVE:req_eject_on_timeout\n");  // precondition never met
} else if (t_eject > 0 && (t_eject - t_waiting) > 51.0) {
    printf("TEST_PASS:req_eject_on_timeout\n");
} else {
    printf("TEST_FAIL:req_eject_on_timeout\n");
}
```

Note: `gap > 51.0` not `gap > 50.0` — simulation scheduling overhead means
the event appears at t=50.007, not exactly t=50.000.

---

## Example: Safety / Invariant Requirement

**Requirement:** "The wallet must never contain a negative number of coins."

Safety invariants have a **trivially true precondition** — the requirement
applies to every moment of the simulation, not just a specific scenario.

```c
// No precondition needed — scan every variable assignment
if (strstr(line,"block=Wallet") && strstr(line,"variable=nbOfCoins")) {
    char *p = strstr(line,"setTo=");
    if (p && atoi(p+6) < 0)
        outcome_nonneg = 0;   // found a negative value → FAIL
}
// ...
printf(outcome_nonneg ? "TEST_PASS:req_wallet_nonneg\n"
                      : "TEST_FAIL:req_wallet_nonneg\n");
```

---

## Example: Existential Requirement

**Requirement:** "The coffee machine *may* deliver a beverage with 2 coins."

"May" = the **design must support** the scenario, not that it always happens.

Strategy:
1. Call `search_design(keyword='dispenseBeverage')` — if found, design is correct.
2. If found → `TEST_PASS` (capability exists regardless of whether this run exercised it).
3. If not found → `TEST_NOT_IMPLEMENTED`.

Do NOT emit `INCONCLUSIVE` just because one run did not deliver coffee. That is
expected for probabilistic simulations.

---

## INCONCLUSIVE Is Never Final

`TEST_INCONCLUSIVE` is an intermediate state, not a valid end result.

The agent / analyzer must do one of:

1. **Widen the matcher** — the precondition was actually in the trace but the
   `strstr` pattern was too narrow. Fix it so the precondition is detected.

2. **Run a longer simulation** — `run_simulation(timeout_seconds=120)` gives
   probabilistic paths more time to be scheduled.

3. **Escalate to NOT_IMPLEMENTED** — but only after both (1) and (2) fail AND
   `search_design()` confirms the design has no capability for this scenario.

The guardrail enforces this: any `INCONCLUSIVE` in stdout → FAIL verdict →
loop continues.

---

## Why This Mattered in Practice

**Before this model:** iteration 1 of CoffeeMachine returned
`TEST_FAIL:req_eject_on_timeout` because the 60s run ended before the 50s
branch was scheduled. The generator wasted 3 iterations rewriting the checker.

**After this model:** iteration 1 returned `TEST_INCONCLUSIVE:req_eject_on_timeout`.
The agent called `run_simulation(120)` → the eject path was scheduled →
`TEST_PASS` on iteration 2.

2 iterations instead of 4+.
