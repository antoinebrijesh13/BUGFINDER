import json
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from execution.runner import PytestRunner


def main() -> None:
    runner = PytestRunner(
        project_root=".",
        pytest_cmd="uv run python -m pytest",
        timeout_sec=30,
    )

    test_code = """
def test_type_error():
    x = 1 + "a"
"""

    result = runner.run_test_code(test_code, "test_demo.py")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
