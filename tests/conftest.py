import sys
from pathlib import Path

# Make shared/python importable no matter where pytest is invoked from.
ROOT = Path(__file__).resolve().parent.parent
SHARED_PY = ROOT / "shared" / "python"
if str(SHARED_PY) not in sys.path:
    sys.path.insert(0, str(SHARED_PY))
