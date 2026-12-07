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
