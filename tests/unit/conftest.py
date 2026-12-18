"""Settings every unit test shares: the data-role env vars, and an empty credential cache."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from tools.shared import tenant_data


@pytest.fixture(autouse=True)
def _tenant_data_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("DATA_ROLE_ARN", "arn:aws:iam::123456789012:role/hr-data-test")
    monkeypatch.setenv("TABLE_ARN", "arn:aws:dynamodb:us-east-1:123456789012:table/hr-agent")
    tenant_data.clear_cache()
    yield
    tenant_data.clear_cache()
