from __future__ import annotations

import re
from typing import Any, Protocol

from rted.agents.llm_client import LLMClient


class EventLogger(Protocol):
    """Minimal logger protocol used by RTED agents."""

    def log(self, event: dict[str, Any]) -> None:
        """Log an event payload."""


class SelfDebugAgent:
    """Repairs failing generated tests while preserving RTED test intent."""

    def __init__(self, llm: LLMClient, logger: EventLogger | None = None) -> None:
        self.llm = llm
        self.logger = logger

    def fix_test(
        self,
        *,
        failing_test_code: str,
        pytest_stdout: str,
        pytest_stderr: str,
        traceback_text: str,
        intra_file_context: str,
        entry_method_source: str,
        method_summary: str,
        call_chain_text: str,
        constraints_json_text: str,
        entry_function_qualname: str,
        project_import_root: str,
    ) -> str:
        """Revise a failing pytest file and return the full corrected test file code."""
        messages = self._build_messages(
            failing_test_code=failing_test_code,
            pytest_stdout=pytest_stdout,
            pytest_stderr=pytest_stderr,
            traceback_text=traceback_text,
            intra_file_context=intra_file_context,
            entry_method_source=entry_method_source,
            method_summary=method_summary,
            call_chain_text=call_chain_text,
            constraints_json_text=constraints_json_text,
            entry_function_qualname=entry_function_qualname,
            project_import_root=project_import_root,
        )
        raw_output = self.llm.chat(messages)

        if self.logger is not None:
            self.logger.log(
                {
                    "stage": "self_debug",
                    "messages": messages,
                    "output": raw_output,
                }
            )

        revised_code = _strip_code_fences(raw_output).strip()
        if not revised_code:
            raise RuntimeError("SelfDebugAgent returned empty code output.")

        if not _contains_entry_reference(revised_code, entry_function_qualname):
            raise RuntimeError(
                "Revised test does not appear to call/reference the entry function: "
                f"{entry_function_qualname}"
            )

        return revised_code

    def _build_messages(
        self,
        *,
        failing_test_code: str,
        pytest_stdout: str,
        pytest_stderr: str,
        traceback_text: str,
        intra_file_context: str,
        entry_method_source: str,
        method_summary: str,
        call_chain_text: str,
        constraints_json_text: str,
        entry_function_qualname: str,
        project_import_root: str,
    ) -> list[dict[str, str]]:
        system_prompt = (
            "You are an expert Python debugger and pytest engineer. "
            "Revise failing tests so they run correctly while preserving intent."
        )

        user_prompt = f"""
Task:
Revise the failing pytest file so it runs and still targets the intended project path.
Return ONLY the full revised pytest file code. No markdown fences. No explanations.

Hard requirements:
- Preserve test intent: the revised test must still call/reach ENTRY FUNCTION `{entry_function_qualname}`.
- Fix issues such as ImportError, NameError, wrong instance/class usage, missing setup/fixtures,
  and incomplete dummy object methods (including required magic methods).
- Use `{project_import_root}` as the import-root hint.
- Keep tests deterministic (seed randomness if used).
- No network calls.
- Minimize mocks; if stubs are necessary, keep them minimal and explicit.
- Keep the test file short and executable.

Context:
CALL CHAIN:
{call_chain_text}

INFERRED CONSTRAINTS (JSON text; may be empty):
{constraints_json_text or "{}"}

ENTRY METHOD SUMMARY:
{method_summary}

ENTRY METHOD SOURCE:
{entry_method_source}

INTRA-FILE CONTEXT:
{intra_file_context}

FAILING TEST FILE:
{failing_test_code}

PYTEST STDOUT:
{pytest_stdout}

PYTEST STDERR:
{pytest_stderr}

TRACEBACK:
{traceback_text}
""".strip()
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]


def _strip_code_fences(text: str) -> str:
    """Remove common markdown code fences from model output."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```python"):
        cleaned = cleaned[len("```python") :].strip()
    elif cleaned.startswith("```py"):
        cleaned = cleaned[len("```py") :].strip()
    elif cleaned.startswith("```"):
        cleaned = cleaned[len("```") :].strip()

    if cleaned.endswith("```"):
        cleaned = cleaned[:-3].strip()
    return cleaned


def _contains_entry_reference(code: str, entry_function_qualname: str) -> bool:
    """Heuristic check to ensure revised code still references the entry callable."""
    full_pattern = re.escape(entry_function_qualname)
    if re.search(full_pattern, code):
        return True

    tail_name = entry_function_qualname.rsplit(".", maxsplit=1)[-1]
    tail_pattern = rf"\b{re.escape(tail_name)}\b"
    return re.search(tail_pattern, code) is not None


# Example usage:
#
# from rted.agents.llm_client import LLMClient
# from rted.agents.self_debug_agent import SelfDebugAgent
#
# llm = LLMClient(model="gpt-4o")
# debug_agent = SelfDebugAgent(llm=llm)
# fixed_code = debug_agent.fix_test(
#     failing_test_code="import pytest\n...",
#     pytest_stdout="",
#     pytest_stderr="E   ImportError: ...",
#     traceback_text="Traceback (most recent call last): ...",
#     intra_file_context="...module source...",
#     entry_method_source="def entry(...): ...",
#     method_summary="Entry validates inputs and calls helper().",
#     call_chain_text="entry -> helper -> focal",
#     constraints_json_text='{"constraints":[]}',
#     entry_function_qualname="myproj.pkg.module.entry",
#     project_import_root="myproj",
# )
