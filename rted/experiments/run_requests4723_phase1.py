from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rted.agents.llm_client import LLMClient
from rted.agents.self_debug_agent import SelfDebugAgent
from rted.agents.test_generation_agent import SummarizeAgent, TestGenerationAgent


# Phase-1 hardcoded inputs.
BUGGY_PROJECT_ROOT = "/home/brijesh13/BUGFINDER/BUGS/requests-4723/buggy"
FIXED_PROJECT_ROOT = "/home/brijesh13/BUGFINDER/BUGS/requests-4723/fixed"

PYTHON_EXE = os.path.expandvars("$HOME/.pyenv/versions/requests-4723-py3615/bin/python")

PROJECT_IMPORT_ROOT = "requests"
ENTRY_FUNCTION_QUALNAME = "requests.utils.should_bypass_proxies"

TARGET_FILE = "requests/utils.py"
BUG_LINE = 709

MAX_ATTEMPTS = 20
MODEL = "gpt-4o"

RESULTS_DIR = Path("experiments/results/requests4723")
GENERATED_TESTS_DIR = Path(".rted_tmp/generated_tests")


@dataclass
class PytestResult:
    status: str
    exit_code: int
    exception_type: str | None
    traceback: str
    stdout: str
    stderr: str
    test_file: str


class JsonEventLogger:
    """Simple in-memory logger compatible with RTED agent logger protocol."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def log(self, event: dict[str, Any]) -> None:
        self.events.append(event)


def save_json(path: str | Path, obj: Any) -> None:
    path_obj = Path(path)
    path_obj.parent.mkdir(parents=True, exist_ok=True)
    path_obj.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def extract_traceback(stdout: str) -> str:
    if not stdout:
        return ""

    idx = stdout.rfind("Traceback (most recent call last):")
    if idx != -1:
        return stdout[idx:].strip()

    # Pytest stack traces may not include canonical traceback header.
    if "E   " in stdout or "FAILED" in stdout:
        return stdout.strip()

    return ""


def _extract_exception_type(text: str) -> str | None:
    if not text:
        return None

    matches = re.findall(r"(?m)^\s*E\s+([A-Za-z_][\w.]*(?:Error|Exception))\s*:", text)
    if matches:
        return matches[-1].split(".")[-1]

    matches = re.findall(r"(?m)^([A-Za-z_][\w.]*(?:Error|Exception))\s*:", text)
    if matches:
        return matches[-1].split(".")[-1]

    return None


def run_pytest(project_root: str, python_exe: str, test_file: str) -> PytestResult:
    cmd = [python_exe, "-m", "pytest", test_file, "-q"]
    completed = subprocess.run(
        cmd,
        cwd=project_root,
        text=True,
        capture_output=True,
        check=False,
    )

    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    combined = f"{stdout}\n{stderr}" if stderr else stdout

    exception_type = _extract_exception_type(combined)
    traceback_text = extract_traceback(combined)

    status = "pass"
    if completed.returncode != 0:
        status = "fail" if exception_type else "error"

    return PytestResult(
        status=status,
        exit_code=completed.returncode,
        exception_type=exception_type,
        traceback=traceback_text,
        stdout=stdout,
        stderr=stderr,
        test_file=test_file,
    )


def _read_target_file(project_root: str) -> list[str]:
    target_path = Path(project_root) / TARGET_FILE
    if not target_path.is_file():
        raise FileNotFoundError(f"Target file not found: {target_path}")
    return target_path.read_text(encoding="utf-8").splitlines()


def _extract_function_source(lines: list[str], func_name: str) -> str:
    """Extract a top-level def block by name using indentation boundaries."""
    pattern = re.compile(rf"^def\s+{re.escape(func_name)}\s*\(")

    start = None
    for idx, line in enumerate(lines):
        if pattern.match(line):
            start = idx
            break

    if start is None:
        return ""

    end = len(lines)
    for idx in range(start + 1, len(lines)):
        line = lines[idx]
        if line.startswith("def ") and not line.startswith("    "):
            end = idx
            break

    return "\n".join(lines[start:end]).strip()


def load_phase1_context(project_root: str) -> tuple[str, str]:
    """Build manual context for phase-1 from requests/utils.py.

    - entry_method_source: should_bypass_proxies function source.
    - intra_file_context: imports + is_ipv4_address + should_bypass_proxies + bug-line window.
    """
    lines = _read_target_file(project_root)

    imports: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("import ") or stripped.startswith("from "):
            imports.append(line)

    is_ipv4_src = _extract_function_source(lines, "is_ipv4_address")
    should_bypass_src = _extract_function_source(lines, "should_bypass_proxies")

    entry_method_source = should_bypass_src

    start = max(0, BUG_LINE - 100 - 1)
    end = min(len(lines), BUG_LINE + 100)
    bug_window = "\n".join(lines[start:end]).strip()

    intra_file_context = (
        "# Imports\n"
        + "\n".join(imports)
        + "\n\n# Function: is_ipv4_address\n"
        + is_ipv4_src
        + "\n\n# Function: should_bypass_proxies\n"
        + should_bypass_src
        + "\n\n# Bug-line window (+/-100 lines around line 709)\n"
        + bug_window
    ).strip()

    return entry_method_source, intra_file_context


def _build_constraints_json_text() -> str:
    # Phase-1 manual constraints; later phases should infer these automatically.
    constraints = {
        "target_exception": "TypeError",
        "target_message_contains": "inet_aton() argument 1 must be str, not None",
        "target_file": "requests/utils.py",
        "entry_function": ENTRY_FUNCTION_QUALNAME,
        "must_not_catch_exception": True,
        "must_not_use_pytest_raises": True,
        "expected_inputs": {
            "url": "file:///some/path/on/disk",
            "no_proxy": None,
            "env": {
                "no_proxy": "192.168.0.0/24,127.0.0.1,localhost.localdomain,172.16.1.1, google.com:6000",
                "NO_PROXY": "192.168.0.0/24,127.0.0.1,localhost.localdomain,172.16.1.1, google.com:6000",
            },
        },
    }
    return json.dumps(constraints, indent=2)


def _build_call_chain_text() -> str:
    # Phase-1 manual call-chain approximation focused on known failure path.
    return (
        "requests.utils.should_bypass_proxies(url='file:///some/path/on/disk', no_proxy=None)\n"
        "  -> parsed.hostname is None\n"
        "  -> requests.utils.is_ipv4_address(parsed.hostname)\n"
        "     -> socket.inet_aton(string_ip=None)\n\n"
        "Generation rules:\n"
        "- DO NOT use pytest.raises or try/except around the target call.\n"
        "- The TypeError must be uncaught so pytest reports a failing traceback.\n"
        "- Ensure traceback includes requests/utils.py."
    )


def _acceptance_check(result: PytestResult) -> bool:
    if result.exception_type != "TypeError":
        return False
    return "requests/utils.py" in (result.traceback or "")


def _traceback_snippet(text: str, max_lines: int = 20) -> str:
    if not text:
        return ""
    lines = text.splitlines()
    return "\n".join(lines[-max_lines:])


def _catches_exception_in_test(code: str) -> bool:
    lowered = code.lower()
    patterns = [
        "pytest.raises(",
        "with raises(",
        "try:",
        "except ",
        "unittest.assertraises",
        "assertraises(",
    ]
    return any(p in lowered for p in patterns)


def run_phase1() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    logger = logging.getLogger("requests4723_phase1")

    buggy_root = Path(BUGGY_PROJECT_ROOT).resolve()
    fixed_root = Path(FIXED_PROJECT_ROOT).resolve()

    if not buggy_root.is_dir():
        raise FileNotFoundError(f"Buggy project root not found: {buggy_root}")
    if not fixed_root.is_dir():
        raise FileNotFoundError(f"Fixed project root not found: {fixed_root}")

    if not Path(PYTHON_EXE).is_file():
        raise FileNotFoundError(f"Python interpreter not found: {PYTHON_EXE}")

    entry_method_source, intra_file_context = load_phase1_context(str(buggy_root))
    constraints_json_text = _build_constraints_json_text()
    call_chain_text = _build_call_chain_text()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    generated_tests_abs = (buggy_root / GENERATED_TESTS_DIR).resolve()
    generated_tests_abs.mkdir(parents=True, exist_ok=True)

    event_logger = JsonEventLogger()
    llm = LLMClient(model=MODEL, temperature=0.2, max_tokens=4096, timeout=90, logger=event_logger)

    summarize_agent = SummarizeAgent(llm=llm, logger=event_logger)
    test_agent = TestGenerationAgent(llm=llm, logger=event_logger)
    self_debug_agent = SelfDebugAgent(llm=llm, logger=event_logger)

    logger.info("Summarizing target entry method context")
    method_summary = summarize_agent.summarize(
        intra_file_context=intra_file_context,
        entry_method_source=entry_method_source,
    )

    attempt_logs: list[dict[str, Any]] = []
    accepted_test_code: str | None = None
    accepted_buggy_result: PytestResult | None = None

    logger.info("Starting RTED phase-1 loop (max_attempts=%d)", MAX_ATTEMPTS)

    for attempt in range(1, MAX_ATTEMPTS + 1):
        logger.info("Attempt %d/%d: generating candidate test", attempt, MAX_ATTEMPTS)

        generated = test_agent.generate_tests(
            project_import_root=PROJECT_IMPORT_ROOT,
            entry_function_qualname=ENTRY_FUNCTION_QUALNAME,
            intra_file_context=intra_file_context,
            entry_method_source=entry_method_source,
            method_summary=method_summary,
            call_chain_text=call_chain_text,
            constraints_json_text=constraints_json_text,
            max_tests=1,
            mode="negative",
        )

        if not generated.tests:
            attempt_logs.append(
                {
                    "attempt_number": attempt,
                    "generated_test_code": "",
                    "execution_status": "no_test_generated",
                    "exception_type": None,
                    "traceback_snippet": "",
                }
            )
            continue

        test_code = generated.tests[0].code

        # Hard guard for phase-1 acceptance semantics: we need an uncaught TypeError.
        if _catches_exception_in_test(test_code):
            attempt_logs.append(
                {
                    "attempt_number": attempt,
                    "generated_test_code": test_code,
                    "execution_status": "discarded_catches_exception",
                    "exception_type": None,
                    "traceback_snippet": "",
                    "self_debug_applied": False,
                }
            )
            logger.info("Attempt %d discarded: candidate catches/asserts exception", attempt)
            continue

        rel_test_file = str((GENERATED_TESTS_DIR / f"test_attempt_{attempt}.py").as_posix())
        abs_test_path = buggy_root / rel_test_file
        abs_test_path.parent.mkdir(parents=True, exist_ok=True)
        abs_test_path.write_text(test_code, encoding="utf-8")

        result = run_pytest(str(buggy_root), PYTHON_EXE, rel_test_file)

        accepted = _acceptance_check(result)
        log_entry: dict[str, Any] = {
            "attempt_number": attempt,
            "generated_test_code": test_code,
            "execution_status": result.status,
            "exception_type": result.exception_type,
            "traceback_snippet": _traceback_snippet(result.traceback),
            "self_debug_applied": False,
        }

        if accepted:
            logger.info("Attempt %d accepted directly", attempt)
            accepted_test_code = test_code
            accepted_buggy_result = result
            attempt_logs.append(log_entry)
            break

        # If invalid failure reason, try one self-debug pass.
        if result.status in {"fail", "error", "timeout"}:
            logger.info("Attempt %d not valid; applying self-debug once", attempt)
            try:
                fixed_code = self_debug_agent.fix_test(
                    failing_test_code=test_code,
                    pytest_stdout=result.stdout,
                    pytest_stderr=result.stderr,
                    traceback_text=result.traceback,
                    intra_file_context=intra_file_context,
                    entry_method_source=entry_method_source,
                    method_summary=method_summary,
                    call_chain_text=call_chain_text,
                    constraints_json_text=constraints_json_text,
                    entry_function_qualname=ENTRY_FUNCTION_QUALNAME,
                    project_import_root=PROJECT_IMPORT_ROOT,
                )

                if _catches_exception_in_test(fixed_code):
                    log_entry["self_debug_applied"] = True
                    log_entry["self_debug_generated_test_code"] = fixed_code
                    log_entry["self_debug_execution_status"] = "discarded_catches_exception"
                    attempt_logs.append(log_entry)
                    continue

                debug_rel_test_file = str(
                    (GENERATED_TESTS_DIR / f"test_attempt_{attempt}_debug.py").as_posix()
                )
                debug_abs_path = buggy_root / debug_rel_test_file
                debug_abs_path.write_text(fixed_code, encoding="utf-8")

                debug_result = run_pytest(str(buggy_root), PYTHON_EXE, debug_rel_test_file)
                debug_accepted = _acceptance_check(debug_result)

                log_entry["self_debug_applied"] = True
                log_entry["self_debug_generated_test_code"] = fixed_code
                log_entry["self_debug_execution_status"] = debug_result.status
                log_entry["self_debug_exception_type"] = debug_result.exception_type
                log_entry["self_debug_traceback_snippet"] = _traceback_snippet(debug_result.traceback)

                if debug_accepted:
                    logger.info("Attempt %d accepted after self-debug", attempt)
                    accepted_test_code = fixed_code
                    accepted_buggy_result = debug_result
                    attempt_logs.append(log_entry)
                    break
            except Exception as exc:  # Keep loop robust; log and continue.
                log_entry["self_debug_error"] = f"{type(exc).__name__}: {exc}"

        attempt_logs.append(log_entry)

    if accepted_test_code is None or accepted_buggy_result is None:
        logger.error("No acceptable test found after %d attempts", MAX_ATTEMPTS)

        save_json(RESULTS_DIR / "attempt_logs.json", attempt_logs)
        save_json(RESULTS_DIR / "buggy_result.json", {"success": False, "reason": "no_accepted_test"})
        save_json(RESULTS_DIR / "fixed_result.json", {"success": False, "reason": "no_accepted_test"})
        save_json(RESULTS_DIR / "llm_events.json", event_logger.events)
        return 1

    # Persist accepted test into artifacts directory and run on fixed repo.
    accepted_test_path = RESULTS_DIR / "accepted_test.py"
    accepted_test_path.write_text(accepted_test_code, encoding="utf-8")

    # Ensure fixed repo has the same generated test path for execution parity.
    fixed_generated_dir = fixed_root / GENERATED_TESTS_DIR
    fixed_generated_dir.mkdir(parents=True, exist_ok=True)
    fixed_rel_test_file = str((GENERATED_TESTS_DIR / "accepted_test.py").as_posix())
    (fixed_root / fixed_rel_test_file).write_text(accepted_test_code, encoding="utf-8")

    logger.info("Running accepted test on fixed repo")
    fixed_result = run_pytest(str(fixed_root), PYTHON_EXE, fixed_rel_test_file)

    # Save final artifacts.
    save_json(
        RESULTS_DIR / "buggy_result.json",
        {
            "success": True,
            "status": accepted_buggy_result.status,
            "exit_code": accepted_buggy_result.exit_code,
            "exception_type": accepted_buggy_result.exception_type,
            "traceback": accepted_buggy_result.traceback,
            "stdout": accepted_buggy_result.stdout,
            "stderr": accepted_buggy_result.stderr,
            "test_file": accepted_buggy_result.test_file,
            "acceptance_rule": "exception_type == TypeError AND traceback contains requests/utils.py",
        },
    )

    save_json(
        RESULTS_DIR / "fixed_result.json",
        {
            "status": fixed_result.status,
            "exit_code": fixed_result.exit_code,
            "exception_type": fixed_result.exception_type,
            "traceback": fixed_result.traceback,
            "stdout": fixed_result.stdout,
            "stderr": fixed_result.stderr,
            "test_file": fixed_result.test_file,
            "is_expected": fixed_result.status == "pass" or fixed_result.exception_type != "TypeError",
            "expectation": "pass OR no TypeError on fixed repo",
        },
    )

    save_json(RESULTS_DIR / "attempt_logs.json", attempt_logs)
    save_json(RESULTS_DIR / "llm_events.json", event_logger.events)

    logger.info("Phase-1 run complete. Artifacts written to %s", RESULTS_DIR)
    return 0


def main() -> None:
    try:
        code = run_phase1()
    except Exception as exc:
        # Ensure failures are visible and debuggable from CLI runs.
        logging.basicConfig(level=logging.ERROR, format="%(asctime)s [%(levelname)s] %(message)s")
        logging.error("Unhandled error in phase-1 run: %s", exc)
        logging.error("%s", traceback.format_exc())
        raise SystemExit(2)

    raise SystemExit(code)


if __name__ == "__main__":
    main()
