# Experimental Results

## Case Study 1 — CoffeeMachine_Avatar

### Model

Two AVATAR blocks: `CoffeeMachine` (coin slot, beverage dispenser, eject mechanism)
and `Wallet` (coin counter). Design encoded in SysML V2 + 5 UPPAAL CTL pragmas.

### Requirements (6)

| Req ID | Text (abbreviated) |
|---|---|
| `req_a_coin_not_used_within_50` | Coin idle ≥ 50s → ejected |
| `req_a_wallet_must_never_contain_a` | Wallet coin count never negative |
| `req_requirements_of_the_coffee_machine` | Machine compound functional requirement |
| `req_the_availability_of_the_machine_shall` | Machine availability |
| `req_the_coffee_machine_never_has_one` | Machine never holds > 2 coins |
| `req_when_the_application_starts_if_the` | Startup behavior |

### Iteration-by-Iteration (Agent Pipeline)

| Iteration | `req_coin_not_used` | `req_requirements` | Other 4 |
|:---:|:---:|:---:|:---:|
| 1 | INCONCLUSIVE | FAIL | PASS |
| 2 | **PASS** | FAIL | PASS |
| 3–4 | PASS (locked) | **PASS** | PASS |

**Final:** 6/6 PASS — 2 guardrail rounds, ~7 agent tool calls total.

### What Happened

**Iteration 1**
- `req_coin_not_used`: the 60s simulation ended before the 50s eject branch
  was scheduled. Checker correctly emitted `INCONCLUSIVE` (precondition not met).
- `req_requirements`: checker used `strstr(line,"nbOfCoins")` without a block
  qualifier — matched Wallet's coin count instead of CoffeeMachine's. Returned FAIL.

**Iteration 2**
- Agent called `run_simulation(timeout_seconds=120)` → eject branch scheduled →
  `TEST_PASS:req_coin_not_used`.
- Agent called `read_trace(pattern='nbOfCoins')` → saw `block=CoffeeMachine` and
  `block=Wallet` in the same trace → rewrote checker with `block=CoffeeMachine`
  qualifier. Still FAIL.

**Iterations 3–4**
- Agent diagnosed the compound requirement's guard condition was wrong.
  Fixed strstr pattern. All 6 requirements PASS.

---

## Case Study 2 — SmokeDetector

### Model

Three AVATAR blocks: `SmokeSensor`, `Controller`, `Alarm`.

### Requirements (6)

| Req ID | Text (abbreviated) |
|---|---|
| `req_a_sound_alarm_will_inform_the` | Alarm sounds when smoke detected |
| `req_the_alarms_duration_is_300ms` | Alarm duration is 300 ms |
| `req_the_controller_shall_answer` | Controller responds to sensor |
| `req_the_smoke_detector_is_installed` | Detector is present in the system |
| `req_the_smoke_detector_shall_detect` | Detector detects smoke |
| `req_the_smoke_sensor_shall_trigger` | Sensor triggers controller |

### Iteration-by-Iteration

| Iteration | `req_alarms_duration` | `req_sound_alarm` | `req_is_installed` | Other 3 |
|:---:|:---:|:---:|:---:|:---:|
| 1 | INCONCLUSIVE | FAIL | INCONCLUSIVE | PASS (1) / INCONCLUSIVE (2) |
| 2 | INCONCLUSIVE | **PASS** | INCONCLUSIVE | PASS |
| 3 | (compile error — no output) | PASS | INCONCLUSIVE | PASS |
| 4 | FAIL | PASS | FAIL | PASS |
| 5 | NOT\_IMPL (1/3) | PASS | **PASS** | PASS |
| 6 | **NOT\_IMPL (3/3)** | PASS | PASS | PASS |

**Final:** 5/6 PASS + 1 NOT\_IMPLEMENTED (confirmed) — 4 guardrail rounds.

### What Happened

**Iteration 1**
- `req_sound_alarm`: checker looked for `"Alarm"` globally — matched the block
  name in unrelated lines. FAIL.
- `req_is_installed`: checker used an incomplete pattern. INCONCLUSIVE.

**Iteration 2**
- Agent called `read_trace(pattern='Alarm')` → found `block=Alarm state=On` →
  rewrote checker with correct block qualifier. PASS.
- `req_is_installed` still INCONCLUSIVE — checker looked for a signal that
  was named differently in the trace.

**Iteration 3**
- Compile error: checker had a syntax error (agent forgot a closing brace).
  No stdout. Supervisor forced retry.

**Iteration 4**
- `req_alarms_duration`: checker tried to measure time between alarm-on and
  alarm-off events. Trace had no alarm-off entry. FAIL.
- `req_is_installed`: fixed pattern. PASS.

**Iterations 5–6: The NOT_IMPLEMENTED Finding**
- Agent called `search_design('duration')` → not found.
- Agent called `search_design('300')` → not found.
- Agent called `search_design('AlarmDuration')` → not found.
- Agent called `search_design('timeout')` → not found.
- Agent ran `run_simulation(120)` three times → no alarm duration in any trace.
- After 3 confirmations: supervisor accepted `NOT_IMPLEMENTED`.

### The Significance of the NOT_IMPLEMENTED Finding

The 300ms alarm duration requirement is a **genuine design gap**: the AVATAR
model specifies that an alarm fires but not for how long. The Alarm block
has only two states (`On` and `null`) with no timer mechanism.

This is a valid result — the pipeline found a specification incompleteness that:
- A human engineer might have missed (the model "works" in all other respects).
- Cannot be fixed by rewriting the checker — it requires a design change in TTool.

The system correctly distinguished "the checker is wrong" from "the design is
missing a feature".

---

## Summary Table

| Model | Requirements | PASS | NOT_IMPLEMENTED | FAIL | Guardrail Rounds |
|---|:---:|:---:|:---:|:---:|:---:|
| CoffeeMachine_Avatar | 6 | 6 | 0 | 0 | 2 |
| SmokeDetector | 6 | 5 | 1 (confirmed) | 0 | 4 |

Both models reached full coverage with zero unresolved FAIL verdicts.
