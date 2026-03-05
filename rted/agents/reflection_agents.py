from __future__ import annotations

import json
from json import JSONDecodeError
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from rted.agents.llm_client import LLMClient


class EventLogger(Protocol):
    """Minimal logger protocol used by reflection agents."""

    def log(self, event: dict[str, Any]) -> None:
        """Log an event payload."""


class ReflectionDecision(BaseModel):
    """Decision schema produced by type/semantic reflection agents."""

    decision: Literal["true_positive", "false_positive"]
    confidence: float = Field(..., ge=0.0, le=1.0)
    reasons: list[str] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)


class MetaDecision(BaseModel):
    """Final reflection decision schema produced by the meta agent."""

    is_true_positive: bool
    confidence: float = Field(..., ge=0.0, le=1.0)
    justification: str
    refinement_instructions: list[str] = Field(default_factory=list)


class TypeConsistencyAgent:
    """Evaluates whether generated test inputs satisfy inferred type constraints."""

    def __init__(self, llm: LLMClient, logger: EventLogger | None = None) -> None:
        self.llm = llm
        self.logger = logger

    def evaluate(
        self,
        *,
        generated_test_code: str,
        traceback_text: str,
        constraints_json_text: str,
        call_chain_text: str,
    ) -> ReflectionDecision:
        """Classify test outcome by checking test inputs against inferred constraints."""
        messages = self._build_messages(
            generated_test_code=generated_test_code,
            traceback_text=traceback_text,
            constraints_json_text=constraints_json_text,
            call_chain_text=call_chain_text,
        )
        raw = self.llm.chat(messages)

        if self.logger is not None:
            self.logger.log(
                {
                    "stage": "reflect_type",
                    "messages": messages,
                    "output": raw,
                }
            )

        parsed = parse_strict_json(raw_output=raw, stage_name="reflect_type")
        return ReflectionDecision.model_validate(parsed)

    def _build_messages(
        self,
        *,
        generated_test_code: str,
        traceback_text: str,
        constraints_json_text: str,
        call_chain_text: str,
    ) -> list[dict[str, str]]:
        system_prompt = (
            "You are an expert Python type-consistency reviewer for generated unit tests. "
            "Return only STRICT JSON."
        )
        user_prompt = f"""
Evaluate whether the test inputs satisfy inferred constraints.
If inputs violate constraints, classify as false_positive.

Return STRICT JSON only (no markdown, no prose) with exactly this schema:
{{
  "decision": "true_positive" | "false_positive",
  "confidence": 0.0,
  "reasons": ["..."],
  "suggestions": ["..."]
}}

Guidance:
- Focus on whether provided values/objects match expected types, fields, and magic methods.
- Use traceback evidence when possible.
- Suggestions should be actionable (e.g., add __iter__, pass numeric type, initialize required fields).

CALL CHAIN:
{call_chain_text}

CONSTRAINTS JSON:
{constraints_json_text or "{}"}

GENERATED TEST CODE:
{generated_test_code}

TRACEBACK:
{traceback_text}
""".strip()
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]


class SemanticValidityAgent:
    """Evaluates whether generated tests represent realistic and valid program usage."""

    def __init__(self, llm: LLMClient, logger: EventLogger | None = None) -> None:
        self.llm = llm
        self.logger = logger

    def evaluate(
        self,
        *,
        generated_test_code: str,
        traceback_text: str,
        intra_file_context: str,
        entry_method_source: str,
        method_summary: str,
        call_chain_text: str,
    ) -> ReflectionDecision:
        """Classify test outcome by semantic realism and target-path validity."""
        messages = self._build_messages(
            generated_test_code=generated_test_code,
            traceback_text=traceback_text,
            intra_file_context=intra_file_context,
            entry_method_source=entry_method_source,
            method_summary=method_summary,
            call_chain_text=call_chain_text,
        )
        raw = self.llm.chat(messages)

        if self.logger is not None:
            self.logger.log(
                {
                    "stage": "reflect_semantic",
                    "messages": messages,
                    "output": raw,
                }
            )

        parsed = parse_strict_json(raw_output=raw, stage_name="reflect_semantic")
        return ReflectionDecision.model_validate(parsed)

    def _build_messages(
        self,
        *,
        generated_test_code: str,
        traceback_text: str,
        intra_file_context: str,
        entry_method_source: str,
        method_summary: str,
        call_chain_text: str,
    ) -> list[dict[str, str]]:
        system_prompt = (
            "You are an expert Python semantic test-validity reviewer. "
            "Return only STRICT JSON."
        )
        user_prompt = f"""
Evaluate whether this test is semantically realistic and valid.
Check for hallucinated methods/attributes, impossible API usage, and test-side mistakes.
Assess whether the TypeError comes from target program path, not from broken test setup.

Return STRICT JSON only (no markdown, no prose) with exactly this schema:
{{
  "decision": "true_positive" | "false_positive",
  "confidence": 0.0,
  "reasons": ["..."],
  "suggestions": ["..."]
}}

CALL CHAIN:
{call_chain_text}

ENTRY METHOD SUMMARY:
{method_summary}

ENTRY METHOD SOURCE:
{entry_method_source}

INTRA-FILE CONTEXT:
{intra_file_context}

GENERATED TEST CODE:
{generated_test_code}

TRACEBACK:
{traceback_text}
""".strip()
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]


class MetaEvaluationAgent:
    """Deterministically combines reflection decisions into a final decision."""

    def __init__(self, llm: LLMClient, logger: EventLogger | None = None) -> None:
        self.llm = llm
        self.logger = logger

    def decide(
        self,
        *,
        type_consistency: ReflectionDecision,
        semantic_validity: ReflectionDecision,
        generated_test_code: str,
        traceback_text: str,
    ) -> MetaDecision:
        """Produce a deterministic final decision from two reflection signals."""
        tc = type_consistency
        sv = semantic_validity

        if tc.decision == sv.decision:
            is_true_positive = tc.decision == "true_positive"
            confidence = round((tc.confidence + sv.confidence) / 2.0, 6)
            justification = (
                f"Both agents agreed on '{tc.decision}' with averaged confidence "
                f"{confidence:.3f}."
            )
        else:
            if tc.confidence > sv.confidence:
                chosen = tc
                source = "type_consistency"
            elif sv.confidence > tc.confidence:
                chosen = sv
                source = "semantic_validity"
            else:
                # Tie-breaker prefers false_positive to suppress likely spurious reports.
                if "false_positive" in {tc.decision, sv.decision}:
                    chosen = tc if tc.decision == "false_positive" else sv
                    source = "tie_break_false_positive"
                else:
                    chosen = tc
                    source = "tie_break_type_consistency"

            is_true_positive = chosen.decision == "true_positive"
            confidence = round(max(tc.confidence, sv.confidence), 6)
            justification = (
                "Agents disagreed; selected "
                f"'{chosen.decision}' from {source} using higher-confidence rule."
            )

        refinement_instructions = _dedupe_preserve_order(tc.suggestions + sv.suggestions)
        meta = MetaDecision(
            is_true_positive=is_true_positive,
            confidence=confidence,
            justification=justification,
            refinement_instructions=refinement_instructions,
        )

        if self.logger is not None:
            self.logger.log(
                {
                    "stage": "reflect_meta",
                    "input": {
                        "type_consistency": tc.model_dump(),
                        "semantic_validity": sv.model_dump(),
                        "generated_test_code": generated_test_code,
                        "traceback_text": traceback_text,
                    },
                    "output": meta.model_dump(),
                }
            )

        return meta


def parse_strict_json(raw_output: str, stage_name: str) -> dict[str, Any]:
    """Parse strict JSON response, retrying after markdown-fence cleanup."""
    text = (raw_output or "").strip()
    if not text:
        raise RuntimeError(f"{stage_name} returned empty output.")

    try:
        return json.loads(text)
    except JSONDecodeError:
        cleaned = _strip_json_fences(text)
        try:
            return json.loads(cleaned)
        except JSONDecodeError as exc:
            raise RuntimeError(
                f"{stage_name} returned invalid JSON. Raw output:\n{raw_output}"
            ) from exc


def _strip_json_fences(text: str) -> str:
    """Strip common markdown fences around JSON output."""
    cleaned = text.strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned[len("```json") :].strip()
    elif cleaned.startswith("```"):
        cleaned = cleaned[len("```") :].strip()

    if cleaned.endswith("```"):
        cleaned = cleaned[:-3].strip()
    return cleaned


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    """De-duplicate while preserving order and skipping empty strings."""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        normalized = item.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    return result


# Example usage:
#
# from rted.agents.llm_client import LLMClient
# from rted.agents.reflection_agents import (
#     MetaEvaluationAgent,
#     SemanticValidityAgent,
#     TypeConsistencyAgent,
# )
#
# llm = LLMClient(model="gpt-4o")
# type_agent = TypeConsistencyAgent(llm=llm)
# semantic_agent = SemanticValidityAgent(llm=llm)
# meta_agent = MetaEvaluationAgent(llm=llm)
#
# type_decision = type_agent.evaluate(
#     generated_test_code="import pytest\n...",
#     traceback_text="Traceback (most recent call last): ...",
#     constraints_json_text='{"constraints":[...]}',
#     call_chain_text="entry -> helper -> focal",
# )
#
# semantic_decision = semantic_agent.evaluate(
#     generated_test_code="import pytest\n...",
#     traceback_text="Traceback (most recent call last): ...",
#     intra_file_context="...module source...",
#     entry_method_source="def entry(...): ...",
#     method_summary="Entry validates then dispatches to helper.",
#     call_chain_text="entry -> helper -> focal",
# )
#
# final_decision = meta_agent.decide(
#     type_consistency=type_decision,
#     semantic_validity=semantic_decision,
#     generated_test_code="import pytest\n...",
#     traceback_text="Traceback (most recent call last): ...",
# )
