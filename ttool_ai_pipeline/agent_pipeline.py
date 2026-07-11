"""
TTool AI Agent Pipeline
-----------------------
Agent-based architecture — compare with pipeline.py (fixed loop).

KEY DIFFERENCE vs pipeline.py:
  pipeline.py      → hardcoded: generate → compile → run → analyze → repeat
  agent_pipeline.py → LLM agent decides what tool to call next at every step

WHY THIS MATTERS:
  In pipeline.py, when a requirement's path isn't exercised (e.g. beverage button
  never fires before the 50s timeout), the LLM has no way to act on that — it
  gets stuck between FAIL / INCONCLUSIVE / NOT_IMPLEMENTED.

  Here the agent can:
    • call read_trace(pattern='CoffeeButton') to check if the button ever fired
    • call search_design(keyword='dispenseBeverage') to confirm the state EXISTS
    • call run_simulation(timeout_seconds=120) to give probabilistic paths more time
    • only mark TEST_NOT_IMPLEMENTED when search_design() proves the design lacks it

TOOLS AVAILABLE TO THE AGENT:
  install_check_function(c_code)      — injects check fn into main.c
  compile_code()                      — make via MSYS2
  run_simulation(timeout_seconds)     — run.x, variable timeout
  read_trace(pattern, max_lines)      — inspect trace, optional filter
  search_design(keyword)              — confirm state/signal exists in SysML
"""

import os
import sys
import shutil
import subprocess
import argparse
import re
from datetime import datetime

from langchain_openai import ChatOpenAI
from langchain_core.tools import tool
import warnings
with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    from langgraph.prebuilt import create_react_agent

# ── CLI (same flags as pipeline.py) ──────────────────────────────────────────
_parser = argparse.ArgumentParser(description="TTool AI Agent Pipeline")
_group  = _parser.add_mutually_exclusive_group(required=True)
_group.add_argument("--mine", action="store_true", help="Use OpenAI (your key)")
_group.add_argument("--prof", action="store_true", help="Use professor's local model")
_parser.add_argument("--repo_name", default=None,
    help="TTool project folder name under TTool/modeling/")
_parser.add_argument("--sysml", default=None,
    help="Optional SysML V2 filename under TTool/sysmlv2/")
_args = _parser.parse_args()

import config
import ttool_exporter
if _args.repo_name:
    config.apply_project(_args.repo_name)
    ttool_exporter.apply_project(_args.repo_name, _args.sysml)
    print(f"[CONFIG] Active project: {_args.repo_name}")

from config import (
    OPENAI_API_KEY,
    RUN_X_PATH,
    TRACE_TXT_PATH,
    GENERATED_SRC_DIR,
    EXECUTABLECODE_DIR,
    RUN_TIMEOUT_SECONDS,
    PROF_API_KEY,
    PROF_BASE_URL,
    PROF_MODEL,
    MODEL,
)
import config as _config

# Project-specific temp subfolder: temp/<ProjectName>/
# This way each project has its own artifacts and clearing only affects the right project.
_PROJECT_NAME = _config.TTOOL_PROJECT.replace(".ttool", "")
TMP_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "temp", _PROJECT_NAME
)
from ttool_exporter import load_ttool_context

# ── LLM (same OpenAI-compatible client, different wrapper for LangChain) ─────
if _args.prof:
    llm = ChatOpenAI(
        base_url=PROF_BASE_URL,
        api_key=PROF_API_KEY,
        model=PROF_MODEL,
        max_tokens=12000,
    )
    print(f"[CONFIG] Agent using professor's model: {PROF_MODEL} @ {PROF_BASE_URL}")
else:
    llm = ChatOpenAI(
        api_key=OPENAI_API_KEY,
        model=MODEL,
        max_tokens=4096,
    )
    print(f"[CONFIG] Agent using OpenAI model: {MODEL}")

# Safety cap: max tool calls the agent can make before we force-stop
MAX_AGENT_STEPS = 60

# ── Shared mutable state (read/written by tools) ──────────────────────────────
# Tools are module-level functions so they share this dict as a side-channel.
_state = {
    "original_main": "",   # content of main.c before we touched it
    "last_stdout":   "",   # stdout from the last run_simulation() call
    "last_trace":    "",   # trace file content from the last run
    "iteration":     0,    # how many check functions have been installed
}

# Design text is set in main() and read by search_design() tool
_design_text: str = ""

# ── Path constants ────────────────────────────────────────────────────────────
_MAIN_C     = os.path.join(GENERATED_SRC_DIR, "main.c")
_MAIN_BAK   = os.path.join(GENERATED_SRC_DIR, "main.c.bak")
_MSYS2_BASH = r"C:\msys64\usr\bin\bash.exe"
_RUN_X_POSIX  = RUN_X_PATH.replace("\\", "/").replace("C:", "/c")
_TRACE_POSIX  = TRACE_TXT_PATH.replace("\\", "/").replace("C:", "/c")


# ═══════════════════════════════════════════════════════════════════════════════
#  TOOLS — each one is a concrete action the agent can take
# ═══════════════════════════════════════════════════════════════════════════════

@tool
def install_check_function(c_code: str) -> str:
    """
    Inject a check_requirements(const char *trace_file) C function into main.c
    and write the assembled file to disk, ready for compilation.

    The function replaces pthread_join calls with:
        sleep(N) + pthread_cancel + check_requirements(argv[1])
    so the check runs after the simulation threads have been running for N seconds.

    Pass ONLY the function body starting with 'void check_requirements'.
    No includes, no main(), no other functions — just the one function.

    Returns 'OK — iteration N' on success or an error string.
    """
    if "void check_requirements" not in c_code:
        return "ERROR: c_code must contain 'void check_requirements'. Pass only the function body."

    original = _state["original_main"]
    if not original:
        return "ERROR: original main.c not loaded. Cannot assemble test binary."

    # ── Inject check call: replace pthread_join block ────────────────────────
    join_pattern = re.compile(r'(\s*)pthread_join\((\w+),\s*NULL\);')
    joins = join_pattern.findall(original)

    if joins:
        indent = joins[0][0]
        cancel_lines = "\n".join(
            f"{indent}pthread_cancel({tname});" for _, tname in joins
        )
        # RUN_TIMEOUT_SECONDS - 5 was too tight: eject fires at t≈50s and the
        # trace file may not be fully flushed before check_requirements reads it.
        # Adding +10 gives a 20s buffer so the trace is always complete.
        sleep_secs = max(RUN_TIMEOUT_SECONDS + 10, 20)
        replacement = (
            f"{indent}sleep({sleep_secs});\n"
            f"{cancel_lines}\n"
            f"{indent}check_requirements(argv[1]);"
        )
        result = join_pattern.sub("", original)
        result = re.sub(r'(\s*return 0;)', f"\n{replacement}\n\\1", result, count=1)
    else:
        result = re.sub(
            r'(\s*return 0;)',
            f"\n  sleep(15);\n  check_requirements(argv[1]);\n\\1",
            original,
            count=1,
        )

    # Inject stdout unbuffering at the very top of check_requirements so every
    # printf is flushed immediately to the pipe, even if the process is killed
    # mid-execution by the communicate timeout.
    c_code = c_code.replace(
        "void check_requirements(const char *trace_file) {",
        "void check_requirements(const char *trace_file) {\n"
        "    setvbuf(stdout, NULL, _IONBF, 0); /* unbuffered — flush every printf */",
        1,
    )

    # Prepend check function + string.h before int main(
    check_block = "#include <string.h>\n\n" + c_code
    result = result.replace("int main(", check_block + "\n\nint main(", 1)

    _state["iteration"] += 1
    iteration = _state["iteration"]

    # Save artifact copy to temp/
    os.makedirs(TMP_DIR, exist_ok=True)
    artifact = os.path.join(TMP_DIR, f"agent_iter{iteration:02d}_test_main.c")
    with open(artifact, "w", encoding="utf-8") as f:
        f.write(result)

    # Install as the real main.c
    with open(_MAIN_C, "w", encoding="utf-8") as f:
        f.write(result)

    return f"OK — check function installed (iteration {iteration}). Call compile_code() next."


@tool
def compile_code() -> str:
    """
    Compile the installed main.c into run.x using make via MSYS2 bash.
    Always deletes the stale run.x first so a failed compile is obvious.

    Returns 'SUCCESS' if run.x was produced, or compiler/linker errors otherwise.
    Fix the C code and call install_check_function() again before retrying.
    """
    # Remove stale binary so its presence proves THIS compile succeeded
    try:
        if os.path.isfile(RUN_X_PATH):
            os.remove(RUN_X_PATH)
    except OSError:
        pass

    # Fix Makefile.src if TTool generated it with Windows backslashes.
    # TTool on Windows writes:  SRCS = \generated_src\main.c \generated_src\Foo.c
    # MSYS2 make needs:         SRCS = generated_src/main.c generated_src/Foo.c
    # Step 1: \generated_src\ → generated_src/   (strip leading backslash + convert)
    # Step 2: any remaining backslash → forward slash
    makefile_src = os.path.join(EXECUTABLECODE_DIR, "Makefile.src")
    if os.path.isfile(makefile_src):
        with open(makefile_src, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        # TTool generates: SRCS = \generated_src\main.c \generated_src\Foo.c
        # We need:        SRCS = generated_src/main.c generated_src/Foo.c
        # Strip leading backslash after '= ' and after ' ', then convert all \ to /
        fixed = content.replace("= \\", "= ").replace(" \\", " ").replace("\\", "/")
        if fixed != content:
            with open(makefile_src, "w", encoding="utf-8") as f:
                f.write(fixed)
            print("[COMPILE] Fixed backslashes in Makefile.src")

    executablecode_dir = EXECUTABLECODE_DIR.replace("\\", "/").replace("C:", "/c")
    bash_cmd = (
        f"export PATH=/mingw64/bin:/usr/bin:$PATH; "
        f"export TMPDIR=/tmp TEMP=/tmp TMP=/tmp; "
        f'cd "{executablecode_dir}" && make clean OS=Windows_NT CC=gcc 2>/dev/null; '
        f'make OS=Windows_NT CC=gcc '
        f'CFLAGS="-Drandom=rand -D_GNU_SOURCE -Wno-unused-variable -Wno-unused-but-set-variable -Wno-implicit-function-declaration" '
        f'LOPT_UNIX="-O1 -pthread -lm" 2>&1'
    )
    try:
        result = subprocess.run(
            [_MSYS2_BASH, "-c", bash_cmd],
            capture_output=True, text=True, timeout=120,
        )
        output = result.stdout + result.stderr
        if result.returncode == 0 and os.path.isfile(RUN_X_PATH):
            return "SUCCESS — run.x produced. Call run_simulation() next."
        return f"COMPILE ERROR (rc={result.returncode}):\n{output[-1200:]}"
    except subprocess.TimeoutExpired:
        return "COMPILE ERROR: make timed out after 120s."


@tool
def run_simulation(timeout_seconds: int = 0) -> str:
    """
    Execute run.x and return stdout (which contains TEST_PASS / TEST_FAIL /
    TEST_INCONCLUSIVE / TEST_NOT_IMPLEMENTED markers printed by check_requirements).

    timeout_seconds: how long to let the simulation run before check_requirements fires.
      0  → use the default from config (currently 60s)
      30 → short run, useful for requirements that are exercised quickly
      120 → longer run, gives probabilistic paths (e.g. button presses) more time
             to be scheduled before the eject timeout fires

    Use a longer timeout when a requirement's precondition was not observed in a
    shorter run — do NOT mark NOT_IMPLEMENTED until you have tried a longer run.

    Returns the program stdout string.
    """
    secs = timeout_seconds if timeout_seconds > 0 else RUN_TIMEOUT_SECONDS

    if not os.path.isfile(RUN_X_PATH):
        return "ERROR: run.x not found. Call compile_code() first."

    # sleep inside binary = RUN_TIMEOUT_SECONDS + 10 (e.g. 70s for default 60s config)
    # check_requirements then reads + processes the trace — allow 45s for that.
    # bash timeout and communicate timeout must both exceed: sleep + check_requirements time.
    _inner_sleep = RUN_TIMEOUT_SECONDS + 10   # matches assemble_test_main (70s)
    _check_budget = 60                         # generous budget for check_requirements
    _total = _inner_sleep + _check_budget      # e.g. 130s
    bash_cmd = (
        f"export PATH=/mingw64/bin:/usr/bin:$PATH; "
        f"export TMPDIR=/tmp; "
        f"timeout {_total + 15} {_RUN_X_POSIX} {_TRACE_POSIX}"
    )
    try:
        proc = subprocess.Popen(
            [_MSYS2_BASH, "-c", bash_cmd],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            stdout_out, stderr_out = proc.communicate(timeout=_total + 10)
            stdout_output = stdout_out + stderr_out
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout_output, _ = proc.communicate()
    except FileNotFoundError:
        return "ERROR: MSYS2 bash not found at C:\\msys64."

    _state["last_stdout"] = stdout_output
    _state["last_trace"]  = _read_trace_file()

    # Save stdout artifact
    os.makedirs(TMP_DIR, exist_ok=True)
    iteration = _state["iteration"]
    run_count = len([
        f for f in os.listdir(TMP_DIR)
        if f.startswith(f"agent_iter{iteration:02d}_stdout")
    ]) + 1
    artifact = os.path.join(TMP_DIR, f"agent_iter{iteration:02d}_stdout_run{run_count}.txt")
    with open(artifact, "w", encoding="utf-8") as f:
        f.write(stdout_output)

    return stdout_output.strip() or "(no stdout produced)"


@tool
def read_trace(pattern: str = "", max_lines: int = 150) -> str:
    """
    Read the execution trace file from the last run_simulation() call.

    pattern  : if given, return only lines containing this string (case-sensitive).
               Examples: 'CoffeeButton', 'state=EjectState', 'block=CoffeeMachine',
                         'channel=ejectCoin', 'type=state_entering'
    max_lines: cap on returned lines (default 150).

    Use this to answer questions like:
      - "Did CoffeeButton ever send a signal?" → pattern='CoffeeButton'
      - "Was EjectState actually entered?"      → pattern='state=EjectState'
      - "What happened to nbOfCoins?"           → pattern='variable=nbOfCoins'

    Returns matching trace lines or a message if none found.
    """
    trace = _state.get("last_trace", "") or _read_trace_file()
    if not trace:
        return "No trace available. Call run_simulation() first."

    lines = trace.splitlines()
    if pattern:
        lines = [l for l in lines if pattern in l]

    lines = lines[:max_lines]
    if not lines:
        return f"No trace lines matching '{pattern}' found in the last run."
    return "\n".join(lines)


@tool
def search_design(keyword: str) -> str:
    """
    Search the SysML V2 design text for a keyword (state name, channel, component,
    transition guard, etc.).

    Use this BEFORE declaring TEST_NOT_IMPLEMENTED for a requirement.
    If the keyword is found, the design supports the scenario — the requirement is
    NOT 'not implemented', it just wasn't exercised in that particular run.

    Examples:
      keyword='dispenseBeverage'   — check if a beverage delivery state exists
      keyword='CoffeeButton'       — check if the coffee button component exists
      keyword='GiveCoffee'         — check for a deliver-coffee channel/transition
      keyword='ejectCoin'          — confirm eject channel is in the design

    Returns matching design lines (up to 50) or 'not found' message.
    """
    global _design_text
    if not _design_text:
        return "Design text not loaded."

    lines = [l for l in _design_text.splitlines() if keyword.lower() in l.lower()]
    if not lines:
        return (
            f"'{keyword}' NOT found in the SysML design. "
            "The design may genuinely lack this capability — TEST_NOT_IMPLEMENTED may be justified."
        )
    return f"'{keyword}' found in design ({len(lines)} lines):\n" + "\n".join(lines[:50])


# ── Internal helper (not a tool — not exposed to the agent) ──────────────────

def _read_trace_file(max_lines: int = 800) -> str:
    if not os.path.exists(TRACE_TXT_PATH):
        return ""
    lines = []
    with open(TRACE_TXT_PATH, "r") as f:
        for _ in range(max_lines):
            line = f.readline()
            if not line:
                break
            lines.append(line)
    return "".join(lines)


# ═══════════════════════════════════════════════════════════════════════════════
#  REQUIREMENT PARSER — extract structured list from TTool requirements text
# ═══════════════════════════════════════════════════════════════════════════════

def _parse_requirements(req_text: str) -> list[dict]:
    """
    Parse the AVATAR requirements text into a list of dicts:
      { 'id': 'req00', 'text': 'A coin not used within 50 seconds must be ejected',
        'kind': 'Functional', 'suggested_id': 'req_coin_ejected_after_timeout' }
    Skips AvatarElementReference and TGComponent entries (not real requirements).
    """
    reqs = []
    current = {}
    text_lines = []

    for line in req_text.splitlines():
        line = line.strip()
        if line.startswith("[Requirement]"):
            if current:
                current["text"] = " ".join(text_lines).strip()
                current["suggested_id"] = _suggest_id(current.get("name",""), current["text"])
                reqs.append(current)
            name = line.replace("[Requirement]", "").strip()
            current = {"name": name}
            text_lines = []
        elif current:
            if line.startswith("textline:"):
                text_lines.append(line.replace("textline:", "").strip())
            elif line.startswith("id:"):
                current["req_id"] = line.replace("id:", "").strip()
            elif line.startswith("kind:"):
                current["kind"] = line.replace("kind:", "").strip()
            elif line.startswith("[") and not line.startswith("[Requirement]"):
                # new block type — save current
                current["text"] = " ".join(text_lines).strip()
                current["suggested_id"] = _suggest_id(current.get("name",""), current["text"])
                reqs.append(current)
                current = {}
                text_lines = []

    if current and text_lines:
        current["text"] = " ".join(text_lines).strip()
        current["suggested_id"] = _suggest_id(current.get("name",""), current["text"])
        reqs.append(current)

    return reqs


def _suggest_id(name: str, text: str) -> str:
    """Generate a snake_case req_id suggestion from name + text."""
    combined = (text or name).lower()
    combined = re.sub(r"[^a-z0-9\s]", "", combined)
    words = combined.split()[:6]
    return "req_" + "_".join(words) if words else f"req_{name.lower()}"


def _build_req_checklist(reqs: list[dict]) -> str:
    """Build the numbered checklist shown to the agent in the initial message."""
    lines = [f"There are {len(reqs)} requirements. You MUST emit exactly one TEST_* marker for EACH:\n"]
    for i, r in enumerate(reqs, 1):
        name = r.get("name", "?")
        text = r.get("text", "")
        rid  = r.get("req_id", "")
        sug  = r.get("suggested_id", "")
        lines.append(f"  {i}. [{name} / id={rid}] \"{text}\"\n     → suggested req_id: {sug}")
    lines.append("\nDo NOT merge, skip, or rename any requirement. One marker per requirement above.")
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════════════════════════
#  AGENT SYSTEM PROMPT
# ═══════════════════════════════════════════════════════════════════════════════

_SYSTEM_PROMPT = """\
You are an expert C verification engineer working on a TTool AVATAR simulation model.
Your goal: verify ALL requirements by writing, installing, compiling, and running a
check_requirements() C function, then iterating until every requirement is resolved.

━━━ MANDATORY WORKFLOW — follow every step, do not skip ━━━
1. Write void check_requirements(const char *trace_file) and call install_check_function().
2. Call compile_code(). If it fails, fix the C and reinstall.
3. Call run_simulation(). Read the stdout — it contains TEST_* markers.
4. After EVERY run, check each marker:
   • TEST_INCONCLUSIVE → you MUST call read_trace(pattern='...') to inspect the trace,
     then call run_simulation(timeout_seconds=120) to give probabilistic paths more time.
     Only after both attempts may you escalate — never skip this step.
   • TEST_FAIL → call read_trace() to confirm the precondition was actually met,
     then fix the check function and reinstall.
   • TEST_NOT_IMPLEMENTED → you MUST call search_design(keyword='...') first to
     confirm the design truly lacks the state/signal. If found → it is INCONCLUSIVE,
     not NOT_IMPLEMENTED.
5. Stop ONLY when every marker is TEST_PASS or TEST_NOT_IMPLEMENTED (confirmed by search_design).

━━━ VERDICT RULES ━━━
TEST_PASS             precondition met AND outcome observed in trace
TEST_FAIL             precondition met BUT expected outcome missing
TEST_INCONCLUSIVE     precondition not observed in this run → must try longer simulation
TEST_NOT_IMPLEMENTED  ONLY after ALL of the following:
                        1. run_simulation(timeout_seconds=120) run at least 3 times
                        2. search_design() called with multiple relevant keywords
                        3. None of the above found evidence of the feature

⚠ TEST_NOT_IMPLEMENTED is a strong claim — it means the DESIGN is broken, not just
  this run. You MUST stress-test it. The supervisor counts how many times you confirmed
  NOT_IMPLEMENTED and will reject it until the count reaches 3.
⚠ You will be restarted with a correction message if you stop with unresolved or
  insufficiently confirmed NOT_IMPLEMENTED markers.

━━━ REQ ID NAMING — CRITICAL ━━━
Use descriptive snake_case names from the requirement text. Examples:
  req_eject_on_timeout        req_wallet_nonneg        req_beverage_after_two_coins
  req_no_beverage_without_coins    req_coin_count_bound    req_eject_reachable
NEVER use: req0, req1, req2, req00, reqN, Req_Availability, Req_CoffeeMachine

The req IDs you emit in your FIRST run are FROZEN for all subsequent iterations.
The supervisor will ignore any marker whose req_id was not in the first run.
Do NOT rename, add, or remove req_ids after the first run — only fix the check logic.

━━━ TIMING TOLERANCE — CRITICAL ━━━
AVATAR simulation has scheduling overhead: an event expected at t=50.0 may appear
at t=50.007 in the trace. NEVER use exact comparisons like `gap > 50.0`.
Always add a tolerance of at least +1.0 second:
  WRONG: if (gap > 50.0)  → false failure due to simulation overhead
  RIGHT: if (gap > 51.0)  → safe, catches real violations only

━━━ EXISTENTIAL REQUIREMENTS ("may", "can", "possible") ━━━
Some requirements state a capability, not a guarantee: "a beverage MAY be delivered".
This means the DESIGN must SUPPORT the scenario, not that it ALWAYS happens.
Verification strategy:
  1. Call search_design() to confirm the relevant state/channel exists in the design.
  2. If found → the design is correct → TEST_PASS (capability exists).
  3. If NOT found → TEST_NOT_IMPLEMENTED (design is missing the feature).
  4. Do NOT emit INCONCLUSIVE for existential reqs just because one simulation
     run didn't exercise the path — that is expected and does not mean failure.

━━━ C FUNCTION RULES ━━━
• stdio.h + string.h only (fopen, fgets, fclose, printf, strstr, strtod, atoi)
• Per requirement: declare precond_<id>=0 and outcome_<id>=0, set to 1 on match
• Qualify ALL events by block:
    strstr(line,"block=CoffeeMachine") && strstr(line,"state=EjectState")
  Never match state/variable names globally — multiple blocks may share names.
• Timestamps: '#N time=<float> ...' — extract with strtod after 'time='.
  Use gap > 51.0 (not 50.0) when checking 50-unit timeouts — see TIMING above.
• Output exactly one marker per requirement:
    TEST_PASS:<req_id> | TEST_FAIL:<req_id> | TEST_INCONCLUSIVE:<req_id> | TEST_NOT_IMPLEMENTED:<req_id>
• No includes, no main(), no other functions — only the void check_requirements body
"""


# ═══════════════════════════════════════════════════════════════════════════════
#  GUARDRAIL HELPERS
# ═══════════════════════════════════════════════════════════════════════════════

# Verdict priority: higher index = better / more final
_VERDICT_PRIORITY = {
    "INCONCLUSIVE":    0,
    "FAIL":            1,
    "NOT_IMPLEMENTED": 2,
    "PASS":            3,
}

# How many additional simulation runs must confirm NOT_IMPLEMENTED before
# the supervisor accepts it as final. First occurrence is never accepted.
_NI_REQUIRED_CONFIRMATIONS = 3


def _parse_markers(stdout: str) -> dict[str, str]:
    """Parse stdout into {req_id: verdict_kind} from one run."""
    markers = re.findall(r"TEST_(PASS|FAIL|INCONCLUSIVE|NOT_IMPLEMENTED):(\w+)", stdout)
    return {rid: kind for kind, rid in markers}


def _extract_req_ids(stdout: str) -> list[str]:
    """
    Extract req_ids from stdout in order, deduplicated.
    Used to lock the canonical req ID list after the first run.
    """
    seen: set[str] = set()
    ids: list[str] = []
    for rid in re.findall(r"TEST_(?:PASS|FAIL|INCONCLUSIVE|NOT_IMPLEMENTED):(\w+)", stdout):
        if rid not in seen:
            seen.add(rid)
            ids.append(rid)
    return ids


def _update_best_verdicts(
    best: dict[str, str],
    latest: dict[str, str],
    locked_ids: list[str] | None = None,
) -> dict[str, str]:
    """
    Merge latest run into best-seen registry.
    If locked_ids is set, silently ignore any req_id not in the locked list
    so renamed/invented IDs from later iterations don't pollute the registry.
    Verdict only improves — PASS is never overwritten by a worse result.
    """
    merged = dict(best)
    for rid, kind in latest.items():
        if locked_ids is not None and rid not in locked_ids:
            continue   # wrong ID — agent drifted, ignore it
        prev = merged.get(rid)
        if prev is None or _VERDICT_PRIORITY[kind] > _VERDICT_PRIORITY[prev]:
            merged[rid] = kind
    return merged


def _update_ni_counters(
    ni_counters: dict[str, int],
    latest: dict[str, str],
) -> dict[str, int]:
    """
    For every req_id that appeared as NOT_IMPLEMENTED in this run,
    increment its confirmation counter.
    """
    updated = dict(ni_counters)
    for rid, kind in latest.items():
        if kind == "NOT_IMPLEMENTED":
            updated[rid] = updated.get(rid, 0) + 1
    return updated


def _ni_unverified(
    best: dict[str, str],
    ni_counters: dict[str, int],
) -> list[str]:
    """
    Return req_ids whose best verdict is NOT_IMPLEMENTED but that have not
    yet been confirmed by _NI_REQUIRED_CONFIRMATIONS consecutive runs.
    """
    return [
        rid for rid, kind in best.items()
        if kind == "NOT_IMPLEMENTED"
        and ni_counters.get(rid, 0) < _NI_REQUIRED_CONFIRMATIONS
    ]


def _still_unresolved(best: dict[str, str]) -> list[str]:
    """Return req_ids whose best-seen verdict is still FAIL or INCONCLUSIVE."""
    return [
        f"{kind}:{rid}" for rid, kind in best.items()
        if kind in ("FAIL", "INCONCLUSIVE")
    ]


def _missing_coverage(
    best: dict[str, str],
    expected_count: int,
) -> str:
    """
    Return a warning string if the agent emitted fewer markers than expected,
    meaning some requirements were skipped entirely.
    """
    actual = len(best)
    if actual < expected_count:
        return (
            f"⚠ COVERAGE GAP: Only {actual} requirement(s) have markers, "
            f"but the model has {expected_count}. "
            f"You are MISSING {expected_count - actual} requirement(s). "
            "Every requirement in the numbered checklist must have exactly one TEST_* marker."
        )
    return ""


def _build_correction_message(
    unresolved: list[str],
    locked: list[str],
    ni_pending: list[str],
    ni_counters: dict[str, int],
    locked_req_ids: list[str] | None = None,
) -> str:
    """
    Build the supervisor correction message.
    - unresolved  : FAIL / INCONCLUSIVE requirements
    - locked      : already PASS — must not be touched
    - ni_pending  : NOT_IMPLEMENTED claims that need stress-testing
    - ni_counters : current confirmation counts per req_id
    """
    sections = []

    if unresolved:
        lines = "\n".join(f"  • {u}" for u in unresolved)
        sections.append(
            "⛔ UNRESOLVED — still FAIL or INCONCLUSIVE:\n" + lines + "\n\n"
            "For each one:\n"
            "  a. Call read_trace(pattern='...') to inspect the trace.\n"
            "  b. Call run_simulation(timeout_seconds=120) if precondition not observed.\n"
            "  c. Call search_design(keyword='...') before escalating to NOT_IMPLEMENTED.\n"
            "  d. Fix ONLY that requirement's check logic, reinstall, recompile, rerun."
        )

    if ni_pending:
        ni_lines = "\n".join(
            f"  ⚠ {rid}  (confirmed {ni_counters.get(rid,0)}/{_NI_REQUIRED_CONFIRMATIONS} times)"
            for rid in ni_pending
        )
        sections.append(
            "🔬 NOT_IMPLEMENTED STRESS TEST — these need more evidence:\n"
            + ni_lines + "\n\n"
            "NOT_IMPLEMENTED is a strong claim — it means the design itself is missing\n"
            "this feature. You must prove it, not just assume it. For each one:\n"
            f"  1. Run run_simulation(timeout_seconds=120) at least "
            f"{_NI_REQUIRED_CONFIRMATIONS} times total to rule out probabilistic misses.\n"
            "  2. Call search_design(keyword='...') with multiple keywords related to\n"
            "     this requirement (state names, channel names, component names).\n"
            "  3. Only if search_design finds nothing AND all runs confirm absence:\n"
            "     keep TEST_NOT_IMPLEMENTED. Otherwise fix the check function."
        )

    if locked:
        lock_lines = "\n".join(f"  ✓ {r}" for r in locked)
        sections.append(
            "━━━ LOCKED — do NOT modify their check logic ━━━\n" + lock_lines
        )

    # Always append the locked ID list so the agent can never drift
    if locked_req_ids:
        id_list = ", ".join(locked_req_ids)
        sections.append(
            "━━━ REQ IDs ARE FROZEN — use EXACTLY these, no more, no fewer ━━━\n"
            f"  {id_list}\n\n"
            "NEVER rename, add, or remove a req_id. Every printf in your check function\n"
            "must use one of the IDs above. Any marker with a different ID is ignored."
        )

    reminders = (
        "━━━ REMINDERS ━━━\n"
        "• TIMING: use gap > 51.0 (not 50.0) for 50-unit timeout checks — "
        "simulation overhead means events appear at t=50.007, not t=50.000 exactly.\n"
        "• EXISTENTIAL reqs ('may', 'can', 'possible'): call search_design() to confirm "
        "the capability exists in the design → if found emit TEST_PASS, not INCONCLUSIVE."
    )
    sections.append(reminders)

    header = "⛔ GUARDRAIL: You stopped before all requirements are fully verified.\n\n"
    return header + "\n\n".join(sections) + "\n\nDo NOT stop until every requirement is TEST_PASS or confirmed TEST_NOT_IMPLEMENTED."


def _save_report(
    final_msg: str,
    guard_round: int,
    best: dict[str, str],
    ni_counters: dict[str, int],
):
    """Write the final agent report to temp/."""
    os.makedirs(TMP_DIR, exist_ok=True)
    report_path = os.path.join(TMP_DIR, "agent_final_report.txt")
    icon = {"PASS": "✓", "FAIL": "✗", "INCONCLUSIVE": "?", "NOT_IMPLEMENTED": "⚠"}
    summary_lines = []
    for rid, kind in sorted(best.items()):
        extra = ""
        if kind == "NOT_IMPLEMENTED":
            count = ni_counters.get(rid, 0)
            extra = f"  [{count}/{_NI_REQUIRED_CONFIRMATIONS} confirmations]"
        summary_lines.append(f"  {icon.get(kind,' ')} TEST_{kind}:{rid}{extra}")
    summary = "\n".join(summary_lines)

    with open(report_path, "w", encoding="utf-8") as f:
        f.write(f"TTool AI Agent Pipeline — {datetime.now()}\n")
        f.write(f"Guardrail rounds: {guard_round}\n")
        f.write("=" * 55 + "\n\n")
        f.write("BEST-SEEN VERDICTS (across all runs):\n")
        f.write(summary + "\n\n")
        f.write("=" * 55 + "\n\n")
        if final_msg.strip():
            f.write(final_msg)
        else:
            f.write("(agent returned empty final message — verdict summary above is authoritative)")
    return report_path


# ═══════════════════════════════════════════════════════════════════════════════
#  MAIN
# ═══════════════════════════════════════════════════════════════════════════════

# How many times the supervisor will re-invoke the agent after an early stop
MAX_GUARD_ROUNDS = 5

def main():
    global _design_text

    print("\n" + "=" * 55)
    print("  TTool AI Agent Pipeline")
    print(f"  Project : {_PROJECT_NAME}")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 55 + "\n")

    # ── Validate project layout ───────────────────────────────────────────────
    project_dir = os.path.join(config.TTOOL_ROOT, "modeling", config.TTOOL_PROJECT)
    if not os.path.isdir(project_dir):
        print(f"[ERROR] Project folder not found: {project_dir}"); sys.exit(1)
    if not os.path.isdir(EXECUTABLECODE_DIR):
        print(f"[ERROR] No compiled code: {EXECUTABLECODE_DIR}"); sys.exit(1)
    if not os.path.isfile(_MAIN_C):
        print(f"[ERROR] main.c missing: {_MAIN_C}"); sys.exit(1)
    print(f"[CHECK] Project layout OK: {project_dir}")

    # ── Load TTool context ────────────────────────────────────────────────────
    ctx          = load_ttool_context()
    requirements = ctx.get("requirements_text", "")
    _design_text = ctx.get("sysml_design", "")

    if not requirements or requirements.startswith("(unavailable"):
        print("[ERROR] Could not load requirements from TTool XML."); sys.exit(1)

    # Parse requirements into structured list for coverage checking
    parsed_reqs   = _parse_requirements(requirements)
    expected_count = len(parsed_reqs)
    req_checklist  = _build_req_checklist(parsed_reqs)

    print(f"[REQ]    Requirements: {len(requirements)} chars — {expected_count} requirements parsed")
    for r in parsed_reqs:
        print(f"         • [{r.get('name','?')} id={r.get('req_id','?')}] {r.get('text','')[:60]}")
    print(f"[DESIGN] SysML design: {len(_design_text)} chars")

    # ── Load + backup original main.c ─────────────────────────────────────────
    with open(_MAIN_C, "r") as f:
        _state["original_main"] = f.read()
    if not os.path.isfile(_MAIN_BAK):
        shutil.copy2(_MAIN_C, _MAIN_BAK)
        print("[MAIN] Original main.c backed up.")

    # Clear only this project's subfolder — other projects are untouched
    if os.path.isdir(TMP_DIR):
        shutil.rmtree(TMP_DIR)
    os.makedirs(TMP_DIR, exist_ok=True)
    print(f"[TEMP] Project folder: {TMP_DIR}")

    # ── Build agent ───────────────────────────────────────────────────────────
    tools = [
        install_check_function,
        compile_code,
        run_simulation,
        read_trace,
        search_design,
    ]
    agent = create_react_agent(llm, tools, prompt=_SYSTEM_PROMPT)

    # Conversation history — persisted across guardrail rounds so the agent
    # keeps full context of everything it has done so far.
    messages = [
        {
            "role": "user",
            "content": (
                "Verify ALL requirements listed below. "
                "You must emit exactly one TEST_* marker per requirement — no merging, no skipping.\n\n"
                f"=== REQUIREMENT CHECKLIST ===\n{req_checklist}\n\n"
                f"=== FULL REQUIREMENTS TEXT ===\n{requirements}\n\n"
                f"=== SYSML DESIGN ===\n{_design_text}"
            ),
        }
    ]

    final_msg      = ""
    guard_round    = 0
    # best_verdicts  : {req_id → best verdict seen across ALL runs}
    # ni_counters    : {req_id → how many runs confirmed NOT_IMPLEMENTED}
    # locked_req_ids : canonical req ID list, frozen after the first run with markers
    best_verdicts:  dict[str, str]      = {}
    ni_counters:    dict[str, int]      = {}
    locked_req_ids: list[str] | None    = None
    coverage_warn:  str                 = ""

    try:
        # ── Supervisor / guardrail loop ───────────────────────────────────────
        # After each agent invocation:
        #   1. Merge ALL stdout files from this round into best_verdicts
        #   2. Derive what's still unresolved using best-seen (not just last run)
        #   3. Send a correction that names locked (already PASS) reqs explicitly
        while guard_round <= MAX_GUARD_ROUNDS:
            guard_round += 1
            print(f"\n[SUPERVISOR] Invoking agent (round {guard_round}/{MAX_GUARD_ROUNDS + 1})...")

            # Retry on rate-limit (429) with exponential backoff
            _retry_delay = 20
            for _attempt in range(4):
                try:
                    result = agent.invoke(
                        {"messages": messages},
                        config={"recursion_limit": MAX_AGENT_STEPS},
                    )
                    break
                except Exception as e:
                    if "429" in str(e) or "rate_limit" in str(e).lower():
                        print(f"  [RATE LIMIT] Waiting {_retry_delay}s before retry "
                              f"(attempt {_attempt+1}/4)...")
                        import time; time.sleep(_retry_delay)
                        _retry_delay = min(_retry_delay * 2, 120)
                    else:
                        raise

            final_msg = result["messages"][-1].content or ""

            # ── Collect ALL stdout files written in this round ────────────────
            # The agent may have called run_simulation multiple times; each call
            # writes a separate file. Merge them all into best_verdicts so a PASS
            # from any run is never lost.
            stdout_files = sorted(
                f for f in os.listdir(TMP_DIR)
                if f.startswith("agent_iter") and "_stdout_" in f
            )
            for fname in stdout_files:
                fpath = os.path.join(TMP_DIR, fname)
                try:
                    with open(fpath, "r") as fh:
                        content = fh.read()
                    latest = _parse_markers(content)
                    if not latest:
                        continue

                    # Lock req IDs from the very first stdout that has markers
                    if locked_req_ids is None:
                        locked_req_ids = _extract_req_ids(content)
                        print(f"  [LOCK] Req IDs locked from {fname}: {locked_req_ids}")

                    before        = dict(best_verdicts)
                    best_verdicts = _update_best_verdicts(best_verdicts, latest, locked_req_ids)
                    ni_counters   = _update_ni_counters(ni_counters, latest)
                    improved = {r: v for r, v in best_verdicts.items() if before.get(r) != v}
                    if improved:
                        print(f"  [BEST] Updated from {fname}: {improved}")
                except OSError:
                    pass

            # ── Determine status using best-seen verdicts ─────────────────────
            unresolved    = _still_unresolved(best_verdicts)
            ni_pending    = _ni_unverified(best_verdicts, ni_counters)
            coverage_warn = _missing_coverage(best_verdicts, expected_count)
            locked        = [f"{v}:{r}" for r, v in best_verdicts.items()
                             if v == "PASS" or
                             (v == "NOT_IMPLEMENTED" and ni_counters.get(r, 0) >= _NI_REQUIRED_CONFIRMATIONS)]
            has_any       = bool(best_verdicts)

            print(f"  [BEST]       verdicts : {best_verdicts}")
            print(f"  [BEST]  NI counters   : {ni_counters}")
            print(f"  [BEST]  Coverage      : {len(best_verdicts)}/{expected_count} requirements")
            if ni_pending:
                print(f"  [BEST]  NI pending    : {ni_pending} (need {_NI_REQUIRED_CONFIRMATIONS} confirmations)")
            if coverage_warn:
                print(f"  [BEST]  {coverage_warn}")

            if not has_any:
                print("[SUPERVISOR] No TEST_* markers found anywhere — forcing retry.")
                correction = (
                    "⛔ GUARDRAIL: No TEST_* markers were found in any program output. "
                    "You must: install_check_function → compile_code → run_simulation "
                    "before stopping. Start from the beginning.\n\n"
                    f"{req_checklist}"
                )
            elif not unresolved and not ni_pending and not coverage_warn:
                print("[SUPERVISOR] All requirements fully resolved and verified. ✓")
                break
            else:
                print(f"[SUPERVISOR] Still needs work → unresolved={unresolved}, "
                      f"ni_pending={ni_pending}, coverage={len(best_verdicts)}/{expected_count}")
                correction = _build_correction_message(
                    unresolved, locked, ni_pending, ni_counters, locked_req_ids
                )
                # Prepend coverage warning if applicable
                if coverage_warn:
                    correction = coverage_warn + "\n\n" + req_checklist + "\n\n" + correction

            if guard_round > MAX_GUARD_ROUNDS:
                print(f"[SUPERVISOR] Max guardrail rounds ({MAX_GUARD_ROUNDS}) reached — stopping.")
                break

            # ── Trim conversation history to avoid TPM rate limits ────────────
            # Keep only: initial user message + agent's last summary + correction.
            # Dropping all intermediate tool calls dramatically cuts token count
            # between rounds while preserving full context for the next invocation.
            icon_map_s = {"PASS": "✓", "FAIL": "✗", "INCONCLUSIVE": "?", "NOT_IMPLEMENTED": "⚠"}
            verdicts_summary = "Current best-seen verdicts:\n" + "\n".join(
                f"  {icon_map_s.get(v,' ')} {v}:{r}" + (
                    f"  [{ni_counters.get(r,0)}/{_NI_REQUIRED_CONFIRMATIONS} NI confirmations]"
                    if v == "NOT_IMPLEMENTED" else ""
                )
                for r, v in sorted(best_verdicts.items())
            )
            messages = [
                messages[0],   # initial user message (requirements + design)
                {
                    "role": "assistant",
                    "content": (
                        f"[Round {guard_round} summary]\n"
                        f"{verdicts_summary}\n\n"
                        f"{final_msg[:500] if final_msg else '(no summary)'}"
                    ),
                },
                {"role": "user", "content": correction},
            ]
            print(f"[SUPERVISOR] Correction sent → {len(unresolved)} unresolved, "
                  f"{len(ni_pending)} NI-pending, {len(locked)} locked. "
                  f"History trimmed to 3 messages.")

        # ── Final report ─────────────────────────────────────────────────────
        icon_map = {"PASS": "✓", "FAIL": "✗", "INCONCLUSIVE": "?", "NOT_IMPLEMENTED": "⚠"}
        print("\n" + "=" * 55)
        print("  AGENT FINAL REPORT  (best-seen across all runs)")
        print(f"  Coverage: {len(best_verdicts)}/{expected_count} requirements")
        print("=" * 55)
        for rid, kind in sorted(best_verdicts.items()):
            print(f"  {icon_map.get(kind,' ')} TEST_{kind}:{rid}")
        if coverage_warn:
            print(f"\n  {coverage_warn}")

        print(f"\nAgent last message:\n{final_msg or '(empty)'}")

        report_path = _save_report(final_msg, guard_round, best_verdicts, ni_counters)
        print(f"\n[AGENT] Report saved: {report_path}")

    finally:
        if os.path.isfile(_MAIN_BAK):
            shutil.copy2(_MAIN_BAK, _MAIN_C)
            os.remove(_MAIN_BAK)
            print("[MAIN] Original main.c restored.")


if __name__ == "__main__":
    main()
