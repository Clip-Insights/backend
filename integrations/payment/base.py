from typing import Protocol


class PaymentProvider(Protocol):
    """Contract every payment provider must satisfy.

    The provider owns all vendor-specific API calls and webhook verification;
    feature code (the `billing` app) only ever talks to this interface.
    """

    environment: str
    client_token: str

    def create_product(self, name: str, description: str) -> str:
        """Create a catalog product; returns the provider's product id."""
        ...

    def create_price(self, product_id: str, amount_cents: int, interval: str, name: str) -> str:
        """Create a recurring price (interval: 'month'|'year'); returns the price id."""
        ...

    def price_amount_cents(self, price_id: str) -> int | None:
        """Amount the provider charges for a price, or None when this account has no such price."""
        ...

    def get_subscription(self, subscription_id: str) -> dict:
        """Fetch a subscription's current state from the provider."""
        ...

    def cancel_subscription(self, subscription_id: str) -> dict:
        """Schedule cancellation at the end of the current billing period."""
        ...

    def create_portal_session(self, customer_id: str, subscription_id: str) -> dict[str, str]:
        """Signed-in, temporary links to the provider's billing pages for one subscription.

        Keys: `overview_url` and `update_payment_method_url`. Never store them.
        """
        ...

    def verify_webhook(self, raw_body: bytes, signature_header: str) -> bool:
        """Return True iff the webhook payload signature is valid."""
        ...
