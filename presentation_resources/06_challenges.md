# Engineering Challenges

A record of every real bug and obstacle encountered, and exactly how it was fixed.

---

## 1. MSYS2 / Windows Build Chain

**Problem:** TTool's generated `Makefile.src` uses Windows backslashes:
```
SRCS = \generated_src\main.c \generated_src\CoffeeMachine.c
```
MSYS2 `make` on Windows needs forward slashes. Build silently failed.

**Fix:** Before every compile, patch `Makefile.src` in Python:
```python
fixed = content.replace("= \\", "= ").replace(" \\", " ").replace("\\", "/")
```

**Also:** MSYS2 path translation for the source directory:
```python
executablecode_dir = EXECUTABLECODE_DIR.replace("\\", "/").replace("C:", "/c")
```

---

## 2. Stale `run.x` Masked Compile Failures

**Problem:** If compilation failed (e.g. LLM produced a syntax error), the
previous `run.x` was still on disk. The pipeline would happily run it,
producing results from the old checker. You'd see a PASS from a previous
iteration and think the new checker worked.

**Fix:** Delete `run.x` before every compile. Its presence after make proves
*this* compile succeeded:
```python
if os.path.isfile(RUN_X_PATH):
    os.remove(RUN_X_PATH)
# ...
produced = os.path.isfile(RUN_X_PATH)
success = (result.returncode == 0) and produced
```

---

## 3. Trace Truncated — Late Events Invisible

**Problem:** Default trace read was capped at 100 lines. The eject event
fires at t≈50s which corresponds to lines 400–600 in a typical trace.
The pipeline never saw it and kept marking the requirement INCONCLUSIVE.

**Fix:** Raised `_TRACE_MAX_LINES` from 100 to 800.

---

## 4. `printf` Output Lost When Process Killed

**Problem:** `check_requirements()` is called just before the program exits.
If the outer timeout kills the process mid-function, buffered `printf` calls
are lost. The pipeline would see empty stdout and treat it as a missing checker.

**Fix:** Inject `setvbuf(stdout, NULL, _IONBF, 0)` at the very first line of
every generated function — forces unbuffered output so every `printf` is
flushed to the pipe immediately.

---

## 5. UPPAAL Pragmas Invisible to Parser

**Problem:** UPPAAL properties in the `.ttool` XML are stored like this:
```xml
<infoparam name="uppaal pragma" value="A[] CoffeeMachine.nbOfCoins &lt;= 2&#10;F ..."/>
```
`&#10;` is a newline, but ElementTree normalises attribute whitespace and
collapses it to a space. All pragmas ended up on one line and some were cut off.

**Fix:** The pragmas are also stored as `<Line value="..."/>` children of
`<extraparam>`. Read those instead:
```python
for child in extra.iter("Line"):
    val = (child.get("value", "") or "").strip()
    if val:
        lines.append(val)
```

---

## 6. Cross-Block Name Collision

**Problem:** Both `Wallet` and `CoffeeMachine` have a field called `nbOfCoins`.
The LLM wrote `strstr(line, "nbOfCoins")` without a block qualifier. It was
reading Wallet's coin count to verify CoffeeMachine's upper bound — producing
wrong results silently.

**Fix:** Mandatory block qualifier in every `strstr`. Made an explicit prompt
rule with a concrete example:
```
'#7 time=... block=CoffeeMachine type=variable_modification variable=nbOfCoins setTo=2'
When you check a variable of block X, your strstr must include 'block=X' AND the variable tag.
```

---

## 7. Timing Jitter

**Problem:** The eject timeout fires at t=50.0s (simulation time). The trace
showed `time=50.007`. The checker used `gap > 50.0` — this worked, but
`gap > 50.001` caused occasional false FAIL on slower machines.

**Fix:** Add a 1-second tolerance. All timeout checks use `gap > 51.0`.
Documented as a prompt rule: *"AVATAR simulation has scheduling overhead.
NEVER use exact comparisons like `gap > 50.0`."*

---

## 8. LLM Markdown in Verdict

**Problem:** The analyzer sometimes wrapped its verdict in Markdown:
```
**OVERALL:** PASS
```
or:
```
## OVERALL: PASS
```
The simple `"OVERALL" in text` check failed.

**Fix:** Regex tolerant to `*`, `#`, backticks, colons:
```python
re.search(r"OVERALL[\s\*\#`:]*\s*(PASS|FAIL)", text, re.IGNORECASE)
```

---

## 9. Analyzer Output Truncated

**Problem:** With the local Qwen model (4K context), the analyzer often hit
`max_tokens` mid-sentence. The FIXES section was cut off. The generator
received no actionable feedback and kept producing the same wrong checker.

**Fix:**
- Raised `max_tokens`: codegen `1500 → 3000`, analyzer `512 → 4096`.
- Added fallback: if FIXES section is missing but DETAILS is present, use
  the DETAILS section as feedback.
- Added synthesised feedback when FIXES is empty:
  `"Unresolved: INCONCLUSIVE:req_eject. Convert to PASS or NOT_IMPLEMENTED."`

---

## 10. Rate Limit (HTTP 429) Between Guardrail Rounds

**Problem:** Each guardrail round sends the full conversation history + design
context (~8K tokens). After 2 rounds in quick succession, the OpenAI TPM
limit triggered a 429 error and crashed the pipeline.

**Fix (two-part):**
1. Exponential backoff retry (20s → 40s → 80s → 120s cap) wrapping the
   agent invocation.
2. Conversation history trimming: between rounds, replace the entire
   tool-call history with 3 messages (initial prompt + round summary +
   correction). Cuts token usage by ~95%.

---

## 11. Qwen3 Reasoning Preamble

**Problem:** Qwen3-Coder outputs a `<think>...</think>` block before the
actual answer. This consumed most of the 4K context budget, leaving no room
for the C function.

**Fix:**
- Add `/no_think` at the start of the system prompt.
- Post-process: strip any residual `<think>...</think>` blocks with regex.
- For robustness: if `msg.content` is empty, fall back to `msg.reasoning_content`.

---

## 12. Req ID Drift Between Iterations

**Problem:** The generator renamed `req_eject_on_timeout` to `req_coin_eject`
in iteration 3. The analyzer's per-ID report was now comparing different
identifiers. A PASS for `req_coin_eject` did not satisfy `req_eject_on_timeout`
in the registry.

**Fix:** Lock req IDs after the first run that emits markers. Send the locked
list to the generator every iteration: *"You MUST emit exactly these req_ids,
no more and no fewer."* The supervisor ignores any marker with an unknown ID.
