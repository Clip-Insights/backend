import hashlib
import hmac
import logging
import os

import requests

logger = logging.getLogger(__name__)

_BASE_URLS = {
    "sandbox": "https://sandbox-api.paddle.com",
    "live": "https://api.paddle.com",
}

_CREDENTIAL_PREFIXES = {
    "PADDLE_API_KEY": {"sandbox": "pdl_sdbx_", "live": "pdl_live_"},
    "PADDLE_CLIENT_TOKEN": {"sandbox": "test_", "live": "live_"},
}


class PaddleAPIError(RuntimeError):
    def __init__(self, status_code: int, error):
        super().__init__(f"Paddle API error {status_code}: {error}")
        self.status_code = status_code


class PaddlePayment:
    """Paddle Billing API client (products, prices, subscriptions, webhooks).

    Paddle is a Merchant of Record: the checkout itself runs in the browser via
    Paddle.js, so this class only covers the server side — catalog setup,
    subscription management, and webhook signature verification.
    """

    def __init__(self):
        self.environment = os.getenv("PADDLE_ENV", "sandbox").lower()
        if self.environment not in _BASE_URLS:
            raise ValueError(f"PADDLE_ENV must be 'sandbox' or 'live', got {self.environment!r}")
        self._base_url = _BASE_URLS[self.environment]
        self._api_key = os.getenv("PADDLE_API_KEY", "")
        self.client_token = os.getenv("PADDLE_CLIENT_TOKEN", "")
        self._webhook_secret = os.getenv("PADDLE_WEBHOOK_SECRET", "")
        other = "live" if self.environment == "sandbox" else "sandbox"
        for name, prefixes in _CREDENTIAL_PREFIXES.items():
            if os.getenv(name, "").startswith(prefixes[other]):
                raise ValueError(f"{name} is a {other} credential, but PADDLE_ENV is {self.environment!r}")

    def _request(self, method: str, path: str, payload: dict | None = None) -> dict:
        if not self._api_key:
            raise RuntimeError("PADDLE_API_KEY is not configured")
        response = requests.request(
            method,
            f"{self._base_url}{path}",
            json=payload,
            headers={"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"},
            timeout=30,
        )
        body = response.json() if response.content else {}
        if not response.ok:
            logger.error("Paddle API %s %s failed (%s): %s", method, path, response.status_code, body)
            raise PaddleAPIError(response.status_code, body.get("error", body))
        return body.get("data", body)

    def create_product(self, name: str, description: str) -> str:
        data = self._request(
            "POST",
            "/products",
            {"name": name, "description": description, "tax_category": "saas"},
        )
        return data["id"]

    def create_price(self, product_id: str, amount_cents: int, interval: str, name: str) -> str:
        data = self._request(
            "POST",
            "/prices",
            {
                "product_id": product_id,
                "description": name,
                "unit_price": {"amount": str(amount_cents), "currency_code": "USD"},
                "billing_cycle": {"interval": interval, "frequency": 1},
                "quantity": {"minimum": 1, "maximum": 1},
            },
        )
        return data["id"]

    def price_amount_cents(self, price_id: str) -> int | None:
        try:
            return int(self._request("GET", f"/prices/{price_id}")["unit_price"]["amount"])
        except PaddleAPIError as error:
            if error.status_code == 404:
                return None
            raise

    def get_subscription(self, subscription_id: str) -> dict:
        return self._request("GET", f"/subscriptions/{subscription_id}")

    def cancel_subscription(self, subscription_id: str) -> dict:
        return self._request(
            "POST",
            f"/subscriptions/{subscription_id}/cancel",
            {"effective_from": "next_billing_period"},
        )

    def create_portal_session(self, customer_id: str, subscription_id: str) -> dict[str, str]:
        urls = self._request(
            "POST", f"/customers/{customer_id}/portal-sessions", {"subscription_ids": [subscription_id]},
        )["urls"]
        return {
            "overview_url": urls["general"]["overview"],
            "update_payment_method_url": urls["subscriptions"][0]["update_subscription_payment_method"],
        }

    def verify_webhook(self, raw_body: bytes, signature_header: str) -> bool:
        """Validate Paddle's `Paddle-Signature: ts=...;h1=...` header (HMAC-SHA256).

        Paddle may send several `h1` values while a secret is rotated; one match is enough.
        The age of `ts` is not checked: a replayed event is already ignored by its event_id.
        """
        if not self._webhook_secret:
            logger.error("PADDLE_WEBHOOK_SECRET is not configured; rejecting webhook")
            return False
        try:
            parts = [item.split("=", 1) for item in signature_header.split(";")]
            timestamp = next(value for name, value in parts if name == "ts")
        except (ValueError, StopIteration, AttributeError):
            return False
        signed_payload = f"{timestamp}:".encode() + raw_body
        expected = hmac.new(self._webhook_secret.encode(), signed_payload, hashlib.sha256).hexdigest()
        return any(
            hmac.compare_digest(expected.encode(), value.encode()) for name, value in parts if name == "h1"
        )
