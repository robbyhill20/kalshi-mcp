import json
import os
import sqlite3
import subprocess
import textwrap
from datetime import datetime, timezone

import httpx
from starlette.testclient import TestClient

from src.audit_recovery import recover_read_audit
from src.database import Database
from src.kalshi_client import KalshiClient
from src.server import create_app

from .conftest import Exchange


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
    monkeypatch.setattr("src.tools.audit_event", full)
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


def _dump(path):
    conn = sqlite3.connect(path)
    try:
        tables = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {table: conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in tables}
    finally:
        conn.close()


def _seed(path):
    db = Database(path, "production")
    with db.connection() as c:
        c.execute("UPDATE controls SET halted=1 WHERE id=1")
        c.execute("INSERT INTO approvals VALUES ('ap-1', '{\"keep\":true}', 4102444800)")
        c.execute("INSERT INTO requests(request_id, approval_id, kind, payload, hash, status, created, desk) "
                  "VALUES ('req-1', 'ap-1', 'place', '{\"keep\":true}', 'hash', 'rejected', 1, 'sports')")
        c.execute("INSERT INTO placement_gate VALUES (1, 'req-1')")
        c.execute("INSERT INTO order_states VALUES ('ord-1', '{\"status\":\"resting\"}', 10)")
        c.execute("INSERT INTO oauth VALUES ('refresh', 'client', '{\"token\":\"kept\"}', 4102444800)")
        c.execute("INSERT INTO audit(record) VALUES (?)", (json.dumps({
            "timestamp": "2020-01-01T00:00:00+00:00", "event": "owner_approval", "approval_id": "ap-1",
        }),))
        c.execute("INSERT INTO audit(record) VALUES (?)", (json.dumps({
            "timestamp": "2020-01-01T00:00:00+00:00", "event": "tool_result",
            "calling_tool": "kalshi_place_order", "result": {"status": "simulated"},
        }),))
        c.execute("INSERT INTO audit(record) VALUES (?)", (json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(), "event": "tool_result",
            "calling_tool": "kalshi_get_markets", "result": {"blob": "x" * 1_100_000},
        }),))
    return db


def test_compaction_preserves_correctness_rows(settings, monkeypatch):
    path = settings.database_path
    _seed(path)
    monkeypatch.setattr("src.audit_recovery._free_bytes", lambda _path: 0)
    before = _dump(path)
    recover_read_audit(path)
    after = _dump(path)
    for table in ("requests", "approvals", "order_states", "placement_gate", "controls", "oauth", "metadata"):
        assert after[table] == before[table]
    kept = [json.loads(row[1]) for row in after["audit"]]
    assert {row["event"] for row in kept} == {"owner_approval", "tool_result"}
    assert kept[1]["calling_tool"] == "kalshi_place_order"
    assert all(row.get("calling_tool") != "kalshi_get_markets" for row in kept)
    assert not path.with_name(path.name + ".recovering").exists()
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    again = _dump(path)
    recover_read_audit(path)
    assert _dump(path) == again


def test_compaction_keeps_a_row_that_exists_only_in_the_wal(settings):
    path = settings.database_path
    _seed(path)
    fat = json.dumps({"timestamp": "2026-11-30T00:00:00+00:00", "event": "tool_call",
                      "calling_tool": "kalshi_get_balance", "inputs": {"blob": "y" * 1_100_000}})
    blob = path.with_name("fat.json")
    blob.write_text(fat)
    subprocess.check_call(["python3", "-c", textwrap.dedent("""
        import os, sqlite3, sys
        conn = sqlite3.connect(sys.argv[1])
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO requests(request_id, approval_id, kind, payload, hash, status, created, desk) "
                     "VALUES ('from-wal', NULL, 'cancel', '{\\"from\\":\\"wal\\"}', 'h', 'rejected', 2, 'sports')")
        conn.execute("INSERT INTO audit(record) VALUES (?)", (open(sys.argv[2]).read(),))
        conn.commit()
        os._exit(0)
    """), str(path), str(blob)])
    assert os.path.exists(str(path) + "-wal")
    recover_read_audit(path)
    conn = sqlite3.connect(path)
    try:
        ids = {row[0] for row in conn.execute("SELECT request_id FROM requests")}
        assert ids == {"req-1", "from-wal"}
        payload = conn.execute("SELECT payload FROM requests WHERE request_id='from-wal'").fetchone()[0]
        assert payload == '{"from":"wal"}'
        tools = [json.loads(row[0]).get("calling_tool") for row in conn.execute("SELECT record FROM audit")]
        assert "kalshi_get_balance" not in tools
        assert "kalshi_place_order" in tools
        assert conn.execute("SELECT halted FROM controls").fetchone()[0] == 1
    finally:
        conn.close()


def test_recovery_failure_does_not_replace_the_database(settings, monkeypatch):
    path = settings.database_path
    _seed(path)
    before = _dump(path)

    def explode(*_args, **_kwargs):
        raise RuntimeError("install failed")

    monkeypatch.setattr("src.audit_recovery._install_compact", explode)
    recover_read_audit(path)
    assert _dump(path) == before


def test_recovery_leaves_a_non_database_file_untouched(tmp_path):
    path = tmp_path / "not-a.sqlite3"
    path.write_bytes(b"not a database")
    before = path.read_bytes()
    recover_read_audit(path)
    assert path.read_bytes() == before


def test_startup_prunes_old_read_audit_and_keeps_order_rows(settings):
    path = settings.database_path
    db = Database(path, settings.kalshi_env)
    with db.connection() as c:
        c.execute("INSERT INTO audit(record) VALUES (?)", (json.dumps({
            "timestamp": "2020-01-01T00:00:00+00:00", "event": "tool_result",
            "calling_tool": "kalshi_get_markets", "result": {"old": True},
        }),))
        c.execute("INSERT INTO audit(record) VALUES (?)", (json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(), "event": "tool_error",
            "calling_tool": "kalshi_get_orderbook", "reason": "recent",
        }),))
        c.execute("INSERT INTO audit(record) VALUES (?)", (json.dumps({
            "timestamp": "2020-01-01T00:00:00+00:00", "event": "owner_kill_switch", "halted": True,
        }),))
        c.execute("INSERT INTO audit(record) VALUES (?)", (json.dumps({
            "timestamp": "2020-01-01T00:00:00+00:00", "event": "tool_result",
            "calling_tool": "kalshi_cancel_order", "result": {"status": "simulated"},
        }),))
    Database(path, settings.kalshi_env)
    events = _events(db)
    assert [row["event"] for row in events] == ["tool_error", "owner_kill_switch", "tool_result"]
    assert events[0]["calling_tool"] == "kalshi_get_orderbook"
    assert events[2]["calling_tool"] == "kalshi_cancel_order"


def test_startup_reclaims_a_full_audit_log_and_serves_health(settings):
    path = settings.database_path
    _seed(path)
    client = KalshiClient(settings, httpx.MockTransport(Exchange().handle))
    app = create_app(settings, client)
    with TestClient(app, base_url="http://localhost:8000") as browser:
        health = browser.get("/health").json()
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "kalshi_get_balance", "arguments": {}}}
        called = browser.post("/mcp", json=body, headers={
            "Authorization": "Bearer " + "r" * 48,
            "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"})
    assert called.status_code == 200
    assert called.json()["result"]["structuredContent"]["balance"] == 100000
    assert health["status"] == "ok"
    assert health["dry_run"] is True and health["trading_enabled"] is False
    assert health["halted"] is True and health["require_trade_approval"] is True
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT request_id FROM requests").fetchall() == [("req-1",)]
        assert conn.execute("SELECT value FROM oauth").fetchall() == [('{"token":"kept"}',)]
        tools = [json.loads(row[0]).get("calling_tool") for row in conn.execute("SELECT record FROM audit")]
    finally:
        conn.close()
    assert "kalshi_get_markets" not in tools
    assert "kalshi_place_order" in tools
