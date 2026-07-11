# System Architecture

## Bird's-Eye View

```
┌─────────────────────────────────────────────────────┐
│         TTool project  (.ttool / .xml / .sysml)     │
└─────────────────────────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────┐
│  ttool_exporter.py  —  3-source semantic extractor  │
│                                                     │
│   Source 1: AVATAR XML   (blocks, signals, states)  │
│   Source 2: SysML V2     (timing, guards, topology) │
│   Source 3: UPPAAL CTL   (formal ground truth)      │
└─────────────────────────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────┐
│  LLM Generator                                      │
│  → writes void check_requirements(trace_file)       │
│    a C function that scans the trace and prints     │
│    TEST_PASS / TEST_FAIL / TEST_INCONCLUSIVE per req │
└─────────────────────────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────┐
│  Build & Run                                        │
│  1. assemble_test_main()  inject into main.c        │
│  2. MSYS2 make            compile → run.x           │
│  3. run.x trace.txt       capture stdout + trace    │
└─────────────────────────────────────────────────────┘
                          │
                          ▼
┌─────────────────────────────────────────────────────┐
│  LLM Analyzer / Guardrail                           │
│  → reads TEST_* markers from stdout                 │
│  → strict override: any FAIL/INCONCLUSIVE → retry   │
│  → produces FIXES: section for next generator call  │
└─────────────────────────────────────────────────────┘
                          │ (if not PASS)
                          └──────────────────► loop back
```

---

## File Map

| File | Role |
|---|---|
| `ttool_exporter.py` | Extracts 3-source context from the `.ttool` project |
| `pipeline.py` | Fixed-loop orchestrator (Approach 1) |
| `agent_pipeline.py` | ReAct agent orchestrator (Approach 2) |
| `config.py` | All paths, model selection, API keys |
| `temp/<Project>/` | Per-iteration artifacts |

---

## The Injection Mechanism

TTool's generated `main.c` looks like this:

```c
int main(int argc, char *argv[]) {
    // start simulation threads
    pthread_create(&th_CoffeeMachine, ...);
    pthread_create(&th_Wallet, ...);

    pthread_join(th_CoffeeMachine, NULL);  // ← blocks forever
    pthread_join(th_Wallet, NULL);
    return 0;
}
```

The pipeline **replaces** the `pthread_join` block with:

```c
sleep(70);                         // let simulation run 70 s
pthread_cancel(th_CoffeeMachine);  // stop threads
pthread_cancel(th_Wallet);
check_requirements(argv[1]);       // argv[1] = trace.txt path
return 0;
```

And **prepends** the LLM-generated function before `int main(`:

```c
#include <string.h>

void check_requirements(const char *trace_file) {
    setvbuf(stdout, NULL, _IONBF, 0);  // flush every printf immediately
    // ... LLM-generated trace scanning logic ...
}

int main(int argc, char *argv[]) { ... }
```

Key detail: `setvbuf(..., _IONBF, 0)` is injected unconditionally so that
`printf` output is never lost even when the process is killed by a timeout.

---

## The Trace Format

TTool's simulation writes a trace file in this format:

```
#1 time=0.0 block=CoffeeMachine type=state_entering state=WaitingForFirstCoin
#2 time=1.3 block=Wallet type=variable_modification variable=nbOfCoins setTo=1
#7 time=50.007 block=CoffeeMachine type=state_entering state=EjectState
```

Key fields:
- `block=` — which component (critical for disambiguation)
- `type=` — `state_entering`, `variable_modification`, `send_signal`, ...
- `state=` / `variable=` / `setTo=` — the event payload
- `time=` — simulation time in seconds (floating point)

The LLM must use `strstr(line, "block=X") && strstr(line, "state=Y")` —
never match state/variable names globally because multiple blocks can share names.

---

## LLM Backends

| Flag | Model | Context | Notes |
|---|---|---|---|
| `--mine` | OpenAI GPT-4o | 128K tokens | Best quality, requires API key |
| `--prof` | Qwen3-Coder-30B (local) | ~4K effective | SSH tunnel to `yvrac:1234` |

For the local model: C code truncated to 1500 chars, trace capped at 150 lines,
`/no_think` directive suppresses the reasoning preamble.
