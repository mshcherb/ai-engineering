"""Import hygiene: the agent (and the API, once it exists) must import without fastembed.

fastembed is a heavy optional dependency of the HW2 indexer (`rag/index.py`); the agent runtime
must not need it. The check runs in a fresh interpreter so already-imported modules of the test
session cannot mask the problem.
"""
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_SCRIPT = textwrap.dedent(
    """
    import importlib
    import importlib.util
    import sys

    sys.modules["fastembed"] = None  # any `import fastembed` now raises ImportError

    modules = ["tests.conftest", "agent.llm", "agent.loop", "agent.tools", "agent.search_tool"]
    if importlib.util.find_spec("api") is not None:
        modules.append("api.app")
    for name in modules:
        importlib.import_module(name)
    """
)


def test_agent_imports_without_fastembed():
    proc = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"import failed without fastembed:\n{proc.stderr}"
