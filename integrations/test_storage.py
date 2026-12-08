"""Unit tests for object-storage providers: presigning, size checks, registry.

Kept apart from integrations/tests.py so they stay runnable on their own. No
network: presigning is local SigV4 math and head_object is stubbed.
"""
import pytest

from integrations import registry


# --------------------------------------------------------------------------- #
# Object storage: presigned URLs and size checks (no network)
# --------------------------------------------------------------------------- #
def _s3_storage(monkeypatch):
    monkeypatch.setenv("STORAGE_ACCESS_KEY_ID", "test-access")
    monkeypatch.setenv("STORAGE_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("STORAGE_REGION", "us-west-004")
    monkeypatch.setenv("STORAGE_BUCKET_NAME", "private-bucket")
    monkeypatch.setenv("STORAGE_ENDPOINT_URL", "https://s3.us-west-004.example.com")
    # Independent of whatever the developer's .env sets for the private bucket.
    monkeypatch.delenv("PRIVATE_STORAGE_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("PRIVATE_STORAGE_SECRET_ACCESS_KEY", raising=False)
    from integrations.storage.s3 import S3Storage

    return S3Storage()


def test_s3_presigned_put_url_signs_key_and_expiry(monkeypatch):
    storage = _s3_storage(monkeypatch)
    url = storage.presigned_put_url("sync/u/screenshots/a.jpg", "image/jpeg", 600)
    assert url.startswith("https://")
    assert "sync/u/screenshots/a.jpg" in url
    assert "X-Amz-Expires=600" in url
    assert "X-Amz-Signature=" in url
    # Content-Type is a signed header, so the client must send exactly it.
    assert "content-type" in url.lower()


def test_s3_presigned_get_url_is_signed(monkeypatch):
    storage = _s3_storage(monkeypatch)
    url = storage.presigned_get_url("sync/u/screenshots/a.jpg", 300)
    assert "X-Amz-Expires=300" in url
    assert "X-Amz-Signature=" in url


def test_s3_object_size_reads_head_and_handles_missing(monkeypatch):
    from botocore.stub import Stubber

    storage = _s3_storage(monkeypatch)
    with Stubber(storage._client) as stub:
        stub.add_response(
            "head_object", {"ContentLength": 1234}, {"Bucket": "private-bucket", "Key": "present.jpg"}
        )
        stub.add_client_error(
            "head_object", service_error_code="404", http_status_code=404,
            expected_params={"Bucket": "private-bucket", "Key": "missing.jpg"},
        )
        assert storage.object_size("present.jpg") == 1234
        assert storage.object_size("missing.jpg") is None


def test_s3_object_size_raises_on_other_errors(monkeypatch):
    from botocore.exceptions import ClientError
    from botocore.stub import Stubber

    storage = _s3_storage(monkeypatch)
    with Stubber(storage._client) as stub:
        stub.add_client_error("head_object", service_error_code="403", http_status_code=403)
        with pytest.raises(ClientError):
            storage.object_size("forbidden.jpg")


def test_memory_storage_round_trip():
    from integrations.storage.memory import MemoryStorage

    storage = MemoryStorage()
    assert storage.object_size("k") is None
    storage.put("k", b"abc", "image/jpeg")
    assert storage.exists("k") and storage.object_size("k") == 3
    assert "k" in storage.presigned_put_url("k", "image/jpeg", 60)
    storage.delete("k")
    assert not storage.exists("k")


def test_registry_resolves_memory_storage(monkeypatch):
    from integrations.storage.memory import MemoryStorage

    monkeypatch.setenv("STORAGE_PROVIDER", "memory")
    registry._singletons.clear()
    assert isinstance(registry.get_storage(), MemoryStorage)


def test_private_s3_storage_uses_private_bucket(monkeypatch):
    _s3_storage(monkeypatch)
    monkeypatch.setenv("PRIVATE_STORAGE_BUCKET_NAME", "screenshots-private")
    from integrations.storage.s3 import PrivateS3Storage

    storage = PrivateS3Storage()
    assert storage.bucket == "screenshots-private"
    assert "screenshots-private" in storage.presigned_get_url("k.jpg", 60)
    with pytest.raises(NotImplementedError):
        storage.upload("k.jpg", b"x", "image/jpeg")  # no public URLs for private objects


def test_private_s3_storage_fails_closed_without_bucket(monkeypatch):
    _s3_storage(monkeypatch)  # the public bucket is configured...
    monkeypatch.delenv("PRIVATE_STORAGE_BUCKET_NAME", raising=False)
    from integrations.storage.s3 import PrivateS3Storage

    with pytest.raises(ValueError):  # ...but is never used as a fallback
        PrivateS3Storage()


def test_registry_private_storage_is_separate_capability(monkeypatch):
    from integrations.storage.memory import MemoryStorage

    monkeypatch.setenv("STORAGE_PROVIDER", "memory")
    monkeypatch.delenv("PRIVATE_STORAGE_PROVIDER", raising=False)
    registry._singletons.clear()
    private = registry.get_private_storage()
    assert isinstance(private, MemoryStorage)  # defaults to STORAGE_PROVIDER's choice
    assert private is not registry.get_storage()
    registry._singletons.clear()


def test_private_s3_storage_prefers_scoped_key(monkeypatch):
    _s3_storage(monkeypatch)
    monkeypatch.setenv("PRIVATE_STORAGE_BUCKET_NAME", "screenshots-private")
    monkeypatch.setenv("PRIVATE_STORAGE_ACCESS_KEY_ID", "scoped-access")
    monkeypatch.setenv("PRIVATE_STORAGE_SECRET_ACCESS_KEY", "scoped-secret")
    from integrations.storage.s3 import PrivateS3Storage

    storage = PrivateS3Storage()
    assert (storage.access_key, storage.secret_key) == ("scoped-access", "scoped-secret")
    assert "scoped-access" in storage.presigned_get_url("k.jpg", 60)  # signed with the scoped key


def test_private_s3_storage_falls_back_to_shared_key(monkeypatch):
    _s3_storage(monkeypatch)
    monkeypatch.setenv("PRIVATE_STORAGE_BUCKET_NAME", "screenshots-private")
    monkeypatch.delenv("PRIVATE_STORAGE_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("PRIVATE_STORAGE_SECRET_ACCESS_KEY", raising=False)
    from integrations.storage.s3 import PrivateS3Storage

    assert PrivateS3Storage().access_key == "test-access"


def test_private_s3_storage_rejects_half_configured_key(monkeypatch):
    _s3_storage(monkeypatch)
    monkeypatch.setenv("PRIVATE_STORAGE_BUCKET_NAME", "screenshots-private")
    monkeypatch.setenv("PRIVATE_STORAGE_ACCESS_KEY_ID", "scoped-access")
    monkeypatch.delenv("PRIVATE_STORAGE_SECRET_ACCESS_KEY", raising=False)
    from integrations.storage.s3 import PrivateS3Storage

    with pytest.raises(ValueError):
        PrivateS3Storage()
