"""Fail closed when an offline test attempts OAuth verification."""


class UnexpectedProviderCall(AssertionError):
    pass


class UnconfiguredOAuth:
    def verify(self, id_token: str) -> dict:
        raise UnexpectedProviderCall(
            "OAuth verification is not available in tests. Patch get_oauth() in this test."
        )
