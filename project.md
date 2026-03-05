You are helping implement a research prototype of RTED (Reflective Unit Test Generation for Type Error Detection) in Python.

RTED is an LLM-based unit test generation framework that detects Python type errors by:

extracting invocation chains

inferring type constraints

generating unit tests with an LLM

executing tests

reflecting on failures to suppress false positives

RTED combines type constraint analysis with reflective validation to guide test generation and reduce false positives.

The goal of this project is to reimplement RTED and integrate it with the PySTAAR framework.

Current project status

The project already has:

1. Execution harness (completed)

We built a test runner that:

writes generated pytest tests

runs them with pytest

captures:

stdout

stderr

traceback

exception type

execution duration

Example result object:

{
  "status": "fail",
  "exit_code": 1,
  "exception_type": "TypeError",
  "is_type_error": true,
  "traceback": "...",
  "stdout": "...",
  "stderr": "",
  "duration_sec": 0.55,
  "test_file": "/path/to/generated/test.py"
}

This runner will be used by the RTED pipeline.

Overall RTED architecture

The project will have the following modules:

rted/
  agents/
      llm_client.py
      test_generation_agent.py
      self_debug_agent.py
      reflection_agents.py

  analysis/
      call_graph.py
      constraint_inference.py

  execution/
      runner.py

  models/
      schemas.py

  pipeline/
      rted_pipeline.py

  logging/
      event_log.py

Pipeline flow:

extract call chain
      ↓
infer type constraints
      ↓
generate tests (LLM)
      ↓
execute tests
      ↓
if TypeError → reflection agents
else → self-debug agent