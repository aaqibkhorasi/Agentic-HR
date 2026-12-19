"""The nightly nudge state machine definition: paths that only fail at run time."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFINITION = Path(__file__).resolve().parents[2] / "workflows" / "nudges" / "definition.asl.json"


def _load() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(DEFINITION.read_text())
    return data


def test_map_item_context_is_read_only_in_the_item_selector() -> None:
    machine = _load()
    each = machine["States"]["ForEachTenant"]
    assert each["MaxConcurrency"] == 1
    assert each["ItemSelector"] == {"tenant_id.$": "$$.Map.Item.Value"}
    assert "Map.Item" not in json.dumps(each["ItemProcessor"])


def test_failed_tenant_is_recorded_with_its_id_and_the_map_goes_on() -> None:
    states = _load()["States"]["ForEachTenant"]["ItemProcessor"]["States"]
    task, record = states["RunNudges"], states["RecordError"]
    assert task["Parameters"]["Payload"] == {"tenant_id.$": "$.tenant_id"}
    catch = task["Catch"][0]
    assert catch["ErrorEquals"] == ["States.ALL"]
    assert catch["ResultPath"] == "$.error"
    assert catch["Next"] == "RecordError"
    assert record["Parameters"]["tenant_id.$"] == "$.tenant_id"
    assert record["Parameters"]["error.$"] == "$.error"
    assert record["End"] is True
