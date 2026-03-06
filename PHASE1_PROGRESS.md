# RTED + TypeBugs Phase 1 Progress (requests-4723)

## Scope
Phase 1 goal was to run RTED end-to-end on one TypeBugs bug (`requests-4723`) and validate the accepted generated test on both buggy and fixed repositories.

## Repository Layout and Bench Setup

### Benchmark reconstruction tooling added
- `/home/brijesh13/BUGFINDER/bug_reproducer.py`
- `/home/brijesh13/BUGFINDER/reproduce_all.py`

### Output layout finalized (per case)
For case `requests-4723`:
- `/home/brijesh13/BUGFINDER/BUGS/requests-4723/fixed`
- `/home/brijesh13/BUGFINDER/BUGS/requests-4723/buggy`

### Reconstruction behavior
- checkout `fixed_pr_id` in both repos
- reconstruct buggy by overlaying benchmark `code_files` from candidate historical commits
- run reproducer command and accept first candidate that reproduces failure

## Key fixes made during setup

1. Interpreter mismatch handling
- Added `py_version` major.minor validation in `bug_reproducer.py`.
- `reproduce_all.py` now auto-selects interpreter from `~/.pyenv/versions` per case.

2. `.venv` deletion during git clean
- Fixed reconstruction reset logic to preserve `.venv`:
  - `git clean -fd -e .venv`

3. Environment false positives
- Added environment failure guard so missing setup (e.g., missing pytest) does not get treated as a valid buggy reconstruction signal.

4. Python 3.5 compatibility bug in our own script
- Replaced f-string usage in interpreter probing with `.format(...)` to support Python 3.5.

5. Reproducer command quality
- `reproduce_all.py` now prefers `test.sh` test commands over broad file-level defaults.

## Phase 1 RTED experiment implementation

### New file
- `/home/brijesh13/BUGFINDER/RTED/rted/experiments/run_requests4723_phase1.py`

### Hardcoded inputs (Phase 1)
- `BUGGY_PROJECT_ROOT = /home/brijesh13/BUGFINDER/BUGS/requests-4723/buggy`
- `FIXED_PROJECT_ROOT = /home/brijesh13/BUGFINDER/BUGS/requests-4723/fixed`
- `PYTHON_EXE = $HOME/.pyenv/versions/requests-4723-py3615/bin/python`
- Entry function: `requests.utils.should_bypass_proxies`
- Target file/line: `requests/utils.py:709`

### Manual context extraction
- imports
- `is_ipv4_address`
- `should_bypass_proxies`
- bug-line window (`+/-100` lines around line `709`)

### RTED loop
- max attempts: `20`
- generate test -> run pytest in buggy repo
- if invalid failure reason: self-debug once and retry

### Acceptance rule
Accept only if:
- exception type is `TypeError`
- traceback contains `requests/utils.py`

### Fixed validation rule
Run same accepted test on fixed repo and expect:
- pass, or
- no `TypeError`

## Important model-behavior fix for acceptance
Initial generations repeatedly used `pytest.raises(...)`, which made tests pass and prevented acceptance under our uncaught-error rule.

Applied fix in `run_requests4723_phase1.py`:
- strong prompt constraints to force uncaught exception path
- explicit known trigger path:
  - `should_bypass_proxies('file:///some/path/on/disk', None)`
- discard generated tests that catch/assert exceptions (`pytest.raises`, `try/except`, etc.)

## Successful Phase 1 outcome
A successful run was completed.

### Observed result
- accepted candidate found at attempt 4
- buggy repo:
  - uncaught `TypeError`
  - traceback includes `requests/utils.py`
  - message includes: `inet_aton() argument 1 must be str, not None`
- fixed repo:
  - test passed (`1 passed`)

## Artifacts saved
Directory:
- `/home/brijesh13/BUGFINDER/RTED/experiments/results/requests4723/`

Files:
- `accepted_test.py`
- `buggy_result.json`
- `fixed_result.json`
- `attempt_logs.json`
- `llm_events.json`

## Commands to rerun

### Re-run Phase 1 generation
```bash
cd /home/brijesh13/BUGFINDER/RTED
/home/brijesh13/BUGFINDER/RTED/.venv/bin/python -m rted.experiments.run_requests4723_phase1
```

### Manual validation of accepted test (no copy)
```bash
cd /home/brijesh13/BUGFINDER/BUGS/requests-4723/buggy
/home/brijesh13/.pyenv/versions/requests-4723-py3615/bin/python -m pytest \
  /home/brijesh13/BUGFINDER/RTED/experiments/results/requests4723/accepted_test.py -q

cd /home/brijesh13/BUGFINDER/BUGS/requests-4723/fixed
/home/brijesh13/.pyenv/versions/requests-4723-py3615/bin/python -m pytest \
  /home/brijesh13/BUGFINDER/RTED/experiments/results/requests4723/accepted_test.py -q
```

## Current status
Phase 1 for `requests-4723` is complete and reproducible.
