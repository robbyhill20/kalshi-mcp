import json
from uuid import uuid4

import httpx
import pytest

from src import combos

LEGS = [{"market_ticker": f"LEG{n}-A", "event_ticker": f"LEG{n}", "side": "yes"} for n in range(3)]
COMBO = "KXMVE-S1-ABC"


class ComboExchange:
    """A small stand-in for Kalshi's combo, quote and account endpoints."""

    def __init__(self, inner):
        self.inner = inner
        self.no_bid = "0.8700"  # buying YES costs 13 cents
        self.contracts = "36.00"
        self.after_accept = "executed"
        self.accept_error = None
        self.sign = 1
        self.quote_status = None
        self.on_accept = None
        self.accepted, self.rfqs, self.deleted, self.markets = [], [], [], []
        self.held = "0"
        self.not_found_reads, self.payload = 0, False

    def market(self, ticker, event):
        return {**self.inner.market, "ticker": ticker, "event_ticker": event,
                "exchange_index": 0, "status": "active"}

    async def handle(self, request):
        path, method = request.url.path.removeprefix("/trade-api/v2"), request.method
        if path.startswith("/markets/"):
            ticker = path.split("/")[2]
            if ticker == COMBO and self.not_found_reads:
                self.not_found_reads -= 1
                return httpx.Response(404, json={"code": "not_found"})
            event = "TEST-EVENT" if ticker == COMBO else ticker.split("-")[0]
            return httpx.Response(200, json={"market": self.market(ticker, event)})
        if path.startswith("/multivariate_event_collections/") and method == "POST":
            self.markets.append(json.loads(request.content))
            body = {"market_ticker": COMBO, "event_ticker": "TEST-EVENT"}
            if self.payload:
                body["market"] = self.market(COMBO, "TEST-EVENT")
            return httpx.Response(200, json=body)
        if path == "/communications/rfqs" and method == "POST":
            self.rfqs.append(json.loads(request.content))
            return httpx.Response(201, json={"id": f"rfq-{len(self.rfqs)}"})
        if path.startswith("/communications/rfqs/") and method == "DELETE":
            self.deleted.append(path.rsplit("/", 1)[1])
            if self.quote_status is None and self.accepted:
                self.quote_status = "cancelled"
            return httpx.Response(204)
        if path == "/communications/quotes":
            rfq = request.url.params["rfq_id"]
            return httpx.Response(200, json={"quotes": [{
                "id": "q-1", "rfq_id": rfq, "status": self.quote_status or "open",
                "no_bid_dollars": self.no_bid, "yes_bid_dollars": "0.1000", "contracts_fp": self.contracts}]})
        if path.endswith("/accept") and method == "PUT":
            self.accepted.append(json.loads(request.content))
            if self.on_accept:
                self.quote_status = self.on_accept
            if self.accept_error:
                if isinstance(self.accept_error, Exception):
                    raise self.accept_error
                return httpx.Response(self.accept_error, json={"code": "expired"})
            self.quote_status = self.after_accept
            if self.after_accept == "executed":
                self.held = str(self.sign * float(self.contracts))
            return httpx.Response(204)
        if path == "/portfolio/positions":
            rows = [{"ticker": COMBO, "position_fp": self.held}] if self.held != "0" else []
            return httpx.Response(200, json={"market_positions": rows, "cursor": ""})
        return await self.inner.handle(request)


@pytest.fixture
def combo(rig, monkeypatch):
    monkeypatch.setattr(combos, "POLL_SECONDS", 0)
    remote = ComboExchange(rig.remote)
    rig.client.http = httpx.AsyncClient(base_url=rig.settings.api_origin, transport=httpx.MockTransport(remote.handle))
    rig.settings.combos_enabled = True
    rig.settings.combo_quote_wait_seconds = 0
    rig.settings.combo_fill_wait_seconds = 0
    rig.live()

    async def buy(**overrides):
        args = {"request_id": str(uuid4()), "legs": LEGS, "stake_cents": 500, "max_price_dollars": "0.1340",
                **overrides}
        return await rig.tools.call("kalshi_buy_combo", args, ["read", "trade"])

    rig.combo, rig.buy = remote, buy
    return rig


async def test_price_places_no_bet(combo):
    result = await combo.tools.call("kalshi_price_combo", {"legs": LEGS}, ["read", "trade"])
    assert result["status"] == "quoted" and result["bet_placed"] is False
    assert result["price_dollars"] == "0.1300"
    assert combo.combo.accepted == [] and combo.combo.deleted == ["rfq-1"]
    assert combo.combo.rfqs[0]["target_cost_dollars"] == "5.0000"


async def test_buy_accepts_the_no_bid_once(combo):
    rid = str(uuid4())
    result = await combo.buy(request_id=rid)
    assert result["status"] == "filled", result
    assert result["contracts"] == "36.0" and result["price_dollars"] == "0.1300"
    assert combo.combo.accepted == [{"accepted_side": "no"}]
    again = await combo.buy(request_id=rid)
    assert again["replayed"] and len(combo.combo.accepted) == 1
    other = await combo.buy()
    assert other["reason"] == "combo_already_held" and len(combo.combo.accepted) == 1


async def test_five_legs(combo):
    legs = [{"market_ticker": f"G{n}-A", "event_ticker": f"G{n}", "side": "no"} for n in range(5)]
    assert (await combo.buy(legs=legs))["status"] == "filled"
    assert len(combo.combo.markets[0]["selected_markets"]) == 5


async def test_price_above_limit_is_not_bought(combo):
    result = await combo.buy(max_price_dollars="0.1200")
    assert result["status"] == "not_filled" and result["reason"] == "price_above_limit"
    assert combo.combo.accepted == [] and combo.combo.deleted == ["rfq-1"]
    assert combo.db.daily_budget(20000, kind="combo")["committed_cents"] == 0


async def test_quote_costing_more_than_the_stake_is_ignored(combo):
    combo.combo.contracts = "400.00"
    result = await combo.buy()
    assert result["reason"] == "no_quote" and combo.combo.accepted == []


async def test_owner_combo_cap(combo):
    result = await combo.buy(stake_cents=1001)
    assert result["reason"] == "owner_combo_cost_limit" and combo.combo.markets == []


async def test_combos_and_single_orders_share_the_daily_cap(combo):
    assert (await combo.buy())["status"] == "filled"
    assert combo.db.daily_budget(20000)["committed_cents"] == 500
    combo.settings.max_daily_order_cost_cents = 700
    combo.combo.held, combo.combo.quote_status = "0", None
    assert (await combo.buy())["reason"] == "owner_daily_order_cost_limit"


async def test_off_by_default_and_needs_trade_scope(combo):
    assert (await combo.tools.call("kalshi_price_combo", {"legs": LEGS}, ["read"]))["status"] == "rejected"
    combo.settings.combos_enabled = False
    assert (await combo.buy())["reason"] == "combos_disabled"


async def test_kill_switch_and_trading_flag(combo):
    combo.db.halt(True)
    assert (await combo.buy())["reason"] == "owner_kill_switch_active"
    combo.db.halt(False)
    combo.settings.trading_enabled = False
    assert (await combo.buy())["reason"] == "trading_disabled"
    assert combo.combo.accepted == []


async def test_dry_run_never_accepts(combo):
    combo.settings.dry_run = True
    result = await combo.buy()
    assert result["status"] == "simulated" and combo.combo.accepted == []


async def test_maker_does_not_confirm(combo):
    combo.combo.after_accept = "cancelled"
    result = await combo.buy()
    assert result["status"] == "not_filled" and result["reason"] == "maker_did_not_confirm"
    assert combo.db.daily_budget(20000, kind="combo")["committed_cents"] == 0


async def test_lost_accept_reply_stays_unknown_until_checked(combo):
    combo.combo.accept_error = httpx.ReadTimeout("lost")
    combo.combo.on_accept = "accepted"
    rid = str(uuid4())
    result = await combo.buy(request_id=rid)
    assert result["status"] == "unknown", result
    assert (await combo.buy())["reason"] == "unresolved_combo_blocks_new_combo"
    combo.combo.held, combo.combo.quote_status = "36.00", "executed"
    checked = await combo.tools.call("kalshi_get_combo", {"request_id": rid}, ["read", "trade"])
    assert checked["status"] == "filled" and len(combo.combo.accepted) == 1


async def test_refused_accept_is_not_filled(combo):
    combo.combo.accept_error = 404
    result = await combo.buy()
    assert result["status"] == "not_filled" and result["reason"] == "quote_no_longer_available"


async def test_wrong_side_is_reported_and_blocks_more(combo):
    combo.combo.sign = -1
    result = await combo.buy()
    assert result["status"] == "unknown" and result["reason"] == "filled_wrong_side"
    assert (await combo.buy())["reason"] == "unresolved_combo_blocks_new_combo"


async def test_two_legs_from_one_game_refused(combo):
    result = await combo.buy(legs=[LEGS[0], {**LEGS[0], "market_ticker": "LEG0-B"}])
    assert result["reason"] == "invalid_arguments"


async def test_lost_accept_that_never_landed_settles_as_not_filled(combo):
    combo.combo.accept_error = httpx.ReadTimeout("lost")
    result = await combo.buy()
    assert result["status"] == "not_filled", result
    assert combo.combo.deleted  # the open request was closed before concluding


async def test_new_combo_market_that_is_not_readable_yet_is_retried(combo, monkeypatch):
    monkeypatch.setattr("src.combos.NEW_MARKET_WAITS", (0, 0, 0))
    combo.combo.not_found_reads = 3
    result = await combo.buy()
    assert result["status"] == "filled", result
    assert combo.combo.markets[0]["with_market_payload"] is True


async def test_market_in_the_create_reply_needs_no_read(combo):
    combo.combo.payload, combo.combo.not_found_reads = True, 100
    result = await combo.buy()
    assert result["status"] == "filled", result
