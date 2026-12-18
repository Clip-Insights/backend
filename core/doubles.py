"""Test doubles for provider categories that have no offline implementation.

core/settings_test.py registers them under the name "unconfigured". They refuse every
call, so a test that reaches one without patching it fails with a clear
message. They are never in the production registry: an OAuth verifier that
accepted tokens would be a security hole if selected by mistake.
"""


class UnexpectedProviderCall(AssertionError):
    pass


class UnconfiguredOAuth:
    def verify(self, id_token: str) -> dict:
        raise UnexpectedProviderCall(
            "OAuth verification is not available in tests. Patch get_oauth() in this test."
        )


class UnconfiguredTranscription:
    def transcribe_file(self, audio_path: str) -> str:
        raise UnexpectedProviderCall(
            "Transcription is not available in tests. Patch get_transcription() in this test."
        )
