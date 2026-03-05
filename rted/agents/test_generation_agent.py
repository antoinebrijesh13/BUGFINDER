from __future__ import annotations

import json
from json import JSONDecodeError
from typing import Any, Protocol

from pydantic import BaseModel, Field

from rted.agents.llm_client import LLMClient


class EventLogger(Protocol):
    """Minimal logger protocol used by RTED agents."""

    def log(self, event: dict[str, Any]) -> None:
        """Log an event payload."""


class GeneratedTest(BaseModel):
    """Single generated pytest artifact."""

    name: str = Field(..., min_length=1)
    code: str = Field(..., min_length=1, description="Complete pytest file content.")


class TestGenResponse(BaseModel):
    """Schema for test generation output."""

    tests: list[GeneratedTest] = Field(default_factory=list)


class SummarizeAgent:
    """Generates a concise entry-method summary to guide test generation."""

    def __init__(self, llm: LLMClient, logger: EventLogger | None = None) -> None:
        self.llm = llm
        self.logger = logger

    def summarize(self, intra_file_context: str, entry_method_source: str) -> str:
        """Summarize entry-method behavior in 5-10 lines for downstream prompting."""
        messages = self._build_messages(
            intra_file_context=intra_file_context,
            entry_method_source=entry_method_source,
        )
        raw_output = self.llm.chat(messages)

        if self.logger is not None:
            self.logger.log(
                {
                    "stage": "summarize",
                    "messages": messages,
                    "output": raw_output,
                }
            )
        return raw_output.strip()

    def _build_messages(
        self,
        intra_file_context: str,
        entry_method_source: str,
    ) -> list[dict[str, str]]:
        system_prompt = (
            "You are an expert Python code analyst. "
            "Write concise, accurate summaries used for unit test generation."
        )
        user_prompt = f"""
Summarize the ENTRY METHOD in 5-10 lines.

Focus on:
1) Purpose and behavior.
2) Important parameters and expected valid input shapes/types.
3) Flow to helper calls and focal method paths (if visible).
4) Outputs and side effects relevant for tests.

Be concrete and avoid speculation beyond visible code.

INTRA-FILE CONTEXT:
{intra_file_context}

ENTRY METHOD SOURCE:
{entry_method_source}
""".strip()
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]


class TestGenerationAgent:
    """Generates strict-JSON pytest files from RTED context."""

    def __init__(self, llm: LLMClient, logger: EventLogger | None = None) -> None:
        self.llm = llm
        self.logger = logger

    def generate_tests(
        self,
        *,
        project_import_root: str,
        entry_function_qualname: str,
        intra_file_context: str,
        entry_method_source: str,
        method_summary: str,
        call_chain_text: str,
        constraints_json_text: str,
        max_tests: int = 1,
        mode: str = "negative",
    ) -> TestGenResponse:
        """Generate pytest tests and return validated structured output."""
        if max_tests < 1:
            raise ValueError("max_tests must be >= 1")
        if mode not in {"negative"}:
            raise ValueError(f"unsupported mode: {mode!r}")

        messages = self._build_messages(
            project_import_root=project_import_root,
            entry_function_qualname=entry_function_qualname,
            intra_file_context=intra_file_context,
            entry_method_source=entry_method_source,
            method_summary=method_summary,
            call_chain_text=call_chain_text,
            constraints_json_text=constraints_json_text,
            max_tests=max_tests,
            mode=mode,
        )
        raw_output = self.llm.chat(messages)

        if self.logger is not None:
            self.logger.log(
                {
                    "stage": "test_gen",
                    "mode": mode,
                    "messages": messages,
                    "output": raw_output,
                }
            )

        payload = parse_strict_testgen_json(raw_output)
        return TestGenResponse.model_validate(payload)

    def _build_messages(
        self,
        *,
        project_import_root: str,
        entry_function_qualname: str,
        intra_file_context: str,
        entry_method_source: str,
        method_summary: str,
        call_chain_text: str,
        constraints_json_text: str,
        max_tests: int,
        mode: str,
    ) -> list[dict[str, str]]:
        system_prompt = (
            "You are an expert Python test engineer focused on precise TypeError detection. "
            "Return only strict JSON matching the requested schema."
        )

        mode_instructions = (
            "Generate negative tests that try to trigger TypeError from the project code path. "
            "Do not trigger trivial errors from unrelated mistakes."
        )

        user_prompt = f"""
Produce STRICT JSON only (no markdown fences, no extra prose) with this exact schema:
{{"tests":[{{"name":"test_x","code":"<full pytest file>"}}]}}

Requirements:
- Return at most {max_tests} test objects.
- Python/pytest test files must be complete and executable with real imports.
- Include at least one `test_*` function in each file.
- Call this ENTRY FUNCTION: `{entry_function_qualname}`.
- Use `{project_import_root}` as import root hint when composing imports.
- Keep tests deterministic (seed randomness if used).
- Avoid network calls.
- Minimize mocks; if dummy objects are needed, include required magic methods.
- Keep files short and focused.
- Mode: `{mode}`.
- {mode_instructions}
- Do not reference undefined symbols.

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
""".strip()

        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]


def parse_strict_testgen_json(raw_output: str) -> dict[str, Any]:
    """Parse LLM output as JSON, retrying after stripping common code fences.

    Raises:
        RuntimeError: if parsing fails after fence cleanup.
    """
    text = (raw_output or "").strip()
    if not text:
        raise RuntimeError("LLM returned empty output for test generation.")

    try:
        parsed = json.loads(text)
        _validate_top_level_schema(parsed)
        return parsed
    except JSONDecodeError:
        cleaned = _strip_common_json_fences(text)
        try:
            parsed = json.loads(cleaned)
            _validate_top_level_schema(parsed)
            return parsed
        except JSONDecodeError as exc:
            raise RuntimeError(
                "Failed to parse LLM output as JSON for test generation. "
                f"Raw output:\n{raw_output}"
            ) from exc


def _strip_common_json_fences(text: str) -> str:
    """Strip common markdown code fences around JSON content."""
    stripped = text.strip()
    if stripped.startswith("```json"):
        stripped = stripped[len("```json") :].strip()
    elif stripped.startswith("```"):
        stripped = stripped[len("```") :].strip()

    if stripped.endswith("```"):
        stripped = stripped[:-3].strip()
    return stripped


def _validate_top_level_schema(payload: Any) -> None:
    if not isinstance(payload, dict):
        raise RuntimeError("Test generation JSON must be an object.")
    if "tests" not in payload:
        raise RuntimeError("Test generation JSON must include a top-level 'tests' field.")
    if not isinstance(payload["tests"], list):
        raise RuntimeError("'tests' must be a list.")


# Minimal usage example:
#
# from rted.agents.llm_client import LLMClient
# from rted.agents.test_generation_agent import SummarizeAgent, TestGenerationAgent
#
# llm = LLMClient(model="gpt-4o")
# summarize_agent = SummarizeAgent(llm=llm)
# summary = summarize_agent.summarize(
#     intra_file_context="...module source...",
#     entry_method_source="def entry(...): ...",
# )
#
# test_agent = TestGenerationAgent(llm=llm)
# response = test_agent.generate_tests(
#     project_import_root="myproj",
#     entry_function_qualname="myproj.pkg.module.entry",
#     intra_file_context="...module source...",
#     entry_method_source="def entry(...): ...",
#     method_summary=summary,
#     call_chain_text="entry -> helper -> focal",
#     constraints_json_text='{"constraints":[]}',
#     max_tests=1,
#     mode="negative",
# )
