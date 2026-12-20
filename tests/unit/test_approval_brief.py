"""brief: the manager briefing step, with a stubbed model client."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest
from boto3.dynamodb.conditions import Key

from tests.unit.request_helpers import AVA, LIAM, NOW, audit_items, requests_of, table
from tests.unit.request_helpers import submit_confirmed as submit
from workflows.approval import brief as brief_module
from workflows.approval.brief import brief

__all__ = ["table"]

WEEK = {"start": "2027-04-05", "end": "2027-04-09", "leave_type": "VACATION"}
MODEL = "test-model"
GOOD = "Five business days are requested."


class FakeBedrock:
    def __init__(self, text: str = GOOD, error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return {
            "output": {"message": {"role": "assistant", "content": [{"text": self.text}]}},
            "usage": {"inputTokens": 120, "outputTokens": 30},
        }


def pending(table: Any, args: dict[str, Any] | None = None) -> dict[str, Any]:
    submit(LIAM, args or WEEK, table, NOW)
    return requests_of(table, LIAM)[0]


def event(item: dict[str, Any]) -> dict[str, Any]:
    return {"pk": item["PK"], "sk": item["SK"]}


def stored(table: Any, item: dict[str, Any]) -> dict[str, Any]:
    return dict(
        table.get_item(Key={"PK": item["PK"], "SK": item["SK"]}, ConsistentRead=True)["Item"]
    )


def briefs(table: Any) -> list[dict[str, Any]]:
    return [i for i in audit_items(table) if i["tool"] == "brief"]


def usage_items(table: Any) -> list[dict[str, Any]]:
    return [i for i in table.scan()["Items"] if "#USAGE#" in str(i["PK"])]


def test_happy_path_stores_facts_flags_and_summary(table: Any) -> None:
    item = pending(table)
    model = FakeBedrock()

    result = brief(table, model, event(item), NOW, MODEL)

    assert result == {
        "briefed": True,
        "request_id": item["request_id"],
        "summary_status": "ok",
    }
    b = stored(table, item)["briefing"]
    assert b["summary"] == GOOD
    assert b["summary_status"] == "ok"
    assert b["model_id"] == MODEL
    assert b["created_at"] == NOW.isoformat(timespec="milliseconds")
    assert b["facts"]["request"]["hours"] == "40.00"
    assert b["facts"]["team_overlap"]["team_size"] >= 1
    assert isinstance(b["flags"], list)
    assert len(model.calls) == 1
    call = model.calls[0]
    assert call["modelId"] == MODEL
    assert call["inferenceConfig"] == {"maxTokens": 200, "temperature": 0}
    sent = call["messages"][0]["content"][0]["text"]
    assert "2027-04" not in sent
    usage = usage_items(table)
    assert len(usage) == 1
    assert (int(usage[0]["input_tokens"]), int(usage[0]["output_tokens"])) == (120, 30)
    assert len(briefs(table)) == 1
    assert briefs(table)[0]["expires_at"] == int((NOW + timedelta(days=730)).timestamp())


def test_protected_sick_has_no_model_call_and_only_a_label(table: Any) -> None:
    item = pending(table, {**WEEK, "leave_type": "SICK"})
    model = FakeBedrock()

    result = brief(table, model, event(item), NOW, MODEL)

    assert result["summary_status"] == "protected"
    assert model.calls == []
    b = stored(table, item)["briefing"]
    assert b == {
        "label": "approve per policy",
        "summary_status": "protected",
        "created_at": NOW.isoformat(timespec="milliseconds"),
    }
    assert usage_items(table) == []
    audit = briefs(table)[0]["result"]
    assert audit["protected"] is True
    assert audit["flags"] == []


def test_model_error_keeps_the_facts(table: Any) -> None:
    item = pending(table)

    result = brief(table, FakeBedrock(error=TimeoutError("slow")), event(item), NOW, MODEL)

    assert result["briefed"] is True
    b = stored(table, item)["briefing"]
    assert b["summary_status"] == "error"
    assert "summary" not in b
    assert b["facts"]["request"]["hours"] == "40.00"


def test_recommendation_in_the_reply_is_rejected(table: Any) -> None:
    item = pending(table)

    brief(table, FakeBedrock("The manager should approve this."), event(item), NOW, MODEL)

    b = stored(table, item)["briefing"]
    assert b["summary_status"] == "rejected"
    assert "summary" not in b
    assert "facts" in b
    assert len(usage_items(table)) == 1


def test_over_budget_skips_the_model(table: Any) -> None:
    item = pending(table)
    table.put_item(Item={"PK": "TENANT#acme", "SK": "BUDGET", "daily_tokens": 100})
    table.put_item(
        Item={
            "PK": f"TENANT#acme#USAGE#{NOW:%Y-%m}",
            "SK": f"DAY#{NOW:%d}",
            "input_tokens": 100,
            "output_tokens": 0,
        }
    )
    model = FakeBedrock()

    result = brief(table, model, event(item), NOW, MODEL)

    assert result["summary_status"] == "skipped"
    assert model.calls == []
    assert "summary" not in stored(table, item)["briefing"]


def test_request_no_longer_pending_is_not_written_or_audited(table: Any) -> None:
    item = pending(table)
    table.update_item(
        Key={"PK": item["PK"], "SK": item["SK"]},
        UpdateExpression="SET #s = :c",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":c": "CANCELLED"},
    )
    before = len(briefs(table))

    assert brief(table, FakeBedrock(), event(item), NOW, MODEL) == {"briefed": False}
    assert "briefing" not in stored(table, item)
    assert len(briefs(table)) == before


def test_status_change_during_the_model_call_writes_nothing(table: Any) -> None:
    item = pending(table)

    class Cancelling(FakeBedrock):
        def converse(self, **kwargs: Any) -> dict[str, Any]:
            table.update_item(
                Key={"PK": item["PK"], "SK": item["SK"]},
                UpdateExpression="SET #s = :c",
                ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":c": "CANCELLED"},
            )
            return super().converse(**kwargs)

    assert brief(table, Cancelling(), event(item), NOW, MODEL) == {"briefed": False}
    assert "briefing" not in stored(table, item)
    assert briefs(table) == []


def test_already_briefed_request_makes_no_model_call_and_changes_nothing(table: Any) -> None:
    item = pending(table)
    assert brief(table, FakeBedrock(), event(item), NOW, MODEL)["briefed"] is True
    first = stored(table, item)["briefing"]
    audits, usage = len(briefs(table)), usage_items(table)
    model = FakeBedrock("Different text.")

    assert brief(table, model, event(item), NOW, MODEL) == {"briefed": False}

    assert model.calls == []
    assert stored(table, item)["briefing"] == first
    assert len(briefs(table)) == audits
    assert usage_items(table) == usage


def test_briefing_written_during_the_model_call_is_not_overwritten_or_audited(table: Any) -> None:
    item = pending(table)
    other = {"label": None, "summary_status": "error"}

    class Racing(FakeBedrock):
        def converse(self, **kwargs: Any) -> dict[str, Any]:
            table.update_item(
                Key={"PK": item["PK"], "SK": item["SK"]},
                UpdateExpression="SET briefing = :b",
                ExpressionAttributeValues={":b": other},
            )
            return super().converse(**kwargs)

    assert brief(table, Racing(), event(item), NOW, MODEL) == {"briefed": False}
    assert stored(table, item)["briefing"] == other
    assert briefs(table) == []


def test_keys_come_only_from_pk_and_sk(table: Any) -> None:
    item = pending(table)
    forged = {**event(item), "tenant_id": "globex", "employee_id": "e999", "extra": "x"}

    brief(table, FakeBedrock(), forged, NOW, MODEL)

    assert "briefing" in stored(table, item)
    assert {i["PK"].split("#")[1] for i in briefs(table)} == {"acme"}
    for bad in ({"pk": "EMP#e005", "sk": item["SK"]}, {"pk": item["PK"]}, {}):
        with pytest.raises(ValueError):
            brief(table, FakeBedrock(), bad, NOW, MODEL)


def test_another_tenants_data_is_never_read(table: Any) -> None:
    """A second tenant with the same ids and a peer on leave must not change acme's counts."""
    base = pending(table)
    brief(table, FakeBedrock(), event(base), NOW, MODEL)
    before = stored(table, base)["briefing"]["facts"]["team_overlap"]

    table.put_item(Item={"PK": "TENANT#globex", "SK": "META", "policy": {}, "team_events": []})
    for emp, manager in (("e005", "e004"), ("e006", "e004")):
        table.put_item(
            Item={
                "PK": "TENANT#globex",
                "SK": f"EMP#{emp}",
                "manager_id": manager,
                "department": "Engineering",
            }
        )
    table.put_item(
        Item={
            "PK": "TENANT#globex#EMP#e006",
            "SK": "REQ#2027-04-05#r_x",
            "status": "APPROVED",
            "start": "2027-04-05",
            "end": "2027-04-09",
        }
    )
    brief(table, FakeBedrock(), event(base), NOW, MODEL)

    assert stored(table, base)["briefing"]["facts"]["team_overlap"] == before
    assert [
        i
        for i in table.query(
            KeyConditionExpression=Key("PK").eq("TENANT#globex#EMP#e006")
            & Key("SK").begins_with("REQ#")
        )["Items"]
    ][0]["status"] == "APPROVED"
    assert all("briefing" not in i for i in table.scan()["Items"] if "globex" in str(i["PK"]))


def test_peer_leave_is_counted_without_names(table: Any) -> None:
    submit(AVA, WEEK, table, NOW)
    item = pending(table)

    brief(table, FakeBedrock(), event(item), NOW, MODEL)

    overlap = stored(table, item)["briefing"]["facts"]["team_overlap"]
    assert overlap["peers_off_max"] == 1
    assert overlap["days_with_peers_off"] == 5
    assert "e006" not in json.dumps(stored(table, item)["briefing"], default=str)


def test_audit_has_no_names_and_no_summary_text(table: Any) -> None:
    item = pending(table)
    brief(table, FakeBedrock(), event(item), NOW, MODEL)

    record = briefs(table)[0]
    assert record["actor_id"] == "workflow"
    assert record["role"] == "system"
    text = json.dumps(record, default=str)
    assert GOOD not in text
    assert "summary" not in record["result"]
    employee = table.get_item(Key={"PK": "TENANT#acme", "SK": "EMP#e005"})["Item"]
    assert str(employee["name"]) not in text
    assert set(record["result"]) <= {
        "leave_type",
        "protected",
        "flags",
        "summary_status",
        "peers_off_max",
        "days_with_peers_off",
        "team_size",
        "events",
    }


def test_balance_after_is_the_stored_available_hours(table: Any) -> None:
    # Submit already moved this request's hours from available to pending.
    item = pending(table)
    bal = table.get_item(Key={"PK": item["PK"], "SK": "BAL#VACATION"}, ConsistentRead=True)["Item"]
    assert int(bal["hours_pending"]) == 4000

    brief(table, FakeBedrock(), event(item), NOW, MODEL)

    after = stored(table, item)["briefing"]["facts"]["balance_after"]
    assert after == f"{int(bal['hours_available']) / 100:.2f}"


def test_another_pending_request_is_counted_once_in_the_balance_after(table: Any) -> None:
    other = {"start": "2027-05-03", "end": "2027-05-07", "leave_type": "VACATION"}
    first = submit(LIAM, other, table, NOW)
    second = submit(LIAM, WEEK, table, NOW)
    assert first["status"] == "PENDING" and second["status"] == "PENDING"
    key = {"PK": f"TENANT#acme#EMP#{LIAM.employee_id}", "SK": "BAL#VACATION"}
    bal = table.get_item(Key=key, ConsistentRead=True)["Item"]
    assert int(bal["hours_pending"]) == 8000  # two requests of 40 hours
    item = next(i for i in requests_of(table, LIAM) if i["request_id"] == second["request_id"])

    brief(table, FakeBedrock(), event(item), NOW, MODEL)

    # Both requests are already out of hours_available: nothing more to subtract.
    after = stored(table, item)["briefing"]["facts"]["balance_after"]
    assert after == f"{int(bal['hours_available']) / 100:.2f}"
    # Written out: balance before either request (available + pending), less the other
    # pending request, less this one.
    gross = int(bal["hours_available"]) + int(bal["hours_pending"])
    assert after == f"{(gross - 4000 - 4000) / 100:.2f}"


def test_the_model_is_sent_labeled_facts_and_no_dates_or_names(table: Any) -> None:
    item = pending(table)
    model = FakeBedrock()

    brief(table, model, event(item), NOW, MODEL)

    sent = json.loads(model.calls[0]["messages"][0]["content"][0]["text"])
    assert sent["facts"][0] == "Requested: 5 business days (40.00 hours)"
    assert any(line.startswith("Balance after this request: ") for line in sent["facts"])
    assert any(line.startswith("Peers off on the busiest day: ") for line in sent["facts"])
    text = json.dumps(sent)
    assert "2027" not in text and "Liam" not in text


def test_the_system_prompt_states_the_length_limit_from_the_validator(table: Any) -> None:
    from rules.briefing import MAX_SUMMARY_CHARS

    item = pending(table)
    model = FakeBedrock()

    brief(table, model, event(item), NOW, MODEL)

    system = model.calls[0]["system"][0]["text"]
    assert f"under {MAX_SUMMARY_CHARS} characters" in system
    assert "one or two sentences" in system
    assert "no flags" in system
    assert "booked leave" in system


def test_no_floats_are_stored(table: Any) -> None:
    item = pending(table)
    brief(table, FakeBedrock(), event(item), NOW, MODEL)

    def walk(value: Any) -> None:
        assert not isinstance(value, float)
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        if isinstance(value, list):
            for v in value:
                walk(v)

    walk(stored(table, item)["briefing"])


def test_handler_uses_the_tenant_table_and_env_model(
    table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = pending(table)
    model = FakeBedrock()
    seen: list[tuple[str, str]] = []

    def fake_tenant_table(identity: Any, name: str, *, tool: str = "tool") -> Any:
        seen.append((identity.tenant_id, tool))
        return table

    monkeypatch.setattr(brief_module, "tenant_table", fake_tenant_table)
    monkeypatch.setattr(brief_module, "bedrock_client", lambda: model)
    monkeypatch.setenv("MODEL_ID", "env-model")

    assert brief_module.handler(event(item), None)["briefed"] is True
    assert seen == [("acme", "brief")]
    assert model.calls[0]["modelId"] == "env-model"


def test_client_config_keeps_the_step_under_its_timeout() -> None:
    config = brief_module.BEDROCK_CONFIG
    assert config.read_timeout == 8
    assert config.connect_timeout == 3
    assert config.retries == {"mode": "standard", "total_max_attempts": 2}


def test_bedrock_client_is_built_once(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[Any] = []
    monkeypatch.setattr(brief_module, "_client", None)
    monkeypatch.setattr(
        brief_module.boto3, "client", lambda *a, **k: built.append((a, k)) or object()
    )

    assert brief_module.bedrock_client() is brief_module.bedrock_client()
    assert len(built) == 1
    assert built[0][1]["config"] is brief_module.BEDROCK_CONFIG
    monkeypatch.setattr(brief_module, "_client", None)


def test_malformed_reply_still_counts_tokens_and_is_an_error(table: Any) -> None:
    item = pending(table)

    class Malformed(FakeBedrock):
        def converse(self, **kwargs: Any) -> dict[str, Any]:
            return {"output": {}, "usage": {"inputTokens": 77, "outputTokens": 5}}

    brief(table, Malformed(), event(item), NOW, MODEL)

    assert stored(table, item)["briefing"]["summary_status"] == "error"
    usage = usage_items(table)
    assert (int(usage[0]["input_tokens"]), int(usage[0]["output_tokens"])) == (77, 5)


def test_event_names_never_reach_the_prompt(table: Any) -> None:
    item = pending(table)
    table.update_item(
        Key={"PK": "TENANT#acme", "SK": "META"},
        UpdateExpression="SET team_events = :e",
        ExpressionAttributeValues={
            ":e": [
                {
                    "name": "Quarterly Offsite Zebra",
                    "start": "2027-04-06",
                    "end": "2027-04-07",
                    "departments": [],
                }
            ]
        },
    )
    model = FakeBedrock()

    brief(table, model, event(item), NOW, MODEL)

    b = stored(table, item)["briefing"]
    assert "Zebra" in json.dumps(b["facts"]["team_events"])
    assert "TEAM_EVENT" in [f["code"] for f in b["flags"]]
    assert "Zebra" not in json.dumps(model.calls[0], default=str)


def test_whitespace_and_newlines_in_the_summary_become_single_spaces(table: Any) -> None:
    item = pending(table)
    messy = "  " + GOOD.replace(" ", " \n\t ", 1) + "\n"

    brief(table, FakeBedrock(text=messy), event(item), NOW, MODEL)

    b = stored(table, item)["briefing"]
    assert b["summary_status"] == "ok"
    assert b["summary"] == " ".join(GOOD.split())
    assert "\n" not in b["summary"] and "  " not in b["summary"]
