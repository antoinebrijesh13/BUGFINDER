from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import traceback
from dataclasses import asdict, dataclass
from json import JSONDecodeError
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
TARGET_NEGATIVE_COUNT = 1
TARGET_POSITIVE_COUNT = 3
MAX_POSITIVE_ATTEMPTS = 20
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


def save_text(path: str | Path, text: str) -> None:
    path_obj = Path(path)
    path_obj.parent.mkdir(parents=True, exist_ok=True)
    path_obj.write_text(text, encoding="utf-8")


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


def run_test_in_repo(project_root: str, python_exe: str, test_code: str, test_name: str) -> dict[str, Any]:
    rel_test_file = str((GENERATED_TESTS_DIR / test_name).as_posix())
    abs_test_path = Path(project_root) / rel_test_file
    abs_test_path.parent.mkdir(parents=True, exist_ok=True)
    abs_test_path.write_text(test_code, encoding="utf-8")

    result = run_pytest(project_root, python_exe, rel_test_file)
    return {
        "result": result,
        "rel_test_file": rel_test_file,
    }


def _read_target_file(project_root: str) -> list[str]:
    target_path = Path(project_root) / TARGET_FILE
    if not target_path.is_file():
        raise FileNotFoundError(f"Target file not found: {target_path}")
    return target_path.read_text(encoding="utf-8").splitlines()


def _extract_function_source(lines: list[str], func_name: str) -> str:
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


def _build_negative_constraints_json_text() -> str:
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


def _build_negative_call_chain_text() -> str:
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


def _build_positive_constraints_json_text() -> str:
    constraints = {
        "entry_function": ENTRY_FUNCTION_QUALNAME,
        "positive_mode": True,
        "must_pass": True,
        "must_include_assertions": True,
        "must_use_valid_inputs": True,
        "must_avoid_bug_case": "file:///some/path/on/disk",
        "env_guidance": {
            "no_proxy": "192.168.0.0/24,127.0.0.1,localhost.localdomain,172.16.1.1, google.com:6000",
            "NO_PROXY": "192.168.0.0/24,127.0.0.1,localhost.localdomain,172.16.1.1, google.com:6000",
        },
        "example_valid_urls": [
            "http://192.168.0.1/",
            "http://172.16.1.12/",
            "http://google.com:6000/",
        ],
        "assertion_guidance": "assert returned boolean values based on no_proxy matching logic",
    }
    return json.dumps(constraints, indent=2)


def _build_positive_call_chain_text() -> str:
    return (
        "Target function: requests.utils.should_bypass_proxies(url, no_proxy)\n"
        "Positive-generation rules:\n"
        "- Use valid, realistic URL inputs (http:// hostnames/IPs).\n"
        "- Avoid file:// URLs and other known bug-triggering invalid cases.\n"
        "- Include meaningful assert statements about boolean return values.\n"
        "- Ensure tests are deterministic and runnable on both buggy and fixed repos.\n"
        "- If setting environment variables, use no_proxy/NO_PROXY and restore state safely."
    )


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


def is_meaningful_positive_test(test_code: str) -> bool:
    lowered = test_code.lower()
    if "assert " not in test_code:
        return False
    if "should_bypass_proxies" not in lowered:
        return False
    if "assert true" in lowered:
        return False
    if "pytest.raises" in lowered:
        return False
    if "file:///" in lowered:
        return False
    return True


def validate_negative_test(result: PytestResult) -> bool:
    if result.exception_type != "TypeError":
        return False
    return "requests/utils.py" in (result.traceback or "")


def validate_positive_test(
    test_code: str,
    buggy_result: PytestResult,
    fixed_result: PytestResult,
) -> tuple[bool, str]:
    if not is_meaningful_positive_test(test_code):
        if "assert " not in test_code:
            return False, "missing_assert"
        if "should_bypass_proxies" not in test_code.lower():
            return False, "missing_target_function"
        if "assert true" in test_code.lower():
            return False, "trivial_assert_true"
        return False, "not_meaningful"

    if buggy_result.status != "pass":
        return False, "failed_on_buggy"
    if fixed_result.status != "pass":
        return False, "failed_on_fixed"

    if buggy_result.exception_type == "TypeError" or fixed_result.exception_type == "TypeError":
        return False, "raised_typeerror"

    return True, "accepted"


def _result_to_json_dict(result: PytestResult) -> dict[str, Any]:
    return asdict(result)


def _extract_json_from_response(text: str) -> dict[str, Any]:
    stripped = (text or "").strip()
    if not stripped:
        raise RuntimeError("Empty LLM response for positive generation.")

    if stripped.startswith("```json"):
        stripped = stripped[len("```json") :].strip()
    elif stripped.startswith("```"):
        stripped = stripped[len("```") :].strip()
    if stripped.endswith("```"):
        stripped = stripped[:-3].strip()

    try:
        payload = json.loads(stripped)
    except JSONDecodeError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise
        payload = json.loads(stripped[start : end + 1])

    if not isinstance(payload, dict) or "tests" not in payload or not isinstance(payload["tests"], list):
        raise RuntimeError("Invalid positive generation JSON schema.")
    return payload


def generate_positive_candidate(
    *,
    llm: LLMClient,
    project_import_root: str,
    entry_function_qualname: str,
    intra_file_context: str,
    entry_method_source: str,
    method_summary: str,
    call_chain_text: str,
    constraints_json_text: str,
) -> str:
    """Direct LLM call for positive mode because agent currently only supports negative mode."""
    system_prompt = (
        "You are an expert Python test engineer. "
        "Generate meaningful positive pytest tests and return STRICT JSON only."
    )

    user_prompt = f"""
Produce STRICT JSON only (no markdown fences, no extra prose) with this exact schema:
{{"tests":[{{"name":"test_x","code":"<full pytest file>"}}]}}

Positive generation requirements:
- Return at most 1 test object.
- Generate a COMPLETE pytest file.
- Include at least one `test_*` function.
- Target ENTRY FUNCTION: `{entry_function_qualname}`.
- Use `{project_import_root}` import root.
- Use valid, realistic inputs only.
- DO NOT use `file:///some/path/on/disk`.
- DO NOT use `pytest.raises`, `try/except`, or exception assertion patterns.
- Include meaningful `assert` statements on return values.
- Do not use trivial assertions like `assert True`.
- If environment variables are needed, set and restore them safely.
- Keep tests deterministic and short.

Expected behavior area:
- Derive boolean outcomes from should_bypass_proxies logic.
- Use realistic URLs such as:
  - http://192.168.0.1/
  - http://172.16.1.12/
  - http://google.com:6000/

Context:
CALL CHAIN:
{call_chain_text}

INFERRED CONSTRAINTS:
{constraints_json_text}

ENTRY METHOD SUMMARY:
{method_summary}

ENTRY METHOD SOURCE:
{entry_method_source}

INTRA-FILE CONTEXT:
{intra_file_context}
""".strip()

    raw = llm.chat([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ])
    payload = _extract_json_from_response(raw)
    tests = payload.get("tests", [])
    if not tests:
        raise RuntimeError("Positive generation returned no tests.")

    test0 = tests[0]
    if not isinstance(test0, dict) or "code" not in test0:
        raise RuntimeError("Positive generation schema missing tests[0].code")
    return str(test0["code"])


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
    negative_constraints_json_text = _build_negative_constraints_json_text()
    negative_call_chain_text = _build_negative_call_chain_text()
    positive_constraints_json_text = _build_positive_constraints_json_text()
    positive_call_chain_text = _build_positive_call_chain_text()

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    (buggy_root / GENERATED_TESTS_DIR).mkdir(parents=True, exist_ok=True)
    (fixed_root / GENERATED_TESTS_DIR).mkdir(parents=True, exist_ok=True)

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

    # Negative generation loop.
    negative_attempt_logs: list[dict[str, Any]] = []
    accepted_negative_tests: list[dict[str, Any]] = []

    logger.info("Starting negative test generation loop (max_attempts=%d)", MAX_ATTEMPTS)

    for attempt in range(1, MAX_ATTEMPTS + 1):
        if len(accepted_negative_tests) >= TARGET_NEGATIVE_COUNT:
            break

        logger.info("Negative attempt %d/%d: generating candidate test", attempt, MAX_ATTEMPTS)
        generated = test_agent.generate_tests(
            project_import_root=PROJECT_IMPORT_ROOT,
            entry_function_qualname=ENTRY_FUNCTION_QUALNAME,
            intra_file_context=intra_file_context,
            entry_method_source=entry_method_source,
            method_summary=method_summary,
            call_chain_text=negative_call_chain_text,
            constraints_json_text=negative_constraints_json_text,
            max_tests=1,
            mode="negative",
        )

        if not generated.tests:
            negative_attempt_logs.append(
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

        if _catches_exception_in_test(test_code):
            logger.info("Negative attempt %d rejected: catches/asserts exception", attempt)
            negative_attempt_logs.append(
                {
                    "attempt_number": attempt,
                    "generated_test_code": test_code,
                    "execution_status": "discarded_catches_exception",
                    "exception_type": None,
                    "traceback_snippet": "",
                    "self_debug_applied": False,
                }
            )
            continue

        run_payload = run_test_in_repo(
            project_root=str(buggy_root),
            python_exe=PYTHON_EXE,
            test_code=test_code,
            test_name=f"test_negative_attempt_{attempt}.py",
        )
        buggy_result: PytestResult = run_payload["result"]

        log_entry: dict[str, Any] = {
            "attempt_number": attempt,
            "generated_test_code": test_code,
            "execution_status": buggy_result.status,
            "exception_type": buggy_result.exception_type,
            "traceback_snippet": _traceback_snippet(buggy_result.traceback),
            "self_debug_applied": False,
        }

        if validate_negative_test(buggy_result):
            logger.info("Negative attempt %d accepted directly", attempt)
            accepted_negative_tests.append(
                {
                    "test_code": test_code,
                    "buggy_result": buggy_result,
                    "rel_test_file": run_payload["rel_test_file"],
                }
            )
            negative_attempt_logs.append(log_entry)
            continue

        if buggy_result.status in {"fail", "error", "timeout"}:
            logger.info("Negative attempt %d not valid; applying self-debug once", attempt)
            try:
                fixed_code = self_debug_agent.fix_test(
                    failing_test_code=test_code,
                    pytest_stdout=buggy_result.stdout,
                    pytest_stderr=buggy_result.stderr,
                    traceback_text=buggy_result.traceback,
                    intra_file_context=intra_file_context,
                    entry_method_source=entry_method_source,
                    method_summary=method_summary,
                    call_chain_text=negative_call_chain_text,
                    constraints_json_text=negative_constraints_json_text,
                    entry_function_qualname=ENTRY_FUNCTION_QUALNAME,
                    project_import_root=PROJECT_IMPORT_ROOT,
                )

                log_entry["self_debug_applied"] = True
                log_entry["self_debug_generated_test_code"] = fixed_code

                if _catches_exception_in_test(fixed_code):
                    log_entry["self_debug_execution_status"] = "discarded_catches_exception"
                    negative_attempt_logs.append(log_entry)
                    continue

                debug_payload = run_test_in_repo(
                    project_root=str(buggy_root),
                    python_exe=PYTHON_EXE,
                    test_code=fixed_code,
                    test_name=f"test_negative_attempt_{attempt}_debug.py",
                )
                debug_result: PytestResult = debug_payload["result"]

                log_entry["self_debug_execution_status"] = debug_result.status
                log_entry["self_debug_exception_type"] = debug_result.exception_type
                log_entry["self_debug_traceback_snippet"] = _traceback_snippet(debug_result.traceback)

                if validate_negative_test(debug_result):
                    logger.info("Negative attempt %d accepted after self-debug", attempt)
                    accepted_negative_tests.append(
                        {
                            "test_code": fixed_code,
                            "buggy_result": debug_result,
                            "rel_test_file": debug_payload["rel_test_file"],
                        }
                    )
            except Exception as exc:
                log_entry["self_debug_error"] = f"{type(exc).__name__}: {exc}"

        negative_attempt_logs.append(log_entry)

    if len(accepted_negative_tests) < TARGET_NEGATIVE_COUNT:
        logger.error("No acceptable negative test found after %d attempts", MAX_ATTEMPTS)
        save_json(RESULTS_DIR / "attempt_logs.json", {"negative": negative_attempt_logs, "positive": []})
        save_json(RESULTS_DIR / "suite_summary.json", {
            "negative_tests_found": len(accepted_negative_tests),
            "positive_tests_found": 0,
            "target_function": ENTRY_FUNCTION_QUALNAME,
            "buggy_repo": str(buggy_root),
            "fixed_repo": str(fixed_root),
            "notes": "Failed before positive generation: no accepted negative test",
        })
        save_json(RESULTS_DIR / "llm_events.json", event_logger.events)
        return 1

    accepted_negative = accepted_negative_tests[0]
    accepted_negative_code = accepted_negative["test_code"]
    accepted_negative_buggy_result: PytestResult = accepted_negative["buggy_result"]

    save_text(RESULTS_DIR / "accepted_negative_test.py", accepted_negative_code)

    fixed_negative_payload = run_test_in_repo(
        project_root=str(fixed_root),
        python_exe=PYTHON_EXE,
        test_code=accepted_negative_code,
        test_name="accepted_negative_test.py",
    )
    fixed_negative_result: PytestResult = fixed_negative_payload["result"]

    save_json(
        RESULTS_DIR / "buggy_result_negative.json",
        {
            **_result_to_json_dict(accepted_negative_buggy_result),
            "acceptance_rule": "exception_type == TypeError AND traceback contains requests/utils.py",
        },
    )
    save_json(
        RESULTS_DIR / "fixed_result_negative.json",
        {
            **_result_to_json_dict(fixed_negative_result),
            "is_expected": fixed_negative_result.status == "pass" or fixed_negative_result.exception_type != "TypeError",
            "expectation": "pass OR no TypeError on fixed repo",
        },
    )

    # Positive generation loop.
    logger.info("Starting positive test generation loop")

    positive_attempt_logs: list[dict[str, Any]] = []
    accepted_positive_tests: list[dict[str, Any]] = []

    for attempt in range(1, MAX_POSITIVE_ATTEMPTS + 1):
        if len(accepted_positive_tests) >= TARGET_POSITIVE_COUNT:
            break

        logger.info("Positive attempt %d/%d: generating candidate test", attempt, MAX_POSITIVE_ATTEMPTS)
        log_entry: dict[str, Any] = {
            "attempt_number": attempt,
            "self_debug_applied": False,
        }

        try:
            test_code = generate_positive_candidate(
                llm=llm,
                project_import_root=PROJECT_IMPORT_ROOT,
                entry_function_qualname=ENTRY_FUNCTION_QUALNAME,
                intra_file_context=intra_file_context,
                entry_method_source=entry_method_source,
                method_summary=method_summary,
                call_chain_text=positive_call_chain_text,
                constraints_json_text=positive_constraints_json_text,
            )
        except Exception as exc:
            logger.info("Positive attempt %d rejected: generation error", attempt)
            log_entry["generated_test_code"] = ""
            log_entry["execution_status"] = "generation_error"
            log_entry["rejection_reason"] = f"{type(exc).__name__}: {exc}"
            positive_attempt_logs.append(log_entry)
            continue

        log_entry["generated_test_code"] = test_code

        if not is_meaningful_positive_test(test_code):
            reason = "missing assert"
            if "assert " in test_code and "should_bypass_proxies" not in test_code.lower():
                reason = "assertions unrelated to should_bypass_proxies"
            elif "assert true" in test_code.lower():
                reason = "trivial assert True"
            logger.info("Positive attempt %d rejected: %s", attempt, reason)
            log_entry["execution_status"] = "rejected_not_meaningful"
            log_entry["rejection_reason"] = reason
            positive_attempt_logs.append(log_entry)
            continue

        buggy_payload = run_test_in_repo(
            project_root=str(buggy_root),
            python_exe=PYTHON_EXE,
            test_code=test_code,
            test_name=f"test_positive_attempt_{attempt}.py",
        )
        buggy_result: PytestResult = buggy_payload["result"]

        fixed_payload = run_test_in_repo(
            project_root=str(fixed_root),
            python_exe=PYTHON_EXE,
            test_code=test_code,
            test_name=f"test_positive_attempt_{attempt}.py",
        )
        fixed_result: PytestResult = fixed_payload["result"]

        accepted, reason = validate_positive_test(test_code, buggy_result, fixed_result)

        log_entry.update(
            {
                "execution_status": "accepted" if accepted else "rejected",
                "rejection_reason": None if accepted else reason,
                "buggy_status": buggy_result.status,
                "buggy_exception_type": buggy_result.exception_type,
                "buggy_traceback_snippet": _traceback_snippet(buggy_result.traceback),
                "fixed_status": fixed_result.status,
                "fixed_exception_type": fixed_result.exception_type,
                "fixed_traceback_snippet": _traceback_snippet(fixed_result.traceback),
            }
        )

        if accepted:
            logger.info("Positive attempt %d accepted", attempt)
            accepted_positive_tests.append(
                {
                    "test_code": test_code,
                    "buggy_result": buggy_result,
                    "fixed_result": fixed_result,
                }
            )
            positive_attempt_logs.append(log_entry)
            continue

        import_like_failure = (
            buggy_result.exception_type in {"ImportError", "ModuleNotFoundError", "NameError"}
            or fixed_result.exception_type in {"ImportError", "ModuleNotFoundError", "NameError"}
            or buggy_result.status == "error"
            or fixed_result.status == "error"
        )

        if import_like_failure:
            logger.info("Positive attempt %d rejected: failed on setup/import; applying self-debug", attempt)
            try:
                debug_code = self_debug_agent.fix_test(
                    failing_test_code=test_code,
                    pytest_stdout=buggy_result.stdout,
                    pytest_stderr=buggy_result.stderr,
                    traceback_text=buggy_result.traceback,
                    intra_file_context=intra_file_context,
                    entry_method_source=entry_method_source,
                    method_summary=method_summary,
                    call_chain_text=positive_call_chain_text,
                    constraints_json_text=positive_constraints_json_text,
                    entry_function_qualname=ENTRY_FUNCTION_QUALNAME,
                    project_import_root=PROJECT_IMPORT_ROOT,
                )

                log_entry["self_debug_applied"] = True
                log_entry["self_debug_generated_test_code"] = debug_code

                if not is_meaningful_positive_test(debug_code):
                    logger.info("Positive attempt %d rejected after self-debug: missing assert", attempt)
                    log_entry["self_debug_execution_status"] = "rejected_not_meaningful"
                    positive_attempt_logs.append(log_entry)
                    continue

                dbg_buggy_payload = run_test_in_repo(
                    project_root=str(buggy_root),
                    python_exe=PYTHON_EXE,
                    test_code=debug_code,
                    test_name=f"test_positive_attempt_{attempt}_debug.py",
                )
                dbg_buggy_result: PytestResult = dbg_buggy_payload["result"]

                dbg_fixed_payload = run_test_in_repo(
                    project_root=str(fixed_root),
                    python_exe=PYTHON_EXE,
                    test_code=debug_code,
                    test_name=f"test_positive_attempt_{attempt}_debug.py",
                )
                dbg_fixed_result: PytestResult = dbg_fixed_payload["result"]

                dbg_accepted, dbg_reason = validate_positive_test(debug_code, dbg_buggy_result, dbg_fixed_result)

                log_entry["self_debug_execution_status"] = "accepted" if dbg_accepted else "rejected"
                log_entry["self_debug_rejection_reason"] = None if dbg_accepted else dbg_reason
                log_entry["self_debug_buggy_status"] = dbg_buggy_result.status
                log_entry["self_debug_buggy_exception_type"] = dbg_buggy_result.exception_type
                log_entry["self_debug_fixed_status"] = dbg_fixed_result.status
                log_entry["self_debug_fixed_exception_type"] = dbg_fixed_result.exception_type

                if dbg_accepted:
                    logger.info("Positive attempt %d accepted after self-debug", attempt)
                    accepted_positive_tests.append(
                        {
                            "test_code": debug_code,
                            "buggy_result": dbg_buggy_result,
                            "fixed_result": dbg_fixed_result,
                        }
                    )
            except Exception as exc:
                log_entry["self_debug_error"] = f"{type(exc).__name__}: {exc}"

        positive_attempt_logs.append(log_entry)

    for idx, item in enumerate(accepted_positive_tests, start=1):
        save_text(RESULTS_DIR / f"accepted_positive_test_{idx}.py", item["test_code"])
        save_json(RESULTS_DIR / f"buggy_result_positive_{idx}.json", _result_to_json_dict(item["buggy_result"]))
        save_json(RESULTS_DIR / f"fixed_result_positive_{idx}.json", _result_to_json_dict(item["fixed_result"]))

    save_json(RESULTS_DIR / "attempt_logs.json", {"negative": negative_attempt_logs, "positive": positive_attempt_logs})

    summary = {
        "negative_tests_found": len(accepted_negative_tests),
        "positive_tests_found": len(accepted_positive_tests),
        "target_function": ENTRY_FUNCTION_QUALNAME,
        "buggy_repo": str(buggy_root),
        "fixed_repo": str(fixed_root),
        "notes": (
            "Phase 1 suite generation complete. "
            "Negative and positive tests generated/validated with repo-specific execution checks."
        ),
    }
    save_json(RESULTS_DIR / "suite_summary.json", summary)
    save_json(RESULTS_DIR / "llm_events.json", event_logger.events)

    logger.info(
        "Phase-1 suite run complete. negative=%d positive=%d",
        len(accepted_negative_tests),
        len(accepted_positive_tests),
    )

    if len(accepted_negative_tests) < TARGET_NEGATIVE_COUNT:
        return 1
    if len(accepted_positive_tests) < TARGET_POSITIVE_COUNT:
        return 1
    return 0


def main() -> None:
    try:
        code = run_phase1()
    except Exception as exc:
        logging.basicConfig(level=logging.ERROR, format="%(asctime)s [%(levelname)s] %(message)s")
        logging.error("Unhandled error in phase-1 run: %s", exc)
        logging.error("%s", traceback.format_exc())
        raise SystemExit(2)

    raise SystemExit(code)


if __name__ == "__main__":
    main()
