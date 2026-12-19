import os
from pathlib import Path

import pytest

from agentlens.adapters.structured import load_samples

EXAMPLES = Path(__file__).parents[1] / "examples" / "reports.json"


def pytest_configure(config):
    # Shared Windows TEMP can contain a pytest directory owned by another account.
    if os.name == "nt" and "PYTEST_DEBUG_TEMPROOT" not in os.environ:
        os.environ["PYTEST_DEBUG_TEMPROOT"] = str(config.cache.mkdir("tmp"))


@pytest.fixture
def samples():
    return {sample.sample_id: sample for sample in load_samples(EXAMPLES)}
