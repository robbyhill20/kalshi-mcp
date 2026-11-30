import json
import sqlite3

from src.database import Database


def _audit_bytes(db):
    with db.connection() as c:
        row = c.execute("SELECT coalesce(sum(length(record)), 0) FROM audit").fetchone()
    return row[0]


def _events(db):
    with db.connection() as c:
        return [json.loads(row[0]) for row in c.execute("SELECT record FROM audit ORDER BY id")]


async def test_read_tools_do_not_grow_the_audit_table(rig):
    async def markets(**_params):
        return {"markets": [{"ticker": "TEST-MARKET", "blob": "x" * 200_000}], "cursor": ""}

    rig.client.markets = markets
    before = _audit_bytes(rig.db)
    first = await rig.tools.call("kalshi_get_markets", {}, ["read"])
    second = await rig.tools.call("kalshi_get_balance", {}, ["read"])
    assert len(first["markets"][0]["blob"]) == 200_000
    assert second["balance"] == 100000
    assert _audit_bytes(rig.db) == before
    assert not any(row["event"] in {"tool_call", "tool_result"} for row in _events(rig.db))


async def test_read_result_survives_when_audit_write_is_full(rig, monkeypatch):
    def full(*_args, **_kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(Database, "audit", full)
    balance = await rig.tools.call("kalshi_get_balance", {}, ["read"])
    denied = await rig.tools.call("kalshi_get_market", {}, [])
    invalid = await rig.tools.call("kalshi_get_market", {"ticker": "not a ticker"}, ["read"])
    assert balance["balance"] == 100000
    assert denied["reason"] == "director_permission_required"
    assert invalid["reason"] == "invalid_arguments"


async def test_order_and_owner_audit_rows_stay(rig):
    result = await rig.place()
    assert result["status"] == "simulated" and result["submitted"] is False
    rig.db.halt(True)
    events = _events(rig.db)
    names = [row["event"] for row in events]
    for event in ("owner_approval", "tool_call", "market_snapshot", "account_snapshot",
                  "preflight_snapshot", "execution_result", "tool_result", "owner_kill_switch"):
        assert event in names
    call = next(row for row in events if row["event"] == "tool_call")
    assert call["calling_tool"] == "kalshi_place_order"
    assert call["inputs"]["ticker"] == "TEST-MARKET"
    halt = next(row for row in events if row["event"] == "owner_kill_switch")
    assert halt["halted"] is True
