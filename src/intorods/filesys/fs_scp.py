#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Wed Jun 19 16:08:06 2019

@author: Erwin van Wieringen
Purpose: SFTP/SCP filesystem implementation concrete classes using Paramiko
"""

import getpass
import hashlib
import logging
import os
import posixpath
import stat
import warnings
from typing import List, Optional

from cryptography.utils import CryptographyDeprecationWarning

with warnings.catch_warnings():
    warnings.filterwarnings("ignore", category=CryptographyDeprecationWarning)
    import paramiko

from intorods.filesys.fs_base import factory, FSBase, FSObjectBase, fopen

logger = logging.getLogger(__name__)


class SCPFSObject(FSObjectBase):
    """Concrete FSObjectBase implementation for SSH/SFTP objects."""

    def __init__(self, fso: "SCPFS", path: str):
        super().__init__(fso, path)
        self.fso: "SCPFS" = fso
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


class SCPFS(FSBase):
    """Concrete FSBase implementation for SFTP/SCP remote operations using Paramiko."""

    def __init__(
        self,
        hostname: str = "",
        user: str = "",
        private_key: Optional[str] = None,
        public_key: str = "",
        port: int = 22,
        **kwargs,
    ):
        super().__init__(supportsopen=True)
        self.hostname = hostname
        self.user = user if user else os.environ.get("USER", getpass.getuser())
        self.private_key = private_key
        self.port = int(port)
        self.ssh: Optional[paramiko.SSHClient] = None
        self.sftp: Optional[paramiko.SFTPClient] = None
        self.connect()

    def connect(self):
        """Establish SSH connection and SFTP client session."""
        if self.ssh is not None or self.sftp is not None:
            self.cleanup()

        self.ssh = paramiko.SSHClient()
        self.ssh.load_system_host_keys()
        self.ssh.set_missing_host_key_policy(paramiko.WarningPolicy())
        
        connect_kwargs = {
            "hostname": self.hostname,
            "username": self.user,
            "port": self.port,
        }
        if self.private_key:
            connect_kwargs["key_filename"] = self.private_key

        self.ssh.connect(**connect_kwargs)
        self.sftp = paramiko.SFTPClient.from_transport(self.ssh.get_transport())

    def refresh(self):
        """Re-establish connection if transport drops."""
        if (
            self.ssh is None
            or self.ssh.get_transport() is None
            or not self.ssh.get_transport().is_active()
        ):
            logger.info("SFTP session disconnected. Reconnecting...")
            self.connect()

    def cleanup(self):
        """Close SFTP session and underlying SSH connection."""
        if self.sftp is not None:
            try:
                self.sftp.close()
            except Exception:
                pass
            self.sftp = None

        if self.ssh is not None:
            try:
                self.ssh.close()
            except Exception:
                pass
            self.ssh = None

    def __del__(self):
        self.cleanup()

    @classmethod
    def create_instance(cls, **kwargs) -> "SCPFS":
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

    def _getfile(self, path: str) -> SCPFSObject:
        return SCPFSObject(self, path)

    def ls(self, path: str, skip_inaccessible: bool = False) -> List[SCPFSObject]:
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


# Register SFTP/SCP filesystem factory
factory.register(
    "scp",
    SCPFS.create_instance,
    "hostname=<hostname>,user=<username>,private_key=<private_key>",
)