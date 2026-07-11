"""
TTool AI Testing Pipeline
--------------------------
1. LLM reads requirements + generated C code
2. LLM generates a single C test file (replaces main.c) covering ALL requirements
3. System is recompiled with the test main
4. run.x is executed; stdout + trace captured
5. LLM checks TEST_PASS:<id> / TEST_FAIL:<id> markers printed by the C test
6. If any FAIL: LLM rewrites the C test with fixes and loops
7. Original main.c is always restored at the end
"""

import subprocess
import os
import shutil
import argparse
from openai import OpenAI
from datetime import datetime

# ─── Parse CLI flags first (so --repo_name can override paths) ───────
_parser = argparse.ArgumentParser(description="TTool AI Testing Pipeline")
_group  = _parser.add_mutually_exclusive_group(required=True)
_group.add_argument("--mine", action="store_true", help="Use OpenAI (your key)")
_group.add_argument("--prof", action="store_true", help="Use professor's local model")
_parser.add_argument(
    "--repo_name",
    default=None,
    help="TTool project folder name under TTool/modeling/ (e.g. "
         "MicroWaveOven_SafetySecurity_fullMethodo.ttool). Defaults to "
         "config.TTOOL_PROJECT.",
)
_parser.add_argument(
    "--sysml",
    default=None,
    help="Optional SysML V2 filename under TTool/sysmlv2/. If omitted, "
         "derived from --repo_name.",
)
_args = _parser.parse_args()

# Apply project override BEFORE pulling path constants out of config / exporter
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
    COMPILE_CMD,
    RUN_TIMEOUT_SECONDS,
    MODEL,
    TMP_DIR,
    PROF_API_KEY,
    PROF_BASE_URL,
    PROF_MODEL,
)
from ttool_exporter import load_ttool_context


# ─── Validate project layout before doing anything heavy ───────
def _validate_project():
    project_dir = os.path.join(config.TTOOL_ROOT, "modeling", config.TTOOL_PROJECT)
    if not os.path.isdir(project_dir):
        print(f"[ERROR] Project folder not found: {project_dir}")
        print(f"        Check that '{config.TTOOL_PROJECT}' exists under "
              f"{os.path.join(config.TTOOL_ROOT, 'modeling')}.")
        print(f"        Use --repo_name <folder>.ttool to pick a different project.")
        sys.exit(1)

    if not os.path.isfile(ttool_exporter.DESIGN_XML):
        print(f"[ERROR] TTool model XML not found: {ttool_exporter.DESIGN_XML}")
        print(f"        The project folder exists but contains no readable .xml model.")
        sys.exit(1)

    if not os.path.isdir(EXECUTABLECODE_DIR):
        print(f"[ERROR] Project '{config.TTOOL_PROJECT}' has not been compiled in TTool yet.")
        print(f"        Missing: {EXECUTABLECODE_DIR}")
        print(f"        In TTool: open the project, then "
              f"AVATAR -> Code generation -> Executable code (C posix).")
        sys.exit(1)

    if not os.path.isdir(GENERATED_SRC_DIR) or not os.path.isfile(
        os.path.join(GENERATED_SRC_DIR, "main.c")
    ):
        print(f"[ERROR] No generated C sources found in: {GENERATED_SRC_DIR}")
        print(f"        TTool produced AVATAR_executablecode but not the C files.")
        print(f"        Re-run code generation in TTool (Executable code, C posix).")
        sys.exit(1)

    print(f"[CHECK] Project layout OK: {project_dir}")


import sys
_validate_project()


if _args.prof:
    client         = OpenAI(api_key=PROF_API_KEY, base_url=PROF_BASE_URL)
    ACTIVE_MODEL   = PROF_MODEL
    MAX_CODE_CHARS = 1500
    # qwen3.6 is a reasoning model: it burns ~1000-3000 tokens on hidden
    # thinking before producing actual output. Need a generous budget so
    # both fit before finish_reason="length" kicks in.
    MAX_GEN_TOKENS      = 10000
    MAX_ANALYZER_TOKENS = 10000
    print(f"[CONFIG] Using professor's model: {PROF_MODEL} @ {PROF_BASE_URL}")
else:
    client         = OpenAI(api_key=OPENAI_API_KEY)
    ACTIVE_MODEL   = MODEL
    MAX_CODE_CHARS = None   # gpt-4o has 128K context
    MAX_GEN_TOKENS      = 2048
    MAX_ANALYZER_TOKENS = 4096
    print(f"[CONFIG] Using OpenAI model: {MODEL}")

MAX_ITERATIONS = 8


def _trim_code(code: str) -> str:
    """Truncate C code when running against a small-context model."""
    if MAX_CODE_CHARS and len(code) > MAX_CODE_CHARS:
        print(f"[CONFIG] Truncating C code: {len(code)} → {MAX_CODE_CHARS} chars (context limit)")
        return code[:MAX_CODE_CHARS] + "\n// ... (truncated)"
    return code


# ─── temp/ artifact helpers ──────────────────────────────────

def init_temp_dir():
    """Clear and recreate the temp/ folder at the start of each run."""
    if os.path.exists(TMP_DIR):
        shutil.rmtree(TMP_DIR)
    os.makedirs(TMP_DIR)
    print(f"[TEMP] Artifact folder ready: {TMP_DIR}")


def save_c_test(iteration: int, c_code: str):
    """Save the generated C test file to temp/."""
    filename = f"iter{iteration:02d}_test_main.c"
    filepath = os.path.join(TMP_DIR, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(c_code)
    print(f"  [TEMP] C test saved: {filename}")


def save_output_report(iteration: int, run_result: dict, analysis: str, verdict: str):
    """Save the execution output + LLM analysis to temp/."""
    filename = f"iter{iteration:02d}_output_{verdict}.txt"
    filepath = os.path.join(TMP_DIR, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(f"Iteration #{iteration}  |  Overall Verdict: {verdict}\n")
        f.write("=" * 60 + "\n\n")
        f.write(f"PROGRAM STDOUT:\n{run_result['stdout'] or '(none)'}\n\n")
        f.write("-" * 60 + "\n")
        f.write(f"EXECUTION TRACE (first 100 lines):\n{run_result['trace'] or '(none)'}\n\n")
        f.write("-" * 60 + "\n")
        f.write(f"LLM ANALYSIS:\n{analysis}\n")
    print(f"  [TEMP] Output report saved: {filename}")


# ─── Load TTool context ───────────────────────────────────────

def load_ttool_requirements() -> tuple[str, str]:
    """Returns (requirements, sysml_design) as separate strings."""
    ctx = load_ttool_context()

    requirements = ctx.get("requirements_text", "")
    if not requirements or requirements.startswith("(unavailable"):
        raise RuntimeError("Could not extract AVATAR Requirements from the TTool model.")

    sysml_design = ctx.get("sysml_design", "")
    if not sysml_design or sysml_design.startswith("(unavailable"):
        print("[WARN] AVATAR Design SysML unavailable — analysis will run without it.")
        sysml_design = ""

    print(f"[REQ]    Requirements loaded ({len(requirements)} chars)")
    print(f"[DESIGN] SysML design loaded ({len(sysml_design)} chars)")
    return requirements, sysml_design


def collect_c_code(generated_src_dir: str) -> str:
    """Reads ALL .c files and returns them combined with filenames as headers."""
    if not os.path.exists(generated_src_dir):
        print(f"[WARN] generated_src not found at: {generated_src_dir}")
        return "No C code found."

    c_files = sorted(f for f in os.listdir(generated_src_dir) if f.endswith(".c"))
    if not c_files:
        print("[WARN] No .c files found in generated_src.")
        return "No C code found."

    combined = []
    for filename in c_files:
        filepath = os.path.join(generated_src_dir, filename)
        with open(filepath, "r", errors="ignore") as f:
            content = f.read()
        combined.append(f"// ===== {filename} =====\n{content}")
        print(f"[CODE] Read: {filename} ({len(content)} chars)")
    return "\n\n".join(combined)


# ─── Step 1: Generate check function only ────────────────────

def generate_check_function(
    requirements: str,
    sysml_design: str,
    feedback: str = "",
    previous_check: str = "",
    last_trace: str = "",
    locked_req_ids: list = None,
) -> str:
    """
    LLM generates ONLY a void check_requirements(const char *trace_file) function.
    It reads the trace file and prints TEST_PASS/TEST_FAIL per requirement.
    No thread setup, no main() — the pipeline injects it into the original main.c.
    """
    print("[LLM] Generating check_requirements() function...")

    feedback_section = ""
    if locked_req_ids:
        feedback_section += (
            "\nREQUIREMENT IDs ARE LOCKED — you MUST emit exactly these req_ids, "
            "no more and no fewer, in the same order:\n  "
            + ", ".join(locked_req_ids)
            + "\nDo NOT rename, add, or remove any req_id from this list.\n"
        )
    if last_trace:
        # Give the generator the actual trace so it can write correct strstr patterns.
        # Cap at 150 lines so the prompt stays within context.
        trace_lines = last_trace.splitlines()[:150]
        feedback_section += (
            "\nActual execution trace from the previous run "
            f"({len(trace_lines)} lines shown). "
            "Use the exact field names and values you see here to write correct strstr() patterns:\n"
            + "\n".join(trace_lines)
            + "\n"
        )
    if feedback:
        feedback_section += f"\nPrevious attempt failed. Apply these fixes:\n{feedback}\n"
    if previous_check:
        # Show the LLM the exact code it produced last iteration so the fixes
        # can be applied to specific lines, not re-imagined from scratch.
        feedback_section += (
            "\nThis is the check_requirements() function the previous iteration "
            "produced — modify it to apply the fixes above, do not rewrite from "
            "scratch:\n\n"
            + previous_check
            + "\n"
        )

    gen_messages = [
        {
            "role": "system",
            "content": (
                "/no_think\n"
                "You are an expert C programmer and formal verification engineer. "
                "Output ONLY a single C function. No markdown, no main(), no includes, no explanations. "
                "Do not produce any <think> reasoning block — emit the function directly."
            )
        },
        {
            "role": "user",
            "content": (
                    f"Requirements to verify:\n{requirements}\n\n"
                    f"AVATAR SysML design — exact state names, channel names and attribute names in the trace:\n{sysml_design}\n\n"
                    f"{feedback_section}"
                    "Write exactly this C function:\n\n"
                    "void check_requirements(const char *trace_file) {\n"
                    "    // open trace_file, scan it line by line\n"
                    "    // for each requirement: decide PASS / FAIL / INCONCLUSIVE / NOT_IMPLEMENTED\n"
                    "}\n\n"
                    "=== CRITICAL VERIFICATION LOGIC ===\n"
                    "Each requirement has THREE parts. You MUST reason about all three:\n"
                    "  1. PRECONDITION  - the trace pattern that indicates the scenario was exercised\n"
                    "                     (e.g. for req_eject: the machine entered WaitingForSecondCoin\n"
                    "                      AND no second putCoin arrived before the timeout)\n"
                    "  2. OUTCOME       - what must happen once the precondition holds\n"
                    "                     (e.g. state=EjectState appears shortly after)\n"
                    "  3. VERDICT       - combine precondition + outcome:\n"
                    "       * precondition met AND outcome met           -> TEST_PASS:<req_id>\n"
                    "       * precondition met AND outcome NOT met       -> TEST_FAIL:<req_id>\n"
                    "       * precondition NOT met in this run           -> TEST_INCONCLUSIVE:<req_id>\n"
                    "         (means: this run did not exercise the scenario. NEVER mark FAIL here.)\n"
                    "       * design genuinely lacks the states/signals  -> TEST_NOT_IMPLEMENTED:<req_id>\n"
                    "         (use ONLY when the AVATAR/SysML design has no state/signal capable of\n"
                    "          producing the precondition or outcome. Requires human design fix.)\n"
                    "\n"
                    "STRICT POLICY: TEST_INCONCLUSIVE is NOT an acceptable final answer for a requirement.\n"
                    "If a previous iteration emitted INCONCLUSIVE, this iteration MUST either:\n"
                    "  (a) widen the matcher so the precondition IS detected from the trace and the\n"
                    "      requirement turns into TEST_PASS or TEST_FAIL, or\n"
                    "  (b) inspect the AVATAR/SysML design context above and confirm the design has no\n"
                    "      way to reach the scenario, then emit TEST_NOT_IMPLEMENTED.\n"
                    "Do NOT keep emitting INCONCLUSIVE indefinitely.\n"
                    "\n"
                    "This distinction matters because simulations are probabilistic: a conditional\n"
                    "requirement like 'IF a coin sits idle for 50 time units THEN eject' cannot be\n"
                    "falsified by a run where a second coin happens to arrive in time. Such a run is\n"
                    "INCONCLUSIVE, not FAIL — but a re-run with broader matching often promotes it.\n"
                    "\n"
                    "=== IMPLEMENTATION RULES ===\n"
                    "- Use only stdio.h + string.h functions (fopen, fgets, fclose, printf, strstr, strtod, atoi)\n"
                    "- For every requirement, declare TWO flags: precond_<id> and outcome_<id>,\n"
                    "  both initialised to 0. Set them to 1 only when the expected string is found.\n"
                    "- Extract timestamps from trace lines starting with '#<n> time=<float>' when\n"
                    "  you need to reason about delays (use strtod after finding 'time=').\n"
                    "- ALWAYS qualify events by block when a variable or state belongs to a specific\n"
                    "  component. TTool traces look like:\n"
                    "     '#12 time=... block=CoffeeMachine type=variable_modification variable=nbOfCoins setTo=2'\n"
                    "     '#7  time=... block=CoffeeMachine type=state_entering state=EjectState'\n"
                    "  When you check a variable/state of block X, your strstr must include 'block=X'\n"
                    "  AND the variable/state tag, both in the same line. Do NOT match 'nbOfCoins' or\n"
                    "  'EjectState' globally - multiple blocks can have same-named variables/states.\n"
                    "- For safety/invariant requirements (e.g. wallet non-negative), the precondition\n"
                    "  is trivially true: scan all 'setTo=' values on the relevant block; FAIL on any\n"
                    "  negative, PASS otherwise.\n"
                    "- REQ ID NAMING (mandatory): use human-readable snake_case names derived from the\n"
                    "  requirement text. NEVER use req0/req1/req2/reqN. Examples of good names:\n"
                    "     req_eject_on_timeout, req_wallet_nonneg, req_beverage_after_two_coins,\n"
                    "     req_no_beverage_without_coins, req_coin_count_upper_bound.\n"
                    "- At the end, for each requirement print exactly one of:\n"
                    "      TEST_PASS:<req_id>\n"
                    "      TEST_FAIL:<req_id>\n"
                    "      TEST_INCONCLUSIVE:<req_id>\n"
                    "      TEST_NOT_IMPLEMENTED:<req_id>\n"
                    "- The set of <req_id>s you emit MUST be identical across every iteration. Never\n"
                    "  drop a requirement to make the verdict converge — fix it instead.\n"
                    "- No includes, no main(), no other functions. Output only the function body,\n"
                    "  starting with 'void check_requirements'."
                )
        }
    ]

    def _extract(resp) -> str:
        import re as _re
        msg = resp.choices[0].message
        # qwen3.6 is a thinking model: content is empty, code is in reasoning_content
        raw = (msg.content or "").strip() or (getattr(msg, "reasoning_content", None) or "").strip()
        raw = _re.sub(r"<think>.*?</think>", "", raw, flags=_re.DOTALL).strip()
        # Pick the last ```c...``` block that contains the function
        blocks = _re.findall(r"```(?:c|C)?\n(.*?)```", raw, flags=_re.DOTALL)
        for candidate in reversed(blocks):
            if "void check_requirements" in candidate:
                return candidate.strip()
        # No code fence — slice from the function signature onward
        idx = raw.find("void check_requirements")
        if idx != -1:
            raw = _re.sub(r"```.*$", "", raw[idx:], flags=_re.DOTALL)
        return raw.strip()

    def _call_generator():
        return client.chat.completions.create(
            model=ACTIVE_MODEL,
            max_tokens=MAX_GEN_TOKENS,
            messages=gen_messages,
        )

    response = _call_generator()
    code = _extract(response)
    # Treat empty / structurally-invalid output as a generation failure and
    # retry once. LM Studio occasionally returns empty completions when the
    # model is warming up or queuing.
    if "void check_requirements" not in code:
        print("[GUARDRAIL] Generator returned no check_requirements function — retrying once...")
        response = _call_generator()
        code = _extract(response)
    if "void check_requirements" not in code:
        # Still empty after retry — propagate so the loop's compile step fails
        # explicitly with a clear error rather than silently running a stale
        # binary.
        raise RuntimeError(
            "Generator returned no usable C code after one retry. "
            "Check LM Studio is reachable and the model is loaded."
        )
    return code


def assemble_test_main(original_main: str, check_func: str) -> str:
    """
    Injects check_requirements() into the original main.c:
    - Replaces pthread_join calls with sleep(15) + pthread_cancel + check_requirements(argv[1])
    - Prepends the check function before main()
    """
    import re

    # Replace each pthread_join(...) with pthread_cancel(...)
    # and collect the thread variable names
    join_pattern = re.compile(r'(\s*)pthread_join\((\w+),\s*NULL\);')
    joins = join_pattern.findall(original_main)

    if joins:
        # Build replacement block: sleep + cancels + check call
        indent = joins[0][0]
        cancel_lines = "\n".join(
            f"{indent}pthread_cancel({tname});" for _, tname in joins
        )
        # RUN_TIMEOUT_SECONDS - 5 was too tight: eject fires at t≈50s and the
        # trace file may not be fully flushed before check_requirements reads it.
        # Adding +10 gives a 20s buffer so the trace is always complete.
        replacement = (
            f"{indent}sleep({max(RUN_TIMEOUT_SECONDS + 10, 20)});\n"
            f"{cancel_lines}\n"
            f"{indent}check_requirements(argv[1]);"
        )
        # Replace the entire pthread_join block
        result = join_pattern.sub("", original_main)  # remove all joins first
        # Insert replacement before the final return 0
        result = re.sub(
            r'(\s*return 0;)',
            f"\n{replacement}\n\\1",
            result,
            count=1
        )
    else:
        # Fallback: inject before return 0
        result = re.sub(
            r'(\s*return 0;)',
            f"\n  sleep(15);\n  check_requirements(argv[1]);\n\\1",
            original_main,
            count=1
        )

    # Inject stdout unbuffering so every printf is flushed immediately to the pipe
    check_func = check_func.replace(
        "void check_requirements(const char *trace_file) {",
        "void check_requirements(const char *trace_file) {\n"
        "    setvbuf(stdout, NULL, _IONBF, 0); /* unbuffered — flush every printf */",
        1,
    )

    # Prepend the check function before int main( — add string.h for strstr
    check_block = "#include <string.h>\n\n" + check_func
    result = result.replace("int main(", check_block + "\n\nint main(", 1)
    return result


# ─── Step 2: Backup / install / restore main.c ───────────────

_MAIN_C   = os.path.join(GENERATED_SRC_DIR, "main.c")
_MAIN_BAK = os.path.join(GENERATED_SRC_DIR, "main.c.bak")


def backup_main():
    if os.path.isfile(_MAIN_C) and not os.path.isfile(_MAIN_BAK):
        shutil.copy2(_MAIN_C, _MAIN_BAK)
        print("[MAIN] Original main.c backed up.")


def restore_main():
    if os.path.isfile(_MAIN_BAK):
        shutil.copy2(_MAIN_BAK, _MAIN_C)
        os.remove(_MAIN_BAK)
        print("[MAIN] Original main.c restored.")


def install_test_main(c_code: str):
    with open(_MAIN_C, "w", encoding="utf-8") as f:
        f.write(c_code)
    print("[MAIN] Test main.c installed.")


# ─── Step 3: Compile ─────────────────────────────────────────

def compile_executable() -> tuple[bool, str]:
    """
    Recompile run.x by calling make via MSYS2 bash.
    Deletes any stale run.x first, then requires both make exit code 0 AND
    a freshly produced run.x — otherwise we'd run a stale binary from a
    previous iteration when a linker error happens (e.g. empty check_func).
    """
    # Remove any prior run.x so its existence proves THIS compile succeeded.
    try:
        if os.path.isfile(RUN_X_PATH):
            os.remove(RUN_X_PATH)
    except OSError as e:
        print(f"[COMPILE] Warning: could not delete stale run.x: {e}")

    # Fix Makefile.src if TTool generated it with Windows backslashes.
    # TTool on Windows writes:  SRCS = \generated_src\main.c ...
    # MSYS2 make needs:         SRCS = generated_src/main.c ...
    makefile_src = os.path.join(EXECUTABLECODE_DIR, "Makefile.src")
    if os.path.isfile(makefile_src):
        with open(makefile_src, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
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
    print(f"[COMPILE] Compiling in: {EXECUTABLECODE_DIR}")
    try:
        result = subprocess.run(
            [r"C:\msys64\usr\bin\bash.exe", "-c", bash_cmd],
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = result.stdout + result.stderr
        produced = os.path.isfile(RUN_X_PATH)
        success = (result.returncode == 0) and produced
        if success:
            print("[COMPILE] Succeeded — run.x produced.")
        else:
            print(f"[COMPILE] Failed (rc={result.returncode}, run.x present={produced}).")
            print(output[-800:])  # show tail (linker errors are at the end)
        return success, output
    except subprocess.TimeoutExpired:
        return False, "Compilation timed out."


# ─── Step 4: Run run.x ───────────────────────────────────────

_MSYS2_BASH  = r"C:\msys64\usr\bin\bash.exe"
_RUN_X_POSIX = RUN_X_PATH.replace("\\", "/").replace("C:", "/c")
_TRACE_POSIX = TRACE_TXT_PATH.replace("\\", "/").replace("C:", "/c")


def run_executable() -> dict:
    """Run run.x via MSYS2 bash. Captures stdout and trace file."""
    print(f"[RUN] Executing: {RUN_X_PATH}")
    if not os.path.isfile(RUN_X_PATH):
        return {"stdout": "ERROR: run.x not found. Compile first.", "trace": ""}

    # sleep inside binary is now RUN_TIMEOUT_SECONDS+10; outer timeout must exceed that.
    bash_cmd = (
        f"export PATH=/mingw64/bin:/usr/bin:$PATH; "
        f"export TMPDIR=/tmp; "
        f"timeout {RUN_TIMEOUT_SECONDS + 25} {_RUN_X_POSIX} {_TRACE_POSIX}"
    )
    try:
        proc = subprocess.Popen(
            [_MSYS2_BASH, "-c", bash_cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            stdout_out, stderr_out = proc.communicate(timeout=RUN_TIMEOUT_SECONDS + 35)
            stdout_output = stdout_out + stderr_out
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout_output, _ = proc.communicate()
            print("[RUN] Timed out — trace may be partial.")
    except FileNotFoundError:
        return {"stdout": "ERROR: MSYS2 bash not found at C:\\msys64.", "trace": ""}

    return {"stdout": stdout_output, "trace": read_trace()}


_TRACE_MAX_LINES = 800


def read_trace() -> str:
    """Read up to _TRACE_MAX_LINES of trace.txt."""
    if not os.path.exists(TRACE_TXT_PATH):
        return "No trace file found."
    lines = []
    with open(TRACE_TXT_PATH, "r") as f:
        for _ in range(_TRACE_MAX_LINES):
            line = f.readline()
            if not line:
                break
            lines.append(line)
    return "".join(lines)


# ─── Step 5: Analyze output ──────────────────────────────────

def analyze_output(run_result: dict, requirements: str, sysml_design: str) -> dict:
    """
    LLM checks TEST_PASS/TEST_FAIL markers in stdout.
    Returns verdict + per-requirement breakdown + fixes for next iteration.
    """
    print("[LLM] Analyzing output...")

    stdout = run_result["stdout"] or "(no stdout)"
    trace  = run_result["trace"]  or "(no trace)"

    # ── Truncate trace passed to the LLM so the prompt always fits ──────
    # Full trace is still saved on disk; only the slice fed to the analyzer
    # is capped. Keep the first N and last N lines so we see both setup and
    # late-time behavior without overflowing context.
    _TRACE_HEAD = 120
    _TRACE_TAIL = 80
    trace_lines = trace.splitlines()
    if len(trace_lines) > _TRACE_HEAD + _TRACE_TAIL:
        trace_for_llm = (
            "\n".join(trace_lines[:_TRACE_HEAD])
            + f"\n... [{len(trace_lines) - _TRACE_HEAD - _TRACE_TAIL} lines elided] ...\n"
            + "\n".join(trace_lines[-_TRACE_TAIL:])
        )
    else:
        trace_for_llm = trace

    analyzer_messages = [{
        "role": "system",
        "content": (
            "/no_think\n"
            "You are a formal verification analyst. Reply with the requested OVERALL / DETAILS / "
            "FIXES sections directly. Do not produce a <think> reasoning block."
        )
    }, {
        "role": "user",
        "content": (
                f"Requirements:\n{requirements}\n\n"
                f"AVATAR Design:\n{sysml_design}\n\n"
                f"Program stdout (contains TEST_PASS / TEST_FAIL / TEST_INCONCLUSIVE / TEST_NOT_IMPLEMENTED lines):\n{stdout}\n\n"
                f"Execution trace ({_TRACE_HEAD} head + {_TRACE_TAIL} tail lines):\n{trace_for_llm}\n\n"
                "A requirement marker can be one of four kinds:\n"
                "  TEST_PASS:<id>             - precondition met AND outcome observed\n"
                "  TEST_FAIL:<id>             - precondition met BUT expected outcome missing\n"
                "  TEST_INCONCLUSIVE:<id>     - precondition not met / not detected in this run\n"
                "  TEST_NOT_IMPLEMENTED:<id>  - design has no state/signal capable of the scenario\n"
                "\n"
                "Tasks:\n"
                "1. List every TEST_* marker found in stdout.\n"
                "2. For each FAIL marker, confirm from the trace whether the check function's\n"
                "   precondition logic was correct. If the check wrongly flagged FAIL when the\n"
                "   precondition was actually NOT met, tell the C code to emit INCONCLUSIVE instead.\n"
                "3. For each INCONCLUSIVE marker, decide one of two things:\n"
                "    a) The trace DOES contain the precondition but the matcher missed it ->\n"
                "       prescribe a broader/correct strstr pattern in FIXES so next iteration\n"
                "       turns it into PASS or FAIL.\n"
                "    b) The AVATAR/SysML design has no state or signal that could ever produce\n"
                "       this scenario -> instruct the next iteration to emit TEST_NOT_IMPLEMENTED\n"
                "       for that req_id (this requires a human design fix).\n"
                "   INCONCLUSIVE is NEVER an acceptable final state for a requirement.\n"
                "4. Cross-check: every requirement that ends up TEST_NOT_IMPLEMENTED must be\n"
                "   justified by quoting the missing piece of the AVATAR/SysML design.\n"
                "5. Give an overall verdict.\n\n"
                "Verdict rules (STRICT):\n"
                "  OVERALL: PASS            - every requirement is TEST_PASS or TEST_NOT_IMPLEMENTED.\n"
                "                             ZERO TEST_FAIL and ZERO TEST_INCONCLUSIVE.\n"
                "  OVERALL: FAIL            - at least one TEST_FAIL OR TEST_INCONCLUSIVE remains.\n"
                "                             (Inconclusive counts as FAIL because the matcher must\n"
                "                              be improved or the requirement re-classified as\n"
                "                              NOT_IMPLEMENTED.)\n"
                "  Do not invent an OVERALL: NOT_IMPLEMENTED — instead emit OVERALL: PASS once every\n"
                "  requirement is either PASS or NOT_IMPLEMENTED individually.\n"
                "\n"
                "Respond strictly in this format:\n"
                "OVERALL: PASS | FAIL\n"
                "DETAILS: <per-requirement breakdown incl. precondition status>\n"
                "FIXES: <concrete changes needed in the C check function, or 'none' if nothing to fix>"
            )
    }]

    def _call_analyzer():
        r = client.chat.completions.create(
            model=ACTIVE_MODEL,
            max_tokens=MAX_ANALYZER_TOKENS,
            messages=analyzer_messages,
        )
        msg = r.choices[0].message
        # qwen3.6 is a reasoning model: content can be empty while the actual
        # answer sits in reasoning_content. Fall back so we never lose output.
        txt = (msg.content or "").strip() or (getattr(msg, "reasoning_content", None) or "").strip()
        return r, txt

    response, text = _call_analyzer()
    if not text:
        # First call returned empty (common with LM Studio when the model just
        # warmed up or the request was throttled). Try once more before giving up.
        print("[GUARDRAIL] Analyzer returned empty — retrying once...")
        response, text = _call_analyzer()

    # ── Detect empty / truncated LLM analysis ───────────────────────────
    # When the local model overflows context, max_tokens, or just returns an
    # empty completion, `text` ends up empty or missing the OVERALL marker.
    # Treat that as a tooling failure: the marker counts will still drive
    # the verdict via the guardrail below, and we synthesise feedback so
    # the next iteration isn't fed a useless empty analysis.
    finish_reason = getattr(response.choices[0], "finish_reason", None)
    analysis_truncated = False
    if not text:
        text = "(LLM analyzer returned empty response — analysis unavailable.)"
        analysis_truncated = True
        print("[GUARDRAIL] Analyzer returned empty text — relying on marker counts only.")
    elif finish_reason == "length" or "OVERALL" not in text.upper():
        analysis_truncated = True
        print(f"[GUARDRAIL] Analyzer output looks truncated (finish={finish_reason}, len={len(text)}).")

    import re
    m = re.search(r"OVERALL[\s\*\#`:]*\s*(PASS|FAIL|NOT[_ ]IMPLEMENTED)", text, re.IGNORECASE)
    if m:
        tag = m.group(1).upper().replace(" ", "_")
        llm_verdict = "NOT_IMPLEMENTED" if tag.startswith("NOT") else tag
    else:
        llm_verdict = "FAIL"

    # ── Strict verdict guardrail (overrides whatever the LLM said) ────
    # PASS requires every emitted marker to be TEST_PASS or TEST_NOT_IMPLEMENTED.
    # Any TEST_FAIL or TEST_INCONCLUSIVE forces FAIL so the loop iterates again.
    markers = re.findall(r"TEST_(PASS|FAIL|INCONCLUSIVE|NOT_IMPLEMENTED):(\w+)", stdout)
    if not markers:
        verdict = "FAIL"   # nothing emitted -> something is wrong, retry
        guardrail_note = "no TEST_* markers found in stdout"
    else:
        kinds = {kind for kind, _ in markers}
        if kinds <= {"PASS", "NOT_IMPLEMENTED"}:
            verdict = "PASS"
            guardrail_note = None
        else:
            verdict = "FAIL"
            bad = sorted(kinds - {"PASS", "NOT_IMPLEMENTED"})
            guardrail_note = f"requirements still {bad} — keep iterating"

    if llm_verdict != verdict:
        print(f"[GUARDRAIL] LLM said {llm_verdict}, marker count says {verdict} ({guardrail_note})")

    fixes = None
    if not analysis_truncated:
        fixes_match = re.search(r"FIXES[\s\*\#`:]*\s*(.+?)(?:\n\n|\Z)", text, re.IGNORECASE | re.DOTALL)
        if fixes_match:
            val = fixes_match.group(1).strip().strip("*`").strip()
            if val.lower() not in ("none", "none.", "—", "-"):
                fixes = val

        # Fallback: when the model wrote a useful DETAILS section but stopped
        # before FIXES, the per-requirement breakdown is itself actionable.
        # Pass it through so the next iteration sees the diagnostic.
        if not fixes:
            details_match = re.search(
                r"DETAILS[\s\*\#`:]*\s*(.+?)(?:\nFIXES|\Z)",
                text, re.IGNORECASE | re.DOTALL
            )
            if details_match:
                val = details_match.group(1).strip().strip("*`").strip()
                if val and val.lower() not in ("none", "none.", "—", "-"):
                    fixes = (
                        "No explicit FIXES section was produced, but the analyzer's "
                        "per-requirement breakdown follows. Use it to fix the check function:\n\n"
                        + val
                    )

    # If guardrail forced FAIL but LLM gave no fixes, synthesise feedback
    # listing the offending markers so the next iteration has something to act on.
    if verdict == "FAIL" and not fixes and markers:
        unresolved = [
            f"{kind}:{rid}" for kind, rid in markers
            if kind in ("FAIL", "INCONCLUSIVE")
        ]
        if unresolved:
            fixes = (
                "Strict-verdict guardrail: the following requirements are not yet resolved.\n"
                "Convert each one to TEST_PASS (broaden matcher to catch the precondition\n"
                "actually present in the trace) or TEST_NOT_IMPLEMENTED (after confirming the\n"
                "AVATAR design has no state/signal capable of producing the scenario).\n"
                "Unresolved: " + ", ".join(unresolved)
            )

    return {"verdict": verdict, "analysis": text, "fixes": fixes, "markers": markers}


# ─── Main feedback loop ───────────────────────────────────────

def run_c_test_loop(requirements: str, sysml_design: str, c_code: str = ""):
    """
    LLM generates check_requirements() only → pipeline injects it into original main.c
    → compile → run → analyze → loop.
    Original main.c is always restored at the end.
    """
    # Read original main.c before backing it up
    with open(_MAIN_C, "r") as f:
        original_main = f.read()

    backup_main()
    feedback = ""
    previous_check = ""
    last_trace = ""
    locked_req_ids = None

    try:
        for iteration in range(1, MAX_ITERATIONS + 1):
            print(f"\n{'=' * 50}")
            print(f"  Iteration {iteration}/{MAX_ITERATIONS}")
            print(f"{'=' * 50}")

            # LLM generates only the check function (no thread setup, no externs)
            check_func = generate_check_function(
                requirements, sysml_design, feedback, previous_check,
                last_trace, locked_req_ids,
            )
            previous_check = check_func

            # Pipeline assembles full test main.c from original + check function
            test_c = assemble_test_main(original_main, check_func)
            save_c_test(iteration, test_c)

            # Install assembled test as main.c and recompile
            install_test_main(test_c)
            ok, compile_out = compile_executable()
            if not ok:
                print("[LOOP] Compilation failed — feeding error to LLM.")
                feedback = (
                    f"The check_requirements() function you generated caused compile errors.\n"
                    f"Fix only the function body. Errors:\n{compile_out[:1000]}"
                )
                continue

            # Run the compiled binary
            run_result = run_executable()

            # Save trace for the next generator call
            last_trace = run_result.get("trace", "")

            # Lock req IDs from the first run that actually emitted markers.
            # This prevents the LLM from adding/removing requirements across iterations.
            if locked_req_ids is None:
                import re as _re
                emitted = _re.findall(
                    r"TEST_(?:PASS|FAIL|INCONCLUSIVE|NOT_IMPLEMENTED):(\w+)",
                    run_result.get("stdout", ""),
                )
                if emitted:
                    # deduplicate while preserving order
                    seen = set()
                    locked_req_ids = [
                        r for r in emitted if not (r in seen or seen.add(r))
                    ]
                    print(f"[LOCK] Req IDs locked: {locked_req_ids}")

            # Analyze stdout + trace
            result = analyze_output(run_result, requirements, sysml_design)
            save_output_report(iteration, run_result, result["analysis"], result["verdict"])

            print(f"\n  Verdict : {result['verdict']}")
            print(f"  Analysis:\n{result['analysis']}")

            if result["verdict"] == "PASS":
                # Strict success: every req is PASS or NOT_IMPLEMENTED.
                ni = [rid for kind, rid in result["markers"] if kind == "NOT_IMPLEMENTED"]
                if ni:
                    print("\n[LOOP] All requirements resolved (PASS or NOT_IMPLEMENTED).")
                    print("[LOOP] Requirements that need a HUMAN DESIGN FIX in TTool: " + ", ".join(ni))
                else:
                    print("\n[LOOP] All requirements PASS.")
                break

            if not result["fixes"]:
                # FAIL without concrete fixes often means the analyzer was
                # uncertain or the check was structurally wrong. Feed the full
                # analysis back as feedback so the next iteration can rethink.
                feedback = (
                    "The previous verdict was FAIL but no concrete fixes were proposed.\n"
                    "Re-examine whether the check function's preconditions were actually\n"
                    "satisfied by this run's trace. If not, the verdict should have been\n"
                    "INCONCLUSIVE, not FAIL. Always qualify events by 'block=<Component>' and\n"
                    "use semantic req ids.\n\n"
                    f"Analyzer output:\n{result['analysis']}"
                )
                print("\n[LOOP] Retrying — analyzer gave FAIL without fixes, re-prompting.")
            else:
                feedback = result["fixes"]
                print(f"\n[LOOP] Retrying with fixes: {feedback[:200]}")

    finally:
        restore_main()


# ─── Main pipeline ───────────────────────────────────────────

def run_pipeline(requirements: str, sysml_design: str):
    print("\n" + "=" * 50)
    print("  TTool AI Testing Pipeline")
    print(f"  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 50 + "\n")

    init_temp_dir()
    collect_c_code(GENERATED_SRC_DIR)  # logs what files exist
    run_c_test_loop(requirements, sysml_design, c_code="")

    print(f"\n  Artifacts saved to: {TMP_DIR}")


# ─── Entry point ─────────────────────────────────────────────

if __name__ == "__main__":
    requirements, sysml_design = load_ttool_requirements()
    run_pipeline(requirements, sysml_design)
