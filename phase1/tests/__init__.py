"""Phase 1 tests.

Run from repo root:
    python -m unittest discover -s phase1/tests -t . -v
or from phase1/:
    python -m unittest discover -s tests -t . -v
"""

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
