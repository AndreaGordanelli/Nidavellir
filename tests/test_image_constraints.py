"""The images install the dependency versions the release gate tested."""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CONTEXTS = ("cyber-range/services/scenario-orchestrator", "cyber-range/services/agent-gateway",
            "cyber-range/webui")


@pytest.mark.parametrize("context", CONTEXTS)
def test_image_installs_the_locked_versions(context):
    lock = (ROOT / "requirements-lock.txt").read_text()
    assert (ROOT / context / "constraints.txt").read_text() == lock, "run `make sync-constraints`"
    dockerfile = (ROOT / context / "Dockerfile").read_text()
    installs = [line for line in dockerfile.splitlines() if "pip install" in line]
    assert installs and all("-c constraints.txt" in line for line in installs)
