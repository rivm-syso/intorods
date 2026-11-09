#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Wed Jun 19 16:08:06 2019

@author: Erwin van Wieringen
Purpose: Password-authenticated SFTP filesystem implementation using Paramiko
"""

import hashlib
import logging
import posixpath
import stat
import warnings
from typing import List, Optional

from cryptography.utils import CryptographyDeprecationWarning

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", category=CryptographyDeprecationWarning)
    import paramiko

from intorods.filesys.fs_base import factory, fopen, FSBase, FSObjectBase

logger = logging.getLogger(__name__)


class SFTPFSObject(FSObjectBase):
    """Concrete FSObjectBase implementation for password-authenticated SFTP objects."""

    def __init__(self, fso: "SFTPFS", path: str):
        super().__init__(fso, path)
        self.fso: "SFTPFS" = fso
        self._lstat_cache: Optional[paramiko.SFTPAttributes] = None

    def _fetch_stat(self) -> paramiko.SFTPAttributes:
        if self._lstat_cache is None:
            self._lstat_cache = self.fso.sftp.lstat(self.path)
        return self._lstat_cache

    def calculate_checksum(self) -> str:
        """Calculate SHA-256 checksum over SFTP stream using binary mode."""
        buf_size = 1024 * 1024
        sha256 = hashlib.sha256()
        with fopen(self, "rb") as f:
            while True:
                data = f.read(buf_size)
                if not data:
                    break
                sha256.update(data)
        return sha256.hexdigest()

    def filesize(self) -> int:
        return self._fetch_stat().st_size

    def isfile(self) -> bool:
        return not self.isdir()

    def isdir(self) -> bool:
        return stat.S_ISDIR(self._fetch_stat().st_mode)

    def accessible(self) -> bool:
        if self.isdir():
            try:
                self.fso.sftp.listdir(self.path)
                return True
            except Exception:
                return False
        else:
            try:
                with self.fso.sftp.file(self.path, "r") as fo:
                    return fo.readable()
            except IOError:
                return False

    def open(self, mode: str):
        return self.fso.sftp.open(self.path, mode)

    def set_mtime(self, mtime: float):
        self.fso.sftp.utime(self.path, (mtime, mtime))
        self._lstat_cache = None

    def utc_mtime(self) -> float:
        return self._fetch_stat().st_mtime


class SFTPFS(FSBase):
    """Concrete FSBase implementation for password-authenticated SFTP remote operations."""

    def __init__(
        self,
        hostname: str = "",
        user: str = "",
        password: str = "",
        port: int = 22,
        **kwargs,
    ):
        super().__init__(supportsopen=True)
        self.hostname = hostname
        self.user = user
        self.password = password
        self.port = int(port)
        self.transport: Optional[paramiko.Transport] = None
        self.sftp: Optional[paramiko.SFTPClient] = None
        self.connect()

    def connect(self):
        """Establish Transport session and SFTP client."""
        if self.transport is not None or self.sftp is not None:
            self.cleanup()

        self.transport = paramiko.Transport((self.hostname, self.port))
        self.transport.connect(username=self.user, password=self.password)
        self.sftp = paramiko.SFTPClient.from_transport(self.transport)

    def refresh(self):
        """Re-establish transport session if disconnected."""
        if self.transport is None or not self.transport.is_active():
            logger.info("SFTP transport disconnected. Reconnecting...")
            self.connect()

    def cleanup(self):
        """Close SFTP client and underlying transport channel."""
        if self.sftp is not None:
            try:
                self.sftp.close()
            except Exception:
                pass
            self.sftp = None

        if self.transport is not None:
            try:
                self.transport.close()
            except Exception:
                pass
            self.transport = None

    def __del__(self):
        self.cleanup()

    @classmethod
    def create_instance(cls, **kwargs) -> "SFTPFS":
        return cls(**kwargs)

    def fileexists(self, path: str) -> bool:
        self.refresh()
        try:
            st = self.sftp.stat(path)
            return not stat.S_ISDIR(st.st_mode)
        except IOError:
            return False

    def folderexists(self, path: str) -> bool:
        self.refresh()
        try:
            st = self.sftp.stat(path)
            return stat.S_ISDIR(st.st_mode)
        except IOError:
            return False

    def _getfile(self, path: str) -> SFTPFSObject:
        return SFTPFSObject(self, path)

    def ls(self, path: str, skip_inaccessible: bool = False) -> List[SFTPFSObject]:
        self.refresh()
        result = []
        for name in self.sftp.listdir(path):
            fullpath = posixpath.join(path, name)
            try:
                obj = self.getfile(fullpath)
                result.append(obj)
            except Exception as e:
                if not skip_inaccessible:
                    raise e
        return result

    def lsfilenames(self, path: str) -> List[str]:
        self.refresh()
        return [
            name
            for name in self.sftp.listdir(path)
            if not stat.S_ISDIR(self.sftp.stat(posixpath.join(path, name)).st_mode)
        ]

    def mkdir(self, path: str, parents: bool = False):
        self.refresh()
        if parents:
            dirs_to_create = []
            current = posixpath.normalize(path)
            while current and current != "/":
                if self.folderexists(current):
                    break
                dirs_to_create.append(current)
                current = posixpath.dirname(current)

            for d in reversed(dirs_to_create):
                self.sftp.mkdir(d)
        else:
            self.sftp.mkdir(path)

    def open(self, path: str, mode: str):
        self.refresh()
        return self.sftp.open(path, mode)

    def createfile(self, path: str):
        self.refresh()
        return self.sftp.open(path, "wb")

    def deletefile(self, path: str):
        self.refresh()
        self.sftp.remove(path)
        self.invalidate_cache_entry(path)


# Register SFTP filesystem factory
factory.register(
    "sftp",
    SFTPFS.create_instance,
    "hostname=<hostname>,user=<username>,password=<password>",
)