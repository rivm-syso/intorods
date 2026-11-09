#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Wed May  8 10:25:59 2019

@author: Erwin van Wieringen
Purpose: Local filesystem implementation concrete classes
"""

import glob
import math
import os
from typing import List, Optional

from intorods.filesys.fs_base import (
    factory,
    FSBase,
    FSObjectBase,
)


class LocalFSObject(FSObjectBase):
    """Concrete FSObject implementation for local OS files and directories."""

    def __init__(self, fso: "LocalFS", path: str):
        super().__init__(fso, path)
        self._stat_cache: Optional[os.stat_result] = None

    def refresh_stat(self) -> os.stat_result:
        """Fetch and cache fresh stat data for this path."""
        self._stat_cache = os.stat(self.path)
        return self._stat_cache

    @property
    def stat(self) -> os.stat_result:
        if self._stat_cache is None:
            self.refresh_stat()
        return self._stat_cache

    def filesize(self) -> int:
        return self.stat.st_size

    def isdir(self) -> bool:
        return os.path.isdir(self.path)

    def isfile(self) -> bool:
        return os.path.isfile(self.path)

    def accessible(self) -> bool:
        if self.isdir():
            return os.access(self.path, os.X_OK)
        return os.access(self.path, os.R_OK)

    def open(self, mode: str):
        """Open and return a fresh file handle."""
        return open(self.path, mode)

    def utc_mtime(self) -> int:
        return math.floor(self.stat.st_mtime)

    def set_mtime(self, mtime: float):
        os.utime(self.path, (mtime, mtime))
        self.refresh_stat()


class LocalFS(FSBase):
    """Concrete FSBase implementation for local disk filesystem operations."""

    def __init__(self):
        super().__init__(supportsopen=True)

    @classmethod
    def create_instance(cls, **kwargs) -> "LocalFS":
        return cls()

    def createfile(self, path: str):
        return open(path, "wb")

    def fileexists(self, path: str) -> bool:
        return os.path.isfile(path)

    def folderexists(self, path: str) -> bool:
        return os.path.isdir(path)

    def _getfile(self, path: str) -> LocalFSObject:
        return LocalFSObject(self, path)

    def ls(self, path: str, skip_inaccessible: bool = False) -> List[LocalFSObject]:
        result = []
        for entry in os.listdir(path):
            fullpath = os.path.join(path, entry)
            try:
                ff = self.getfile(fullpath)
                result.append(ff)
            except Exception as e:
                if not skip_inaccessible:
                    raise e
        return result

    def glob(self, path: str) -> List[str]:
        return glob.glob(str(path))

    def mkdir(self, path: str, parents: bool = False):
        if parents:
            os.makedirs(path, exist_ok=True)
        else:
            os.mkdir(path)

    def open(self, path: str, mode: str):
        return open(path, mode)

    def deletefile(self, path: str):
        os.remove(path)
        self.invalidate_cache_entry(path)


# Register local filesystem with factory
factory.register("local", LocalFS.create_instance, "Local OS Filesystem")