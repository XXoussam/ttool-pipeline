# ============================================================
#  CONFIG — fill in your values before running
# ============================================================

import os

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "sk-your-key-here")

# ── TTool root + active project ────────────────────────────
TTOOL_ROOT = r"C:\Users\saoud\OneDrive\Bureau\EURECOM\S2_PROJECT\TTool"

# Default project (.ttool folder name under TTool/modeling/). Override via
# pipeline.py --repo_name on the CLI.
TTOOL_PROJECT = "CoffeeMachine_Avatar.ttool"


def _build_paths():
    """Recompute all project-relative paths from TTOOL_PROJECT."""
    global _BASE, RUN_X_PATH, TRACE_TXT_PATH, GENERATED_SRC_DIR
    global EXECUTABLECODE_DIR, COMPILE_CMD

    _BASE = rf"{TTOOL_ROOT}\modeling\{TTOOL_PROJECT}\AVATAR_executablecode"
    RUN_X_PATH         = rf"{_BASE}\run.x"
    TRACE_TXT_PATH     = rf"{_BASE}\trace.txt"
    GENERATED_SRC_DIR  = rf"{_BASE}\generated_src"
    EXECUTABLECODE_DIR = _BASE
    COMPILE_CMD        = rf"{TTOOL_ROOT}\bin\ttool_make.bat -C {_BASE}"


_build_paths()


def apply_project(name: str):
    """Switch to a different .ttool project and rebuild path constants."""
    global TTOOL_PROJECT
    TTOOL_PROJECT = name
    _build_paths()


# Folder where test artifacts (descriptions + analysis) are dumped each run
TMP_DIR = r"C:\Users\saoud\OneDrive\Bureau\EURECOM\S2_PROJECT\ttool_ai_pipeline\temp"

# How many seconds to let run.x execute before stopping it
RUN_TIMEOUT_SECONDS = 60

# LLM model to use (--mine)
MODEL = "gpt-4o"

# ── Local model endpoint (--prof), e.g. LM Studio ─────────────
PROF_BASE_URL = "http://localhost:1234/v1"
PROF_API_KEY  = os.environ.get("PROF_API_KEY", "sk-local-key-here")
PROF_MODEL    = "qwen/qwen3.6-35b-a3b"
