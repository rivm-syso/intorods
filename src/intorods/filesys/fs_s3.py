#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import io
import logging
import os
import time
from typing import List, Optional

import boto3
from botocore.exceptions import ClientError

from .fs_base import FSBase, FSObjectBase, factory

logger = logging.getLogger(__name__)


class S3FileObject(FSObjectBase):
    """File object representation for Amazon S3 objects."""

    def __init__(self, fso: "FSS3", path: str):
        super().__init__(fso, path)
        self.fso: "FSS3" = fso
        self.bucket_name = fso.bucket_name
        self.key = path.lstrip("/")
        self._head_data = None

    def _fetch_head(self):
        if self._head_data is None:
            self._head_data = self.fso.s3_client.head_object(
                Bucket=self.bucket_name, Key=self.key
            )
        return self._head_data

    def filesize(self) -> int:
        return self._fetch_head()["ContentLength"]

    def utc_mtime(self) -> int:
        last_modified = self._fetch_head()["LastModified"]
        return int(last_modified.timestamp())

    def accessible(self) -> bool:
        try:
            self._fetch_head()
            return True
        except ClientError:
            return False

    def isdir(self) -> bool:
        return False

    def isfile(self) -> bool:
        return True

    def open(self, mode: str = "rb"):
        """Return a file-like stream for reading or writing to S3."""
        if "r" in mode:
            response = self.fso.s3_client.get_object(
                Bucket=self.bucket_name, Key=self.key
            )
            return response["Body"]
        elif "w" in mode or "a" in mode:
            return S3WriteStream(self.fso.s3_client, self.bucket_name, self.key)
        else:
            raise ValueError(f"Unsupported mode '{mode}' for S3 file handle")

    def copyto(self, destfs: FSBase, destpath: str):
        """Copy file from S3 to destination filesystem."""
        if hasattr(destfs, "s3_client") and getattr(destfs, "bucket_name", None):
            # Server-side S3 copy
            dest_key = destpath.lstrip("/")
            copy_source = {"Bucket": self.bucket_name, "Key": self.key}
            destfs.s3_client.copy(copy_source, destfs.bucket_name, dest_key)
        else:
            # Stream download to target destination
            with self.open("rb") as src_stream:
                dfile = destfs.getfile(destpath)
                with dfile.open("wb") as dst_stream:
                    while chunk := src_stream.read(8192 * 1024):
                        dst_stream.write(chunk)

    def set_mtime(self, mtime: float):
        """S3 object modification time cannot be directly modified."""
        logger.debug(
            f"set_mtime called on S3 object '{self.key}', but S3 timestamps are system-managed."
        )


class S3WriteStream(io.BytesIO):
    """Buffer stream that uploads content to S3 upon close."""

    def __init__(self, s3_client, bucket: str, key: str):
        super().__init__()
        self.s3_client = s3_client
        self.bucket = bucket
        self.key = key

    def close(self):
        self.seek(0)
        self.s3_client.upload_fileobj(self, self.bucket, self.key)
        super().close()


class S3FolderObject(FSObjectBase):
    """Folder (prefix) object representation for S3."""

    def __init__(self, fso: "FSS3", path: str):
        super().__init__(fso, path)
        self.fso: "FSS3" = fso
        self.prefix = path.lstrip("/").rstrip("/") + "/" if path.strip("/") else ""

    def isdir(self) -> bool:
        return True

    def isfile(self) -> bool:
        return False

    def filesize(self) -> int:
        return 0

    def utc_mtime(self) -> int:
        return int(time.time())

    def accessible(self) -> bool:
        return True

    def open(self, mode: str):
        raise IsADirectoryError(f"Cannot open directory prefix '{self.path}'")

    def set_mtime(self, mtime: float):
        pass


class FSS3(FSBase):
    """Filesystem interface implementation for Amazon S3 / S3-compatible APIs."""

    def __init__(
        self,
        bucket_name: str,
        aws_access_key_id: Optional[str] = None,
        aws_secret_access_key: Optional[str] = None,
        region_name: Optional[str] = None,
        endpoint_url: Optional[str] = None,
        **kwargs,
    ):
        super().__init__()
        self.bucket_name = bucket_name
        session = boto3.session.Session()

        client_kwargs = {}
        if aws_access_key_id and aws_secret_access_key:
            client_kwargs["aws_access_key_id"] = aws_access_key_id
            client_kwargs["aws_secret_access_key"] = aws_secret_access_key
        if region_name:
            client_kwargs["region_name"] = region_name
        if endpoint_url:
            client_kwargs["endpoint_url"] = endpoint_url

        self.s3_client = session.client("s3", **client_kwargs)

    def getfile(self, path: str) -> S3FileObject:
        return S3FileObject(self, path)

    def getfolder(self, path: str) -> S3FolderObject:
        return S3FolderObject(self, path)

    def fileexists(self, path: str) -> bool:
        return self.getfile(path).accessible()

    def folderexists(self, path: str) -> bool:
        prefix = path.lstrip("/").rstrip("/") + "/" if path.strip("/") else ""
        response = self.s3_client.list_objects_v2(
            Bucket=self.bucket_name, Prefix=prefix, MaxKeys=1
        )
        return "Contents" in response or "CommonPrefixes" in response or prefix == ""

    def mkdir(self, path: str, parents: bool = True) -> S3FolderObject:
        """Create empty folder marker in S3."""
        prefix = path.lstrip("/").rstrip("/") + "/"
        if prefix != "/":
            self.s3_client.put_object(Bucket=self.bucket_name, Key=prefix)
        return self.getfolder(path)

    def deletefile(self, path: str):
        key = path.lstrip("/")
        self.s3_client.delete_object(Bucket=self.bucket_name, Key=key)
        self.invalidate_cache_entry(path)

    def lsdirnames(self, path: str) -> List[str]:
        prefix = path.lstrip("/").rstrip("/") + "/" if path.strip("/") else ""
        paginator = self.s3_client.get_paginator("list_objects_v2")
        dir_names = set()

        for page in paginator.paginate(
            Bucket=self.bucket_name, Prefix=prefix, Delimiter="/"
        ):
            for common_prefix in page.get("CommonPrefixes", []):
                p_str = common_prefix.get("Prefix", "").rstrip("/")
                dir_names.add(os.path.basename(p_str))

        return list(dir_names)

    def lsfilenames(self, path: str) -> List[str]:
        prefix = path.lstrip("/").rstrip("/") + "/" if path.strip("/") else ""
        paginator = self.s3_client.get_paginator("list_objects_v2")
        file_names = []

        for page in page_iterator if 'page_iterator' in locals() else paginator.paginate(
            Bucket=self.bucket_name, Prefix=prefix, Delimiter="/"
        ):
            for obj in page.get("Contents", []):
                key = obj.get("Key", "")
                if key != prefix and not key.endswith("/"):
                    file_names.append(os.path.basename(key))

        return file_names

    def cleanup(self):
        """Close S3 client connections."""
        self.s3_client.close()


# Register S3 provider with filesystem factory
factory.register(
    "s3",
    FSS3,
    "bucket_name=<bucket>,aws_access_key_id=<key>,aws_secret_access_key=<secret>,region_name=<region>[,endpoint_url=<url>]"
)