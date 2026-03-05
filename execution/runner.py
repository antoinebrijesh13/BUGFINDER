from __future__ import annotations

import re
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any


class PytestRunner:
    """Runs generated pytest code and returns a structured RTED-friendly result."""

    def __init__(
        self,
        project_root: str | Path,
        env_setup_cmd: str | None = None,
        tmp_tests_dir: str | Path = ".rted_tmp/tests",
        timeout_sec: int = 60,
        pytest_cmd: str = "python -m pytest",
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.env_setup_cmd = env_setup_cmd
        self.tmp_tests_dir = Path(tmp_tests_dir)
        self.timeout_sec = timeout_sec
        self.pytest_cmd = pytest_cmd

    def run_test_code(self, test_code: str, test_filename: str | None = None) -> dict[str, Any]:
        start = time.perf_counter()
        tests_dir = (self.project_root / self.tmp_tests_dir).resolve()
        tests_dir.mkdir(parents=True, exist_ok=True)
        uv_cache_dir = (self.project_root / ".rted_tmp/.uv_cache").resolve()
        uv_cache_dir.mkdir(parents=True, exist_ok=True)

        filename = test_filename or f"test_rted_{uuid.uuid4().hex[:8]}.py"
        if not filename.startswith("test_"):
            filename = f"test_{filename}"
        test_path = tests_dir / filename
        test_path.write_text(test_code, encoding="utf-8")

        pytest_target = str(test_path.relative_to(self.project_root))
        cmd = f"{self.pytest_cmd} -q --maxfail=1 {pytest_target}"
        shell_cmd = cmd if not self.env_setup_cmd else f"{self.env_setup_cmd} && {cmd}"

        try:
            completed = subprocess.run(
                ["bash", "-lc", shell_cmd],
                cwd=self.project_root,
                capture_output=True,
                text=True,
                env={**os.environ, "UV_CACHE_DIR": str(uv_cache_dir)},
                timeout=self.timeout_sec,
                check=False,
            )
            duration = time.perf_counter() - start
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
            combined = _join_output(stdout, stderr)
            exception_type = _extract_exception_type(combined)

            status = "pass"
            if completed.returncode != 0:
                status = "fail" if exception_type else "error"

            return {
                "status": status,
                "exit_code": completed.returncode,
                "exception_type": exception_type,
                "is_type_error": exception_type == "TypeError",
                "traceback": _extract_traceback(combined),
                "stdout": stdout,
                "stderr": stderr,
                "duration_sec": round(duration, 6),
                "test_file": str(test_path),
            }
        except subprocess.TimeoutExpired as exc:
            duration = time.perf_counter() - start
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            combined = _join_output(stdout, stderr)
            return {
                "status": "timeout",
                "exit_code": -1,
                "exception_type": _extract_exception_type(combined),
                "is_type_error": "TypeError" in combined,
                "traceback": _extract_traceback(combined),
                "stdout": stdout,
                "stderr": stderr,
                "duration_sec": round(duration, 6),
                "test_file": str(test_path),
            }


def _join_output(stdout: str, stderr: str) -> str:
    if stdout and stderr:
        return f"{stdout}\n{stderr}"
    return stdout or stderr


def _extract_exception_type(text: str) -> str | None:
    if not text:
        return None

    # Common pytest failure line: "E   TypeError: ..."
    matches = re.findall(
        r"(?m)^\s*E\s+([A-Za-z_][\w.]*(?:Error|Exception))\s*:",
        text,
    )
    if matches:
        return matches[-1].split(".")[-1]

    # Python traceback tail: "TypeError: ..."
    matches = re.findall(
        r"(?m)^([A-Za-z_][\w.]*(?:Error|Exception))\s*:",
        text,
    )
    if matches:
        return matches[-1].split(".")[-1]

    return None


def _extract_traceback(text: str) -> str:
    if not text:
        return ""

    start_idx = text.rfind("Traceback (most recent call last):")
    if start_idx != -1:
        return text[start_idx:].strip()

    # Pytest often reports stack frames without the canonical traceback header.
    if "E   " in text or "FAILED" in text:
        return text.strip()

    return ""
