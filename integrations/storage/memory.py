"""In-process object storage for tests: no network, inspectable state.

Presigned URLs are fake `memory://` URLs; tests simulate the client's direct
upload with `put()`.
"""


class MemoryStorage:
    def __init__(self):
        self.objects: dict[str, tuple[bytes, str]] = {}

    def clear(self) -> None:
        self.objects.clear()

    def put(self, key: str, body: bytes, content_type: str = "application/octet-stream") -> None:
        self.objects[key] = (body, content_type)

    def upload(self, key: str, body: bytes, content_type: str) -> str:
        self.put(key, body, content_type)
        return f"memory://bucket.com/{key}"

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)

    def exists(self, key: str) -> bool:
        return key in self.objects

    def presigned_put_url(self, key: str, content_type: str, expires_in: int) -> str:
        return f"memory://bucket/{key}?method=PUT&content_type={content_type}&expires_in={expires_in}"

    def presigned_get_url(self, key: str, expires_in: int) -> str:
        return f"memory://bucket/{key}?method=GET&expires_in={expires_in}"

    def object_size(self, key: str) -> int | None:
        stored = self.objects.get(key)
        return len(stored[0]) if stored else None
