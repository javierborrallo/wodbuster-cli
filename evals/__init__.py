"""Evaluation suite for terminal agents driving wodbuster-cli against the local stub server."""

from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
