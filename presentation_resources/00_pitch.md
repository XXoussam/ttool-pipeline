# The Pitch — What This Project Is and Why It Matters

## One-sentence summary

> We built an AI pipeline that automatically generates, runs, and iterates
> test code for TTool AVATAR simulations — so engineers never have to write
> trace-parsing C by hand.

---

## The Problem

TTool is a modelling tool that lets designers write AVATAR state machines,
export SysML V2, attach formal UPPAAL properties, and generate C simulation
code automatically.

The classical workflow after code generation:

```
Designer writes model
    → TTool generates C code
        → Engineer manually writes integration tests
            → Engineer manually reads thousands of trace lines
```

**The last two steps are the bottleneck:**

- Hand-written tests drift from the model as the design evolves.
- Reading a trace file to check "did the eject timeout fire correctly?" is
  tedious, error-prone, and doesn't scale beyond toy examples.
- The model already *encodes the intent* — formally, in three languages
  (AVATAR XML, SysML V2, UPPAAL CTL pragmas). Nobody is exploiting that.

---

## The Insight

An LLM given enough of that encoded intent as context can:

1. **Write** the trace-checking C code itself (it knows what states to look for,
   what channels to match, what timing to verify).
2. **Judge** its own results (it can distinguish a genuine failure from a run
   where the precondition was simply never exercised).
3. **Fix** its own checker when the verdict is wrong (feedback loop).

The model becomes an **executable specification** — not just a diagram.

---

## What We Built

Two pipelines on top of TTool:

| | `pipeline.py` | `agent_pipeline.py` |
|---|---|---|
| Style | Fixed loop | LLM agent with tools |
| LLM role | Generator + Analyzer | One agent that calls tools |
| Can inspect trace? | Only in prompt | Yes, via `read_trace()` |
| Can run longer? | No | Yes, via `run_simulation(120)` |
| Can check design? | No | Yes, via `search_design()` |

---

## Results in One Line

- **CoffeeMachine** (6 requirements): all 6 PASS in 2 guardrail rounds.
- **SmokeDetector** (6 requirements): 5 PASS + 1 genuine design gap found
  (missing 300 ms alarm duration — the system flagged it before a human would).

---

## The Bigger Vision

This is not just a test runner. It is the first step toward a **bidirectional
bridge** between formal modelling tools and LLMs:

- LLM audits the model → finds missing specifications.
- LLM synthesizes AVATAR fragments from natural-language requirements.
- Verdict + trace history becomes a fine-tuning dataset for a TTool-specific
  small model.
