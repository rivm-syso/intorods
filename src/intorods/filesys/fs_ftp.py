#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Thu May 25 11:00:00 2023

@author: jansser
Purpose: FTP filesystem implementation concrete classes using ftputil
"""

from datetime import datetime, timezone
import logging
import os
import stat
from typing import List, Optional

import ftputil
import ftputil.error

from intorods.filesys.fs_base import factory, FSBase, FSObjectBase

logger = logging.getLogger(__name__)


class FTPFSObject(FSObjectBase):
    """Concrete FSObjectBase implementation for FTP objects."""

    def __init__(self, fso: "FTPFS", path: str):
        super().__init__(fso, path)
        self.fso: "FTPFS" = fso
        self._stat_cache: Optional[stat.struct_stat] = None

    def _fetch_stat(self) -> stat.struct_stat:
        if self._stat_cache is None:
            self._stat_cache = self.fso.ftp.lstat(self.path)
        return self._stat_cache

    def filesize(self) -> int:
        return self._fetch_stat().st_size

    def isdir(self) -> bool:
        return stat.S_ISDIR(self._fetch_stat().st_mode)

    def isfile(self) -> bool:
        return not self.isdir()

    def accessible(self) -> bool:
        if self.isdir():
            try:
                self.fso.ftp.listdir(self.path)
                return True
            except Exception:
                return False
        else:
            try:
                with self.fso.ftp.open(self.path, "rb") as fo:
                    return fo.readable()
            except (IOError, ftputil.error.FTPOpenError):
                return False

    def open(self, mode: str):
        return self.fso.ftp.open(self.path, mode)

    def set_mtime(self, mtime: float):
        """Set mtime via raw MFMT FTP command (if supported by server)."""
        dt = datetime.fromtimestamp(mtime, tz=timezone.utc)
        formatted_time = dt.strftime("%Y%m%d%H%M%S")
        try:
            # MFMT syntax: MFMT <time> <path>
            session = self.fso.ftp._session
            session.voidcmd(f"MFMT {formatted_time} {self.path}")
            self._stat_cache = None  # Invalidate stat cache
        except Exception as e:
            logger.warning(f"Could not set mtime on {self.path} via MFMT: {e}")

    def utc_mtime(self) -> float:
        return self._fetch_stat().st_mtime


class FTPFS(FSBase):
    """Concrete FSBase implementation for FTP filesystems via ftputil."""

    def __init__(
        self, hostname: str = "", user: str = "anonymous", password: str = "me@domain.com", port: int = 21
    ):
        super().__init__(supportsopen=True)
        self.hostname = hostname
        self.user = user
        self.password = password
        self.port = port
        self.ftp: Optional[ftputil.FTPHost] = None
        self.connect()

    def connect(self):
        """Establish or re-establish FTP session."""
        if self.ftp is not None:
            self.cleanup()

        self.ftp = ftputil.FTPHost(
            self.hostname, self.user, self.password, port=self.port
        )
        try:
            self.ftp.synchronize_times()
        except Exception as e:
            logger.debug(f"FTP time synchronization skipped: {e}")

    def refresh(self):
        """Reconnect to FTP server if connection timed out."""
        try:
            self.ftp.pwd()
        except Exception:
            logger.info("FTP session timed out. Reconnecting...")
            self.connect()

    def cleanup(self):
        if self.ftp is not None:
            try:
                self.ftp.close()
            except Exception:
                pass
            self.ftp = None

    @classmethod
    def create_instance(cls, **kwargs) -> "FTPFS":
        return cls(**kwargs)

    def fileexists(self, path: str) -> bool:
        return self.ftp.path.isfile(path)

    def folderexists(self, path: str) -> bool:
        return self.ftp.path.isdir(path)

    def _getfile(self, path: str) -> FTPFSObject:
        return FTPFSObject(self, path)

    def ls(self, path: str, skip_inaccessible: bool = False) -> List[FTPFSObject]:
        self.refresh()
        result = []
        for name in self.ftp.listdir(path):
            fullpath = os.path.join(path, name).replace("\\", "/")
            try:
                obj = self.getfile(fullpath)
                result.append(obj)
            except Exception as e:
                logger.error( f"While listing {path} encountered Exception {e}" )
                if not skip_inaccessible:
                    raise e
        return result

    def mkdir(self, path: str, parents: bool = False):
        self.refresh()
        if parents:
            self.ftp.makedirs(path)
        else:
            self.ftp.mkdir(path)

    def open(self, path: str, mode: str):
        self.refresh()
        return self.ftp.open(path, mode)

    def deletefile(self, path: str):
        self.refresh()
        self.ftp.remove(path)
        self.invalidate_cache_entry(path)

    def createfile(self, path: str):
        self.refresh()
        return self.ftp.open(path, "wb")


# Register FTP filesystem factory
factory.register(
    "ftp",
    FTPFS.create_instance,
    "hostname=<host>,user=<user>,password=<pass>,port=21",
)