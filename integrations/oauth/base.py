from typing import Protocol


class OAuthTransportError(Exception):
    """The identity provider could not be reached (network or upstream outage)."""


class OAuthVerifier(Protocol):
    def verify(self, id_token: str) -> dict: ...
