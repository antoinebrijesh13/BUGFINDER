from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any, Protocol

from rted.agents.llm_client import LLMClient
from rted.agents.reflection_agents import (
    MetaDecision,
    MetaEvaluationAgent,
    SemanticValidityAgent,
    TypeConsistencyAgent,
)
from rted.agents.self_debug_agent import SelfDebugAgent
from rted.agents.test_generation_agent import SummarizeAgent, TestGenerationAgent


class EventLogger(Protocol):
    """Minimal logger protocol used by the pipeline."""

    def log(self, event: dict[str, Any]) -> None:
        """Log an event payload."""


class RTEDPipeline:
    """MVP orchestrator for RTED test generation, execution, and reflection."""

    def __init__(self, logger: EventLogger | None = None) -> None:
        self.logger = logger

    def run(self, config: dict[str, Any]) -> dict[str, Any]:
        """Run the full MVP loop and return final structured status."""
        cfg = self._normalize_config(config)
        output_dir = Path(cfg["output_dir"]).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)

        llm = LLMClient(
            model=cfg["model"],
            temperature=cfg["temperature"],
            max_tokens=cfg["max_tokens"],
            timeout=cfg["llm_timeout"],
        )
        summarize_agent = SummarizeAgent(llm=llm, logger=self.logger)
        test_agent = TestGenerationAgent(llm=llm, logger=self.logger)
        self_debug_agent = SelfDebugAgent(llm=llm, logger=self.logger)
        type_agent = TypeConsistencyAgent(llm=llm, logger=self.logger)
        semantic_agent = SemanticValidityAgent(llm=llm, logger=self.logger)
        meta_agent = MetaEvaluationAgent(llm=llm, logger=self.logger)

        method_summary = summarize_agent.summarize(
            intra_file_context=cfg["intra_file_context"],
            entry_method_source=cfg["entry_method_source"],
        )
        self._log_event(
            {
                "stage": "pipeline_summarized",
                "summary": method_summary,
            }
        )

        refine_notes: list[str] = []
        last_exception_type: str | None = None
        last_meta_decision: dict[str, Any] | None = None
        best_attempt: dict[str, Any] | None = None

        for attempt in range(1, cfg["max_attempts"] + 1):
            attempt_dir = output_dir / f"attempt_{attempt}"
            attempt_dir.mkdir(parents=True, exist_ok=True)

            augmented_call_chain = self._augment_call_chain(cfg["call_chain_text"], refine_notes)

            generated_code = self._generate_test_code(
                test_agent=test_agent,
                project_import_root=cfg["project_import_root"],
                entry_function_qualname=cfg["entry_function_qualname"],
                intra_file_context=cfg["intra_file_context"],
                entry_method_source=cfg["entry_method_source"],
                method_summary=method_summary,
                call_chain_text=augmented_call_chain,
                constraints_json_text=cfg["constraints_json_text"],
                refine_notes=refine_notes,
            )

            _write_file(attempt_dir / "generated_test.py", generated_code)
            self._log_event(
                {
                    "stage": "attempt_generated",
                    "attempt": attempt,
                    "path": str(attempt_dir / "generated_test.py"),
                }
            )

            run_result_initial = self._execute_test(
                project_root=cfg["project_root"],
                python_exe=cfg["python_exe"],
                timeout_sec=cfg["timeout_sec"],
                test_code=generated_code,
                test_filename=f"test_attempt_{attempt}.py",
            )

            run_result_payload: dict[str, Any] = {"initial": run_result_initial}
            run_result_effective = dict(run_result_initial)
            effective_test_code = generated_code

            if self._needs_self_debug(run_result_effective):
                fixed_test_code = self_debug_agent.fix_test(
                    failing_test_code=generated_code,
                    pytest_stdout=run_result_effective.get("stdout", ""),
                    pytest_stderr=run_result_effective.get("stderr", ""),
                    traceback_text=run_result_effective.get("traceback", ""),
                    intra_file_context=cfg["intra_file_context"],
                    entry_method_source=cfg["entry_method_source"],
                    method_summary=method_summary,
                    call_chain_text=augmented_call_chain,
                    constraints_json_text=cfg["constraints_json_text"],
                    entry_function_qualname=cfg["entry_function_qualname"],
                    project_import_root=cfg["project_import_root"],
                )
                _write_file(attempt_dir / "self_debugged_test.py", fixed_test_code)
                self._log_event(
                    {
                        "stage": "attempt_self_debugged",
                        "attempt": attempt,
                        "path": str(attempt_dir / "self_debugged_test.py"),
                    }
                )

                run_result_debug = self._execute_test(
                    project_root=cfg["project_root"],
                    python_exe=cfg["python_exe"],
                    timeout_sec=cfg["timeout_sec"],
                    test_code=fixed_test_code,
                    test_filename=f"test_attempt_{attempt}_debug.py",
                )
                run_result_payload["after_self_debug"] = run_result_debug
                run_result_effective = dict(run_result_debug)
                effective_test_code = fixed_test_code

            _write_json(attempt_dir / "run_result.json", run_result_payload)
            self._log_event(
                {
                    "stage": "attempt_executed",
                    "attempt": attempt,
                    "result": run_result_effective,
                }
            )

            last_exception_type = run_result_effective.get("exception_type")

            if not run_result_effective.get("is_type_error", False):
                best_attempt = self._select_best_attempt(
                    current=best_attempt,
                    candidate={
                        "attempt": attempt,
                        "run_result": run_result_effective,
                        "meta": None,
                        "refine_notes": list(refine_notes),
                    },
                )
                continue

            type_decision = type_agent.evaluate(
                generated_test_code=effective_test_code,
                traceback_text=run_result_effective.get("traceback", ""),
                constraints_json_text=cfg["constraints_json_text"],
                call_chain_text=augmented_call_chain,
            )
            semantic_decision = semantic_agent.evaluate(
                generated_test_code=effective_test_code,
                traceback_text=run_result_effective.get("traceback", ""),
                intra_file_context=cfg["intra_file_context"],
                entry_method_source=cfg["entry_method_source"],
                method_summary=method_summary,
                call_chain_text=augmented_call_chain,
            )
            meta_decision = meta_agent.decide(
                type_consistency=type_decision,
                semantic_validity=semantic_decision,
                generated_test_code=effective_test_code,
                traceback_text=run_result_effective.get("traceback", ""),
            )
            last_meta_decision = meta_decision.model_dump()

            reflection_payload = {
                "type_consistency": type_decision.model_dump(),
                "semantic_validity": semantic_decision.model_dump(),
                "meta": last_meta_decision,
            }
            _write_json(attempt_dir / "reflection.json", reflection_payload)
            self._log_event(
                {
                    "stage": "attempt_reflected",
                    "attempt": attempt,
                    "reflection": reflection_payload,
                }
            )

            best_attempt = self._select_best_attempt(
                current=best_attempt,
                candidate={
                    "attempt": attempt,
                    "run_result": run_result_effective,
                    "meta": last_meta_decision,
                    "refine_notes": list(refine_notes),
                },
            )

            if meta_decision.is_true_positive:
                accepted_path = output_dir / "accepted_test.py"
                _write_file(accepted_path, effective_test_code)
                self._log_event(
                    {
                        "stage": "attempt_accepted",
                        "attempt": attempt,
                        "accepted_test_path": str(accepted_path),
                    }
                )
                return {
                    "success": True,
                    "accepted_test_path": str(accepted_path),
                    "attempts": attempt,
                    "last_exception_type": last_exception_type,
                    "last_meta_decision": last_meta_decision,
                    "notes": "Accepted by deterministic meta evaluation.",
                }

            refine_notes = _dedupe_preserve_order(
                refine_notes + meta_decision.refinement_instructions
            )
            self._log_event(
                {
                    "stage": "attempt_rejected_false_positive",
                    "attempt": attempt,
                    "refine_notes": refine_notes,
                }
            )

        best_attempt_path = output_dir / "best_attempt.json"
        _write_json(best_attempt_path, best_attempt or {})
        return {
            "success": False,
            "accepted_test_path": None,
            "attempts": cfg["max_attempts"],
            "last_exception_type": last_exception_type,
            "last_meta_decision": last_meta_decision,
            "notes": (
                "No accepted test found. "
                f"Best attempt snapshot written to {best_attempt_path}."
            ),
        }

    def _normalize_config(self, config: dict[str, Any]) -> dict[str, Any]:
        required = [
            "project_root",
            "python_exe",
            "project_import_root",
            "entry_function_qualname",
            "intra_file_context",
            "entry_method_source",
            "call_chain_text",
            "constraints_json_text",
        ]
        missing = [key for key in required if key not in config]
        if missing:
            raise ValueError(f"Missing required config keys: {missing}")

        return {
            "project_root": str(config["project_root"]),
            "python_exe": str(config["python_exe"]),
            "project_import_root": str(config["project_import_root"]),
            "entry_function_qualname": str(config["entry_function_qualname"]),
            "intra_file_context": str(config["intra_file_context"]),
            "entry_method_source": str(config["entry_method_source"]),
            "call_chain_text": str(config["call_chain_text"]),
            "constraints_json_text": str(config.get("constraints_json_text", "")),
            "max_attempts": int(config.get("max_attempts", 8)),
            "timeout_sec": int(config.get("timeout_sec", 120)),
            "output_dir": str(config.get("output_dir", "./artifacts")),
            "model": str(config.get("model", "gpt-4o")),
            "temperature": float(config.get("temperature", 0.2)),
            "max_tokens": int(config.get("max_tokens", 4096)),
            "llm_timeout": int(config.get("llm_timeout", 60)),
        }

    def _generate_test_code(
        self,
        *,
        test_agent: TestGenerationAgent,
        project_import_root: str,
        entry_function_qualname: str,
        intra_file_context: str,
        entry_method_source: str,
        method_summary: str,
        call_chain_text: str,
        constraints_json_text: str,
        refine_notes: list[str],
    ) -> str:
        kwargs: dict[str, Any] = {
            "project_import_root": project_import_root,
            "entry_function_qualname": entry_function_qualname,
            "intra_file_context": intra_file_context,
            "entry_method_source": entry_method_source,
            "method_summary": method_summary,
            "call_chain_text": call_chain_text,
            "constraints_json_text": constraints_json_text,
            "max_tests": 1,
            "mode": "negative",
        }

        if self._supports_refine_notes(test_agent) and refine_notes:
            kwargs["refine_notes"] = "\n".join(f"- {note}" for note in refine_notes)

        response = test_agent.generate_tests(**kwargs)
        if not response.tests:
            raise RuntimeError("TestGenerationAgent returned no tests.")
        return response.tests[0].code

    def _execute_test(
        self,
        *,
        project_root: str,
        python_exe: str,
        timeout_sec: int,
        test_code: str,
        test_filename: str,
    ) -> dict[str, Any]:
        """Run pytest using either run_pytest() or PytestRunner fallback."""
        try:
            from rted.execution.runner import run_pytest  # type: ignore

            result_obj = run_pytest(
                project_root=project_root,
                test_code=test_code,
                python_exe=python_exe,
                timeout_sec=timeout_sec,
                env=None,
            )
            return result_obj if isinstance(result_obj, dict) else dict(result_obj)
        except Exception:
            from execution.runner import PytestRunner

            runner = PytestRunner(
                project_root=project_root,
                timeout_sec=timeout_sec,
                pytest_cmd=f"{python_exe} -m pytest",
            )
            return runner.run_test_code(test_code=test_code, test_filename=test_filename)

    def _needs_self_debug(self, run_result: dict[str, Any]) -> bool:
        status = run_result.get("status")
        is_type_error = bool(run_result.get("is_type_error", False))
        return status in {"fail", "error", "timeout"} and not is_type_error

    def _supports_refine_notes(self, test_agent: TestGenerationAgent) -> bool:
        sig = inspect.signature(test_agent.generate_tests)
        return "refine_notes" in sig.parameters

    def _augment_call_chain(self, call_chain_text: str, refine_notes: list[str]) -> str:
        if not refine_notes:
            return call_chain_text
        notes = "\n".join(f"- {note}" for note in refine_notes)
        return (
            f"{call_chain_text}\n\n"
            "Refinement notes from previous false positives:\n"
            f"{notes}"
        )

    def _select_best_attempt(
        self,
        *,
        current: dict[str, Any] | None,
        candidate: dict[str, Any],
    ) -> dict[str, Any]:
        if current is None:
            return candidate

        current_score = self._attempt_score(current)
        candidate_score = self._attempt_score(candidate)
        if candidate_score > current_score:
            return candidate
        return current

    def _attempt_score(self, attempt: dict[str, Any]) -> float:
        run_result = attempt.get("run_result") or {}
        is_type_error = 1.0 if run_result.get("is_type_error", False) else 0.0
        meta = attempt.get("meta") or {}
        confidence = float(meta.get("confidence", 0.0))
        is_true_positive = 1.0 if meta.get("is_true_positive", False) else 0.0
        return (is_true_positive * 10.0) + (is_type_error * 2.0) + confidence

    def _log_event(self, event: dict[str, Any]) -> None:
        if self.logger is None:
            return
        self.logger.log(event)


def _write_file(path: str | Path, text: str) -> None:
    path_obj = Path(path)
    path_obj.parent.mkdir(parents=True, exist_ok=True)
    path_obj.write_text(text, encoding="utf-8")


def _write_json(path: str | Path, obj: Any) -> None:
    path_obj = Path(path)
    path_obj.parent.mkdir(parents=True, exist_ok=True)
    path_obj.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for item in items:
        normalized = item.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        deduped.append(normalized)
    return deduped


# Usage example:
#
# import json
# from rted.pipeline.rted_pipeline import RTEDPipeline
#
# config = json.loads(Path("config.json").read_text(encoding="utf-8"))
# pipeline = RTEDPipeline()
# result = pipeline.run(config)
# print(json.dumps(result, indent=2))
