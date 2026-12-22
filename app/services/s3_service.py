from urllib.parse import unquote, urlparse

import boto3
from botocore.exceptions import ClientError

from app.config import settings
from app.config.logging import logger
from app.utils.hashing import hash_text


class S3ObjectNotFoundError(FileNotFoundError):
    """Raised when a resume URL points to an object that is absent from S3."""


class S3Service:
    def __init__(self):
        self.client = boto3.client(
            "s3",
            aws_access_key_id=settings.AWS_ACCESS_KEY,
            aws_secret_access_key=settings.AWS_SECRET_KEY,
            region_name=settings.AWS_REGION,
        )
        self.bucket = settings.AWS_BUCKET_NAME

    def download_file(self, resume_file_url: str) -> bytes:
        bucket, key = self._extract_location(
            resume_file_url,
            default_bucket=self.bucket,
        )
        try:
            response = self.client.get_object(Bucket=bucket, Key=key)
            return response["Body"].read()
        except ClientError as e:
            logger.error(
                f"[s3] failed to download bucket={bucket} key={key}: {e}"
            )
            error_code = e.response.get("Error", {}).get("Code")
            if error_code in {"NoSuchKey", "NotFound", "404"}:
                raise S3ObjectNotFoundError(
                    f"S3 object not found bucket={bucket} key={key}"
                ) from e
            raise

    def download_file_with_fingerprint(
        self, resume_file_url: str
    ) -> tuple[bytes, str]:
        bucket, key = self._extract_location(
            resume_file_url,
            default_bucket=self.bucket,
        )
        try:
            response = self.client.get_object(Bucket=bucket, Key=key)
            return response["Body"].read(), self._object_fingerprint(response)
        except ClientError as e:
            logger.error(
                f"[s3] failed to download bucket={bucket} key={key}: {e}"
            )
            error_code = e.response.get("Error", {}).get("Code")
            if error_code in {"NoSuchKey", "NotFound", "404"}:
                raise S3ObjectNotFoundError(
                    f"S3 object not found bucket={bucket} key={key}"
                ) from e
            raise

    def get_file_fingerprint(self, resume_file_url: str) -> str:
        bucket, key = self._extract_location(
            resume_file_url,
            default_bucket=self.bucket,
        )
        try:
            response = self.client.head_object(Bucket=bucket, Key=key)
            return self._object_fingerprint(response)
        except ClientError as e:
            logger.error(f"[s3] failed to inspect bucket={bucket} key={key}: {e}")
            error_code = e.response.get("Error", {}).get("Code")
            if error_code in {"NoSuchKey", "NotFound", "404"}:
                raise S3ObjectNotFoundError(
                    f"S3 object not found bucket={bucket} key={key}"
                ) from e
            raise

    @staticmethod
    def _object_fingerprint(response: dict) -> str:
        etag = response.get("ETag")
        last_modified = response.get("LastModified")
        content_length = response.get("ContentLength")
        if not etag or last_modified is None or content_length is None:
            raise ValueError("S3 object response is missing fingerprint metadata")
        return hash_text(
            f"{etag.strip(chr(34))}|{last_modified.isoformat()}|{content_length}"
        )

    @staticmethod
    def _extract_key(resume_file_url: str) -> str:
        _, key = S3Service._extract_location(
            resume_file_url,
            default_bucket="",
        )
        return key

    @staticmethod
    def _extract_location(
        resume_file_url: str,
        *,
        default_bucket: str,
    ) -> tuple[str, str]:
        value = resume_file_url.strip()
        if not value:
            raise ValueError("Resume file URL or S3 key must not be empty.")

        parsed = urlparse(value)
        bucket = default_bucket
        key_path = value
        is_url = parsed.scheme.lower() in ("s3", "http", "https")

        if parsed.scheme.lower() == "s3":
            bucket = parsed.netloc or default_bucket
            key_path = parsed.path
        elif parsed.scheme.lower() in ("http", "https"):
            host = (parsed.hostname or "").lower()
            key_path = parsed.path
            if host == "s3.amazonaws.com" or host.startswith(
                ("s3.", "s3-")
            ):
                path_parts = key_path.lstrip("/").split("/", 1)
                if len(path_parts) == 2:
                    bucket, key_path = path_parts
            elif host.endswith(("amazonaws.com", "amazonaws.com.cn")):
                for marker in (".s3.", ".s3-"):
                    if marker in host:
                        bucket = host.split(marker, 1)[0]
                        break

        key = (
            unquote(key_path.lstrip("/"))
            if is_url
            else value
        )
        if not key:
            raise ValueError("Resume URL does not contain an S3 object key.")
        return bucket, key