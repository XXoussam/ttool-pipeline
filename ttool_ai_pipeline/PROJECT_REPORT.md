# TTool AI Testing Pipeline — Project Checkpoint

**Author:** Oussama Saoudi
**Institution:** EURECOM — Telecom Paris (TTool team)
**Document type:** Mid-project checkpoint / presentation guideline
**Date:** May 2026

---

## 1. Executive summary

We built an **AI-driven verification pipeline** that closes the loop between
TTool's AVATAR / SysML V2 models and runtime testing of their generated C
code. Given an AVATAR design and its requirements, the pipeline:

1. Extracts a rich, multi-source semantic context (AVATAR XML + SysML V2 +
   UPPAAL formal pragmas).
2. Asks an LLM to **synthesize a C requirement-checking function** that scans
   the simulation trace and emits `TEST_PASS / TEST_FAIL / TEST_INCONCLUSIVE`
   per requirement.
3. Injects that function into TTool's auto-generated `main.c`, recompiles,
   runs the simulation, captures the trace.
4. Asks the LLM to **judge** the run, distinguishing genuinely failed
   properties from runs where the precondition was simply not exercised.
5. **Iterates** with feedback until the verdict converges to PASS,
   NOT_IMPLEMENTED, or `MAX_ITERATIONS` is reached.

The system has been validated end-to-end on the *CoffeeMachine_Avatar*
reference model and currently converges to PASS in 4 iterations using
either OpenAI GPT-4o or the lab's local Qwen3-Coder-30B model.

---

## 2. Vision and motivation

TTool is a powerful UML/SysML modeling environment with built-in code
generation, formal verification (UPPAAL, ProVerif), and simulation. The
classical workflow is:

> Designer writes the model → TTool generates C → engineer manually
> writes integration tests → engineer manually inspects traces.

The last two steps don't scale: tests drift from the model, and trace
inspection is tedious. Meanwhile, the model already *contains* the
intent — formally encoded in three complementary languages (AVATAR
state machines, SysML V2, UPPAAL CTL pragmas).

**Our claim:** an LLM, given enough of that intent in context, can author
the trace-checking code itself, and judge its own results. The pipeline
turns the model into an executable specification — without the engineer
ever writing trace-parsing C by hand.

---

## 3. System architecture

```
        ┌──────────────────────────────────────────────────────────┐
        │            TTool project (.ttool / .xml / .sysml)        │
        └──────────────────────────────────────────────────────────┘
                                   │
                                   ▼
        ┌──────────────────────────────────────────────────────────┐
        │  ttool_exporter.py     (3-source semantic extractor)     │
        │   • AVATAR XML        (blocks, signals, transitions)     │
        │   • SysML V2 export   (timing, guards, connections)      │
        │   • UPPAAL pragmas    (formal CTL ground truth)          │
        └──────────────────────────────────────────────────────────┘
                                   │
                                   ▼
        ┌──────────────────────────────────────────────────────────┐
        │  pipeline.py                                             │
        │   ┌────────────────────────────────────────────────────┐ │
        │   │ 1. generate_check_function()  ── LLM (codegen)     │ │
        │   │ 2. assemble_test_main()       ── pthread injection │ │
        │   │ 3. compile_executable()       ── MSYS2 + make      │ │
        │   │ 4. run_executable()           ── run.x → trace.txt │ │
        │   │ 5. analyze_output()           ── LLM (judge)       │ │
        │   │ 6. feedback loop              ── until PASS / max  │ │
        │   └────────────────────────────────────────────────────┘ │
        └──────────────────────────────────────────────────────────┘
                                   │
                                   ▼
        ┌──────────────────────────────────────────────────────────┐
        │  temp/iterNN_test_main.c   +   iterNN_output_<verdict>.txt│
        └──────────────────────────────────────────────────────────┘
```

### File map

| File | Role |
|---|---|
| `pipeline.py` | Orchestrator: codegen, compile, run, analyze, loop. |
| `ttool_exporter.py` | Pulls AVATAR + SysML V2 + UPPAAL into one LLM context. |
| `config.py` | All paths, model selection (`--mine` / `--prof`), API keys. |
| `temp/` | Per-iteration artifacts (test main + verdict report). |
| `TTool/` | Vendor code, freshly upgraded to upstream `e6a8d1e` (Apr 2026). |

---

## 4. The semantic context (what the LLM actually sees)

A central insight: the **quality of the test code is bounded by the
quality of the design context** fed to the LLM. Early prototypes used
only a stripped-down AVATAR XML extract (~650 chars). The LLM produced
brittle tests that confused Wallet's `nbOfCoins` with CoffeeMachine's
`nbOfCoins`, missed timing semantics, and invented req IDs like
`req0/req1`.

We rewrote `ttool_exporter.py` to merge **three authoritative sources**:

1. **SysML V2 textual export** (`TTool/sysmlv2/coffeemachine.sysml`) —
   the only source containing transition guards, timing
   (`accept after coinDelay[SI::s]`), and connection topology.
2. **UPPAAL pragmas** parsed from the `.ttool` XML (`<Line value="..."/>`
   children of `<extraparam>`). These are the model's **formal ground
   truth** for each textual requirement. Examples:
   - `A[] CoffeeMachine.nbOfCoins <= 2`
   - `F CoffeeMachine.WaitingForFirstCoin --> CoffeeMachine.EjectState`
3. **AVATAR Requirements** section (the human-readable text the modeller
   typed in the requirements diagram).

Result: design context grew from **651 → 10,864 chars**, and the LLM's
analysis now explicitly cites pragmas like
`F WaitingForFirstCoin --> EjectState` when justifying its verdicts.

---

## 5. The three-part verdict model

Conditional requirements (`IF X THEN Y`) cannot be falsified by a run
that never made `X` true. The biggest behavioural improvement came from
forcing every requirement into a **precondition / outcome / verdict**
triple:

| Precondition met | Outcome observed | Marker emitted |
|---|---|---|
| ✓ | ✓ | `TEST_PASS:<id>` |
| ✓ | ✗ | `TEST_FAIL:<id>` |
| ✗ | – | `TEST_INCONCLUSIVE:<id>` |

This eliminated a long-standing class of false negatives where the LLM
would report `req_eject_on_timeout` as FAIL on a run where a second coin
happened to arrive in time and the eject branch was never reachable.

---

## 6. Iteration in action — CoffeeMachine case study

Five requirements harvested from the AVATAR Requirements diagram:

1. `req_eject_on_timeout` — coin idle ≥ 50 s ⇒ ejected.
2. `req_wallet_nonneg` — wallet's coin count is never negative.
3. `req_beverage_after_two_coins` — with ≥ 2 coins, beverage may be served.
4. `req_no_beverage_without_coins` — no beverage with < 2 coins.
5. `req_coin_count_upper_bound` — machine never holds > 2 coins.

| Iteration | Verdict | Issue diagnosed by analyzer |
|---|---|---|
| 1 | FAIL | `req_no_beverage_without_coins` precondition default-true, fired wrongly. |
| 2 | FAIL | Block qualifier missing on `nbOfCoins` ⇒ Wallet's value bled into CoffeeMachine check. |
| 3 | FAIL | INCONCLUSIVE branch not emitted when scenario unexercised. |
| 4 | **PASS** | All preconditions correctly distinguished; analyzer cites UPPAAL pragmas. |

Convergence in 4 iterations confirms the feedback-loop design works.
*Open issue:* in iter04 the LLM dropped 3 requirements to converge —
the prompt now needs a "**must keep all requirements across iterations**"
guard.

---

## 7. Engineering challenges and how we solved them

| Challenge | Resolution |
|---|---|
| TTool ships no binary releases on GitLab | Source-build via bundled `gradlew :ttool:build` (Java 17 Temurin). |
| Compilation requires a Unix toolchain on Windows | MSYS2 bash invoked from Python (`subprocess`) with explicit `PATH`. |
| Trace files truncated at 100 lines hid timeout events | Bumped `_TRACE_MAX_LINES` to 800. |
| LLM verdicts wrapped in markdown (`**OVERALL:** PASS`) | Regex-based parser tolerant to `*`, `#`, backticks. |
| Analyzer output cut mid-sentence | `max_tokens` raised 512 → 2048; codegen 1500 → 3000. |
| XML attribute newlines collapsed by ElementTree | Read `<Line value="..."/>` children instead of `<infoparam value="..."/>`. |
| LLM invented generic IDs (`req0/req1`) | Prompt explicitly bans those names, requires snake_case semantic IDs. |
| Cross-block name collision (`nbOfCoins`) | Mandatory `block=<Component>` qualifier in every `strstr`. |
| Local Qwen model needed access | SSH tunnel to lab host `yvrac:1234` (LM Studio OpenAI-compatible). |

---

## 8. Tooling & runtime

- **Languages:** Python 3.11 (orchestration), C99 (generated tests).
- **LLM backends:**
  - OpenAI GPT-4o via `--mine` (128 K context).
  - Local **Qwen3-Coder-30B-A3B-Instruct** via `--prof` (4 K context, SSH-tunneled).
- **Build chain:** TTool → AVATAR codegen → MSYS2 `make` → `run.x`.
- **Trace format:** `#N time=<float> block=<X> type=<event> ...`.

---

## 9. Vision / next steps

### Short-term (this semester)
- Enforce **requirement preservation** across iterations.
- Add a **coverage report**: which requirements were exercised vs. left
  inconclusive, aggregated over multiple stochastic runs.
- Run multiple seeds per iteration so conditional preconditions get a
  fair chance to be exercised.

### Medium-term
- Generalize beyond CoffeeMachine: parameterize paths so any
  `*.ttool` project plugs in.
- Map AVATAR + UPPAAL pragmas into the prompt as **typed structured
  data** rather than free text — likely a JSON schema.
- Have the LLM also propose **stimulus injection** (forcing the
  precondition) instead of only passive observation.

### Long-term vision
- A **bidirectional bridge** between TTool and LLMs: the LLM can both
  *audit* the model (find missing requirements vs. specification) and
  *synthesize* AVATAR fragments from natural-language requirements.
- Use the verdict + trace history as a dataset to **fine-tune** a small
  model dedicated to TTool / AVATAR — cheaper, faster, fully local.

---

## 10. Suggested presentation outline

1. **Problem framing** — manual testing of generated C doesn't scale.
2. **Why TTool is a good substrate** — 3 complementary semantic sources
   already inside every project.
3. **Demo** — show one iteration converging live on CoffeeMachine.
4. **Architecture walkthrough** — exporter, generator, judge, loop.
5. **Key technical choices**
   - Three-part verdict (precondition / outcome / verdict).
   - Block-qualified trace matching.
   - Markdown-tolerant verdict parsing.
6. **Results** — CoffeeMachine converges in ≤ 5 iterations on both
   GPT-4o and the lab's local model.
7. **Limitations & next steps**.
8. **Vision** — closing the synthesis ↔ verification loop with LLMs.

---

## 11. Reproducing the results

```bash
# 1. Make sure TTool is built
cd TTool && ./gradlew :ttool:build

# 2. Open SSH tunnel for the lab model (only if using --prof)
ssh -N -L 1234:localhost:1234 saoudi@yvrac.eurecom.fr

# 3. Run the pipeline
cd ttool_ai_pipeline
python pipeline.py --prof   # local Qwen
# or
python pipeline.py --mine   # OpenAI GPT-4o
```

Artifacts land in `ttool_ai_pipeline/temp/`:
`iterNN_test_main.c` (the generated test) and
`iterNN_output_<PASS|FAIL|NOT_IMPLEMENTED>.txt` (the verdict report).

---

*End of checkpoint.*
