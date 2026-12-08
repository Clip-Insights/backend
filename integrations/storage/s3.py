import os

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError


class S3Storage:
    def __init__(self, bucket: str | None = None, access_key: str | None = None, secret_key: str | None = None):
        self.access_key = access_key or os.getenv("STORAGE_ACCESS_KEY_ID") or os.getenv("AWS_ACCESS_KEY_ID")
        self.secret_key = secret_key or os.getenv("STORAGE_SECRET_ACCESS_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY")
        self.region = os.getenv("STORAGE_REGION") or os.getenv("AWS_REGION")
        self.bucket = bucket or os.getenv("STORAGE_BUCKET_NAME") or os.getenv("AWS_STORAGE_BUCKET_NAME")
        endpoint = os.getenv("STORAGE_ENDPOINT_URL")
        if not endpoint and self.region:
            endpoint = f"https://s3.{self.region}.backblazeb2.com"
        self._client = boto3.client(
            "s3",
            aws_access_key_id=self.access_key,
            aws_secret_access_key=self.secret_key,
            region_name=self.region,
            endpoint_url=endpoint,
            config=Config(signature_version="s3v4"),
        )
        self._public_base = os.getenv(
            "STORAGE_PUBLIC_URL_BASE",
            f"https://{self.bucket}.s3.{self.region}.backblazeb2.com",
        )

    def upload(self, key: str, body: bytes, content_type: str) -> str:
        self._client.put_object(
            Bucket=self.bucket, Key=key, Body=body, ContentType=content_type
        )
        return f"{self._public_base}/{key}"

    def delete(self, key: str) -> None:
        self._client.delete_object(Bucket=self.bucket, Key=key)

    def exists(self, key: str) -> bool:
        try:
            self._client.head_object(Bucket=self.bucket, Key=key)
            return True
        except ClientError:
            return False

    # Presigning is local SigV4 computation: no network call is made here.
    def presigned_put_url(self, key: str, content_type: str, expires_in: int) -> str:
        # ContentType is part of the signature, so the client must send the
        # same Content-Type header. Size cannot be bounded by a presigned PUT;
        # callers verify it afterwards with object_size().
        return self._client.generate_presigned_url(
            "put_object",
            Params={"Bucket": self.bucket, "Key": key, "ContentType": content_type},
            ExpiresIn=expires_in,
            HttpMethod="PUT",
        )

    def presigned_get_url(self, key: str, expires_in: int) -> str:
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=expires_in,
        )

    def object_size(self, key: str) -> int | None:
        try:
            response = self._client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if status == 404 or exc.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        return int(response["ContentLength"])


class PrivateS3Storage(S3Storage):
    """Same account and endpoint, but a bucket with no public read access.

    Used for user content that must only be reachable through presigned URLs
    (synced screenshots). Fails closed: without PRIVATE_STORAGE_BUCKET_NAME
    it refuses to start rather than fall back to the public document bucket.

    Credentials: a key scoped to this bucket (PRIVATE_STORAGE_ACCESS_KEY_ID /
    PRIVATE_STORAGE_SECRET_ACCESS_KEY) is recommended; when unset, the
    document storage credentials are used.
    """

    def __init__(self):
        bucket = os.getenv("PRIVATE_STORAGE_BUCKET_NAME")
        if not bucket:
            raise ValueError("PRIVATE_STORAGE_BUCKET_NAME must name a private bucket")
        access_key = os.getenv("PRIVATE_STORAGE_ACCESS_KEY_ID")
        secret_key = os.getenv("PRIVATE_STORAGE_SECRET_ACCESS_KEY")
        if bool(access_key) != bool(secret_key):
            raise ValueError("Set both PRIVATE_STORAGE_ACCESS_KEY_ID and PRIVATE_STORAGE_SECRET_ACCESS_KEY, or neither")
        super().__init__(bucket=bucket, access_key=access_key, secret_key=secret_key)

    def upload(self, key: str, body: bytes, content_type: str) -> str:
        raise NotImplementedError("Private objects have no public URL; use presigned_get_url")
