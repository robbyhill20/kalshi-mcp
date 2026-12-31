import base64
import re
import time

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from .errors import APIError
from .logging_config import sanitize

API_ROOT = "/trade-api/v2"


def _error_code(response):
    """Kalshi's short error code, such as conflicting_leg_outcomes. Never the free text."""
    try:
        body = response.json()
        code = body.get("code") or body.get("error", {}).get("code")
    except (ValueError, AttributeError):
        return None
    return code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_]{1,64}", code) else None


class KalshiClient:
    """Fixed endpoint methods only. No public generic request method or mutation retry."""

    def __init__(self, settings, transport=None, *, api_key_id=None, private_key=None):
        self.settings = settings
        self._api_key_id = (api_key_id or settings.kalshi_api_key_id).get_secret_value().strip()
        pem = (private_key or settings.kalshi_private_key).get_secret_value()
        try:
            self._key = serialization.load_pem_private_key(pem.replace("\\n", "\n").encode(), None)
        except (ValueError, TypeError):
            raise ValueError("Invalid Kalshi PEM private key") from None
        if not isinstance(self._key, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)):
            raise ValueError("Kalshi requires an Ed25519 or RSA private key")
        if isinstance(self._key, rsa.RSAPrivateKey) and self._key.key_size < 2048:
            raise ValueError("RSA key must contain at least 2048 bits")
        self.http = httpx.AsyncClient(base_url=settings.api_origin, transport=transport,
                                      timeout=settings.api_timeout_seconds, follow_redirects=False,
                                      trust_env=False, limits=httpx.Limits(max_connections=10))

    def auth_headers(self, method, path, timestamp_ms=None):
        timestamp = str(timestamp_ms if timestamp_ms is not None else time.time_ns() // 1000000)
        message = (timestamp + method.upper() + path.split("?")[0]).encode()
        if isinstance(self._key, ed25519.Ed25519PrivateKey):
            signature = self._key.sign(message)
        else:
            signature = self._key.sign(message, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                                          salt_length=padding.PSS.DIGEST_LENGTH),
                                       hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self._api_key_id,
                "KALSHI-ACCESS-TIMESTAMP": timestamp,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode()}

    async def _request(self, method, endpoint, *, params=None, body=None, allow_empty=False):
        path = API_ROOT + endpoint
        try:
            url = self.settings.read_origin + path if method == "GET" else path
            response = await self.http.request(method, url, params=params, json=body,
                                                headers=self.auth_headers(method, path))
        except httpx.TimeoutException:
            raise APIError("api_timeout", ambiguous=method != "GET") from None
        except httpx.HTTPError:
            raise APIError("api_connection_error", ambiguous=method != "GET") from None
        if not response.is_success:
            status = response.status_code
            reason = _error_code(response)
            code = {401: "authentication_failed", 403: "permission_denied", 404: "not_found",
                    409: "exchange_conflict", 429: "rate_limited"}.get(status, "api_error")
            # Even conflict/rate-limit responses are not permission to re-submit.
            error = APIError(code, status, ambiguous=method != "GET" and (status >= 500 or status in {408, 409, 429}))
            error.exchange_code = reason
            raise error
        if allow_empty and not response.content:
            return {}
        try:
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError()
            return sanitize(result)
        except ValueError:
            raise APIError("invalid_api_response", ambiguous=method != "GET") from None

    async def close(self):
        await self.http.aclose()

    async def subaccount_balances(self):
        return await self._request("GET", "/portfolio/subaccounts/balances")

    async def transfer_between_exchange_indexes(self, body):
        # Owner-only. Kalshi's intra-exchange transfer, not a subaccount-to-subaccount move.
        return await self._request("POST", "/portfolio/intra_exchange_instance_transfer", body=body)

    async def balance(self, exchange_index=None):
        params = {"subaccount": 0}
        if exchange_index is not None:
            params["exchange_index"] = exchange_index
        return await self._request("GET", "/portfolio/balance", params=params)

    async def target_balance_allocation(self):
        return await self._request("GET", "/portfolio/target_balance_allocation")

    async def set_default_combos_sports_allocation(self):
        # Owner-only operation. Never expose arbitrary allocations to MCP callers.
        return await self._request("POST", "/portfolio/target_balance_allocation",
                                   body={"allocations": [{"exchange_index": 0, "percent": 40},
                                                         {"exchange_index": 1, "percent": 20},
                                                         {"exchange_index": 3, "percent": 40}],
                                         "resting_margin_reservation": "sum"}, allow_empty=True)

    async def positions(self, **params):
        return await self._request("GET", "/portfolio/positions", params={"subaccount": 0, **params})

    async def market(self, ticker):
        return await self._request("GET", f"/markets/{ticker}")

    async def event(self, ticker):
        return await self._request("GET", f"/events/{ticker}")

    async def series(self, ticker):
        return await self._request("GET", f"/series/{ticker}")

    async def markets(self, **params):
        return await self._request("GET", "/markets", params=params)

    async def orderbook(self, ticker, depth=20):
        return await self._request("GET", f"/markets/{ticker}/orderbook", params={"depth": depth})

    async def orders(self, **params):
        return await self._request("GET", "/portfolio/orders", params={"subaccount": 0, **params})

    async def order(self, order_id):
        return await self._request("GET", f"/portfolio/orders/{order_id}")

    async def exchange(self):
        return await self._request("GET", "/exchange/status")

    async def create_order(self, body):
        return await self._request("POST", "/portfolio/events/orders", body=body)

    async def cancel_order(self, order_id, ticker):
        return await self._request("DELETE", f"/portfolio/events/orders/{order_id}",
                                   params={"market_ticker": ticker, "exchange_index": -1, "subaccount": 0})

    async def create_combo_market(self, collection, legs):
        return await self._request("POST", f"/multivariate_event_collections/{collection}",
                                   body={"selected_markets": legs, "with_market_payload": True})

    async def create_rfq(self, body):
        return await self._request("POST", "/communications/rfqs", body=body)

    async def delete_rfq(self, rfq_id):
        return await self._request("DELETE", f"/communications/rfqs/{rfq_id}", allow_empty=True)

    async def quotes(self, rfq_id):
        return await self._request("GET", "/communications/quotes",
                                   params={"rfq_id": rfq_id, "rfq_user_filter": "self", "limit": 100})

    async def accept_quote(self, rfq_id, quote_id, side):
        return await self._request("PUT", f"/communications/rfqs/{rfq_id}/quotes/{quote_id}/accept",
                                   body={"accepted_side": side}, allow_empty=True)

    async def all_pages(self, kind, **params):
        method, field = {"orders": (self.orders, "orders"),
                         "positions": (self.positions, "market_positions")}[kind]
        rows, cursor, seen = [], None, set()
        for _ in range(100):
            page = await method(limit=100, **params, **({"cursor": cursor} if cursor else {}))
            if not isinstance(page.get(field), list):
                raise APIError("invalid_api_response")
            rows.extend(page[field])
            cursor = page.get("cursor")
            if not cursor:
                return rows
            if not isinstance(cursor, str) or len(cursor) > 2048 or cursor in seen:
                raise APIError("invalid_pagination")
            seen.add(cursor)
        raise APIError("pagination_limit_exceeded")


class MarginClient(KalshiClient):
    def __init__(self, settings, transport=None):
        super().__init__(settings, transport, api_key_id=settings.kalshi_margin_api_key_id,
                         private_key=settings.kalshi_margin_private_key)

    async def markets(self, status=None):
        params = {"status": status} if status else None
        return await self._request("GET", "/margin/markets", params=params)

    async def market(self, ticker):
        return await self._request("GET", f"/margin/markets/{ticker}")

    async def orderbook(self, ticker, depth=0):
        return await self._request("GET", f"/margin/markets/{ticker}/orderbook", params={"depth": depth})

    async def positions(self, ticker=None):
        params = {"ticker": ticker} if ticker else None
        return await self._request("GET", "/margin/positions", params=params)

    async def balance(self):
        return await self._request("GET", "/margin/balance", params={"compute_available_balance": "true"})

    async def orders(self, **params):
        return await self._request("GET", "/margin/orders", params=params)

    async def order(self, order_id):
        return await self._request("GET", f"/margin/orders/{order_id}")

    async def create_order(self, body):
        return await self._request("POST", "/margin/orders", body=body)

    async def cancel_order(self, order_id, ticker=None):
        return await self._request("DELETE", f"/margin/orders/{order_id}")
