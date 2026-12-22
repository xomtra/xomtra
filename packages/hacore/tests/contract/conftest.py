"""Contract tests against a real Home Assistant in a container.

Enabled by ``XOMTRA_CONTRACT_HA_URL`` (a fresh, not yet onboarded instance started with
the configuration in ``ha-config/``). See the ``contract`` job in
.github/workflows/ci.yml for how CI runs them.
"""

import json
import os
from pathlib import Path

import pytest

from xomtra_testing.onboarding import OnboardedTokens, onboard

HA_URL = os.environ.get("XOMTRA_CONTRACT_HA_URL", "").rstrip("/")
# Onboarding works only once per instance; keep tokens for repeated local runs.
TOKEN_CACHE = os.environ.get("XOMTRA_CONTRACT_TOKEN_CACHE")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    # pytest passes the items of the whole run, not only of this directory. Only the path
    # decides: the word "contract" in the name of a test elsewhere must not skip it.
    here = Path(__file__).resolve().parent
    for item in items:
        if here in item.path.resolve().parents:
            item.add_marker(pytest.mark.contract)
            if not HA_URL:
                item.add_marker(pytest.mark.skip(reason="XOMTRA_CONTRACT_HA_URL not set"))


@pytest.fixture(scope="session")
def ha_url() -> str:
    return HA_URL


@pytest.fixture(scope="session")
def tokens() -> OnboardedTokens:
    if TOKEN_CACHE and Path(TOKEN_CACHE).is_file():
        return OnboardedTokens(**json.loads(Path(TOKEN_CACHE).read_text()))
    result = onboard(HA_URL)
    if TOKEN_CACHE:
        Path(TOKEN_CACHE).write_text(
            json.dumps({"admin_token": result.admin_token, "user_token": result.user_token})
        )
    return result
