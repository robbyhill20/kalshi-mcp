"""Price and buy Kalshi combos: create the combo market, ask for quotes, accept one, confirm the outcome.

A buyer of the combo takes a maker's NO bid and pays one dollar minus it per contract (Kalshi's RFQ
guide: accept the best No bid to buy Yes). After a fill the position's sign is checked, so a wrong
side cannot pass unnoticed.
"""
import asyncio
import json
from decimal import ROUND_CEILING, Decimal
from time import monotonic

from pydantic import TypeAdapter

from .errors import APIError, Rejection
from .models import Ticker
from .validation import available_cents, decimal, validate_exchange

OPEN_STATES = {"validating", "submitting", "unknown"}
FEE_TYPES = {"quadratic", "quadratic_with_maker_fees", "quadratic_with_combo_maker_fees"}
POLL_SECONDS = 0.5
# Once one quote is good enough, wait this long for a better one.
SETTLE_SECONDS = 1.5
# A combo market that was just created can be "not found" on Kalshi's read host for a while.
NEW_MARKET_WAITS = (0.5, 1, 2, 4, 8, 8, 8)


def money(value):
    return f"{value:.4f}"


async def once_visible(read, ticker):
    """Read something just created, waiting out "not found". Reads only, so repeating is safe."""
    for wait in NEW_MARKET_WAITS:
        try:
            return await read(ticker)
        except APIError as exc:
            if exc.status != 404:
                raise
        await asyncio.sleep(wait)
    return await read(ticker)


class Combos:
    def __init__(self, settings, client, database):
        self.settings, self.client, self.db = settings, client, database
        self.inflight = set()

    def limit_stake(self, args):
        if args.stake_cents > self.settings.max_combo_cost_cents:
            raise Rejection("owner_combo_cost_limit")

    async def combo_market(self, args):
        """Check every leg is open, then return the combo's market. Creating it costs nothing."""
        legs = []
        for leg in args.legs:
            market = (await self.client.market(leg.market_ticker))["market"]
            if market.get("ticker") != leg.market_ticker or market.get("event_ticker") != leg.event_ticker:
                raise Rejection("leg_event_mismatch")
            if market.get("status") != "active":
                raise Rejection("leg_market_not_open")
            legs.append(leg.model_dump())
        created = await self.client.create_combo_market(self.settings.combo_collection, legs)
        ticker = TypeAdapter(Ticker).validate_python(created.get("market_ticker"))
        market = created.get("market")
        if not (isinstance(market, dict) and market.get("ticker") == ticker and market.get("status") == "active"
                and market.get("event_ticker") and type(market.get("exchange_index")) is int):
            market = (await once_visible(self.client.market, ticker))["market"]
        if market.get("ticker") != ticker or market.get("status") != "active":
            raise Rejection("combo_market_not_open")
        if market.get("market_type") != "binary" or decimal(market.get("notional_value_dollars")) != 1:
            raise Rejection("only_one_dollar_binary_markets_supported")
        return market

    async def fee_rate(self, market):
        event_ticker = TypeAdapter(Ticker).validate_python(market.get("event_ticker"))
        event = (await once_visible(self.client.event, event_ticker))["event"]
        series = (await self.client.series(TypeAdapter(Ticker).validate_python(event.get("series_ticker"))))["series"]
        kind = event.get("fee_type_override") or series.get("fee_type")
        multiplier = event.get("fee_multiplier_override")
        multiplier = decimal(series.get("fee_multiplier") if multiplier is None else multiplier)
        if kind not in FEE_TYPES or not 0 <= multiplier <= 10:
            raise Rejection("unsupported_fee_model")
        return Decimal("0.07") * multiplier

    async def request_quotes(self, ticker, stake_cents):
        rfq = await self.client.create_rfq({
            "market_ticker": ticker, "target_cost_dollars": money(Decimal(stake_cents) / 100),
            "rest_remainder": False, "obscure_creator_id": True})
        rfq_id = rfq.get("id")
        if not isinstance(rfq_id, str) or not rfq_id.replace("-", "").isalnum() or len(rfq_id) > 100:
            raise Rejection("invalid_quote_request")
        return rfq_id

    async def close_rfq(self, rfq_id):
        try:
            await self.client.delete_rfq(rfq_id)
        except APIError:
            # Kalshi closes it itself after about three hours. An unaccepted request spends nothing.
            pass

    async def list_quotes(self, rfq_id):
        rows = (await self.client.quotes(rfq_id)).get("quotes")
        return [q for q in rows or [] if isinstance(q, dict) and q.get("rfq_id") == rfq_id]

    def offer(self, quote, stake_cents, rate):
        """What accepting this quote would cost, or None if it cannot be used to buy the combo."""
        quote_id = quote.get("id")
        if quote.get("status") != "open" or not isinstance(quote_id, str) or not quote_id.replace("-", "").isalnum():
            return None
        try:
            bid = decimal(quote.get("no_bid_dollars"))
            count = decimal(quote.get("no_contracts_fp") or quote.get("contracts_fp"))
        except Rejection:
            return None
        if not 0 < bid < 1 or count <= 0:
            return None
        price = 1 - bid
        fee = (rate * count * price * (1 - price)).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        cost = count * price + fee
        # Never spend over the stake, whatever the quote says. One cent covers Kalshi's rounding.
        if cost * 100 > stake_cents + 1:
            return None
        return {"quote_id": quote_id, "price": price, "contracts": count, "fee": fee, "cost": cost,
                "payout": count}

    async def best_offer(self, rfq_id, stake_cents, rate, top=None):
        started, good_since, best = monotonic(), None, None
        while True:
            offers = [o for q in await self.list_quotes(rfq_id) if (o := self.offer(q, stake_cents, rate))]
            best = min(offers, key=lambda o: o["price"], default=None)
            now = monotonic()
            if best and (top is None or best["price"] <= top):
                good_since = good_since or now
                if now - good_since >= min(SETTLE_SECONDS, self.settings.combo_quote_wait_seconds):
                    return best
            if now - started >= self.settings.combo_quote_wait_seconds:
                return best
            await asyncio.sleep(POLL_SECONDS)

    @staticmethod
    def shown(offer):
        return {"price_dollars": money(offer["price"]), "contracts": str(offer["contracts"]),
                "cost_dollars": money(offer["cost"]), "fee_dollars": money(offer["fee"]),
                "payout_if_won_dollars": money(offer["payout"])}

    async def price(self, args):
        self.limit_stake(args)
        if self.db.halted():
            raise Rejection("owner_kill_switch_active")
        market = await self.combo_market(args)
        rate = await self.fee_rate(market)
        rfq_id = await self.request_quotes(market["ticker"], args.stake_cents)
        try:
            best = await self.best_offer(rfq_id, args.stake_cents, rate)
        finally:
            await self.close_rfq(rfq_id)
        base = {"market_ticker": market["ticker"], "stake_cents": args.stake_cents, "bet_placed": False}
        if not best:
            return {**base, "status": "no_quote"}
        return {**base, "status": "quoted", **self.shown(best)}

    async def buy(self, args):
        payload = {**args.model_dump(mode="json"), "dry_run": self.settings.dry_run,
                   "environment": self.settings.kalshi_env}
        rid = str(args.request_id)
        if not self.db.get(rid):
            self.require_buying()
            self.limit_stake(args)
        existing = self.db.claim(rid, payload, kind="combo")
        if existing:
            return await self.replay(existing)
        self.inflight.add(rid)
        base = {"request_id": rid, "stake_cents": args.stake_cents, "max_price_dollars": args.max_price_dollars}
        rfq_id, accepting = None, False
        try:
            market = await self.combo_market(args)
            base["market_ticker"] = ticker = market["ticker"]
            index = validate_exchange(await self.client.exchange(), market)
            balance = await self.client.balance(exchange_index=index)
            if args.stake_cents > available_cents(balance):
                raise Rejection("insufficient_combo_balance")
            if args.stake_cents > self.budget()["remaining_cents"]:
                raise Rejection("owner_daily_order_cost_limit")
            if await self.held(ticker) != 0:
                raise Rejection("combo_already_held")
            rate = await self.fee_rate(market)
            rfq_id = await self.request_quotes(ticker, args.stake_cents)
            top = Decimal(args.max_price_dollars)
            best = await self.best_offer(rfq_id, args.stake_cents, rate, top)
            if not best or best["price"] > top:
                await self.close_rfq(rfq_id)
                extra = {"best_price_dollars": money(best["price"])} if best else {}
                return self.done(rid, {**base, "status": "not_filled", "submitted": False, **extra,
                                       "reason": "price_above_limit" if best else "no_quote"})
            self.require_buying()
            if self.settings.dry_run:
                await self.close_rfq(rfq_id)
                return self.done(rid, {**base, "status": "simulated", "submitted": False, "dry_run": True,
                                       **self.shown(best)})
            # Commit durable intent BEFORE accepting; any interruption after here is ambiguous.
            self.db.submitting(rid, args.stake_cents, self.settings.max_daily_order_cost_cents,
                               exchange_index=index)
            accepting = True
            pending = {**base, "status": "unknown", "submitted": None, "rfq_id": rfq_id,
                       "accepted": self.shown(best), "reconciliation_required": True}
            self.db.finish(rid, pending)
            try:
                await self.client.accept_quote(rfq_id, best["quote_id"], "no")
            except APIError as exc:
                if not exc.ambiguous:
                    await self.close_rfq(rfq_id)
                    return self.done(rid, {**base, "status": "not_filled", "submitted": False,
                                           "reason": "quote_no_longer_available"})
            return await self.confirm(pending, self.settings.combo_fill_wait_seconds)
        except BaseException as exc:
            if accepting:
                result = {**(json.loads(self.db.get(rid)["result"] or "{}") or base), "status": "unknown",
                          "reason": "confirmation_interrupted", "reconciliation_required": True}
            else:
                if rfq_id:
                    await self.close_rfq(rfq_id)
                code = exc.code if isinstance(exc, Rejection) else "preflight_failed"
                result = {**base, "status": "rejected", "reason": code, "submitted": False}
                if getattr(exc, "exchange_code", None):
                    result["kalshi_code"] = exc.exchange_code
            self.db.finish(rid, result)
            if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
                raise
            return result
        finally:
            self.inflight.discard(rid)

    def require_buying(self):
        if self.db.halted():
            raise Rejection("owner_kill_switch_active")
        if not self.settings.dry_run and not self.settings.trading_enabled:
            raise Rejection("trading_disabled")

    def budget(self):
        return self.db.daily_budget(self.settings.max_daily_order_cost_cents, kind="combo")

    async def held(self, ticker):
        """Contracts held in a market: above zero is YES, below zero is NO."""
        rows = (await self.client.positions(ticker=ticker)).get("market_positions")
        if not isinstance(rows, list):
            raise APIError("invalid_api_response")
        return sum((decimal(p.get("position_fp")) for p in rows if p.get("ticker") == ticker), Decimal(0))

    def done(self, rid, result):
        self.db.finish(rid, result)
        return result

    async def confirm(self, pending, wait):
        """Find out what an accepted quote became. Never accepts anything."""
        rid, rfq_id = pending["request_id"], pending["rfq_id"]
        started, closed = monotonic(), False
        base = {k: v for k, v in pending.items() if k not in {"accepted", "reconciliation_required"}}
        while True:
            try:
                quotes = await self.list_quotes(rfq_id)
                held = await self.held(pending["market_ticker"])
            except (APIError, Rejection):
                quotes, held = [], Decimal(0)
            if held < 0:
                return self.done(rid, {**pending, "status": "unknown", "reason": "filled_wrong_side",
                                       "contracts_held": str(held)})
            if held > 0:
                return self.done(rid, {**base, "status": "filled", "submitted": True,
                                       **pending["accepted"], "contracts": str(held),
                                       "payout_if_won_dollars": money(held)})
            # Kalshi may fill another maker's quote at the same price, so only "every quote is
            # cancelled" proves nothing was bought. An open quote proves nothing after a lost reply.
            if quotes and all(q.get("status") == "cancelled" for q in quotes):
                return self.done(rid, {**base, "status": "not_filled", "submitted": False,
                                       "reason": "maker_did_not_confirm"})
            if monotonic() - started >= wait:
                busy = any(q.get("status") in {"accepted", "confirmed", "executed"} for q in quotes)
                if closed or busy or not quotes:
                    return self.done(rid, pending)
                # Close the request so its open quotes end, then look once more.
                await self.close_rfq(rfq_id)
                closed = True
            await asyncio.sleep(POLL_SECONDS)

    async def replay(self, row):
        rid = row["request_id"]
        if rid in self.inflight:
            return {"request_id": rid, "status": "unknown", "in_progress": True, "reconciliation_required": True}
        result = json.loads(row["result"]) if row["result"] else None
        if row["status"] in OPEN_STATES and result and result.get("rfq_id"):
            if result.get("reason") == "filled_wrong_side":
                return {**result, "replayed": True}
            return {**await self.confirm(result, 0), "replayed": True}
        if result is None:
            return {"request_id": rid, "status": "unknown", "reconciliation_required": True}
        return {**result, "replayed": True}

    async def get(self, args):
        row = self.db.get(args.request_id)
        if not row or row["kind"] != "combo":
            raise Rejection("local_request_not_found")
        return await self.replay(row)
