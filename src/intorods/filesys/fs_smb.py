#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Fri Jan 17 09:12:30 2020

@author: Erwin van Wieringen
Purpose: SMB/CIFS filesystem implementation concrete classes using pysmb
"""

import logging
import io
import os
import posixpath
import socket
import tempfile
from typing import Any, List, Optional

from smb import smb_constants
from smb.SMBConnection import SMBConnection
from smb.smb_structs import OperationFailure

from intorods.filesys.fs_base import FSBase, FSObjectBase, factory

logger = logging.getLogger(__name__)


def myshortname() -> str:
    """Return local short hostname."""
    return socket.gethostname().split(".")[0]


def uxtowin(path: str) -> str:
    """Convert POSIX path separators to Windows backslashes."""
    return path.replace("/", "\\")


def wintoux(path: str) -> str:
    """Convert Windows backslashes to POSIX forward slashes."""
    return path.replace("\\", "/")

class SMBWriteStream(io.BytesIO):
    """Buffer stream that uploads content to an SMB share upon close."""

    def __init__(self, fso: "SMBFS", path: str):
        super().__init__()
        self.fso = fso
        self.path = path

    def close(self):
        if not self.closed:
            self.seek(0)
            conn = self.fso.get_smb_conn()
            conn.storeFile(self.fso.share, uxtowin(self.path), self)
            super().close()

class SMBFSObject(FSObjectBase):
    """Concrete FSObjectBase implementation for SMB share entries."""

    def __init__(self, fso: "SMBFS", path: str):
        super().__init__(fso, path)
        self.fso: "SMBFS" = fso
        self._attr_cache: Optional[Any] = None

    def refresh_attr(self):
        """Fetch fresh attributes for target SMB object."""
        self._attr_cache = self.fso.get_smb_conn().getAttributes(
            self.fso.share, uxtowin(self.path)
        )
        return self._attr_cache

    @property
    def attr(self):
        if self._attr_cache is None:
            self.refresh_attr()
        return self._attr_cache

    def copyto(self, dest_fs: FSBase, dest_path: str):
        """Download file directly into target filesystem file handle."""
        with dest_fs.createfile(dest_path) as destfile:
            self.fso.get_smb_conn().retrieveFile(
                self.fso.share, uxtowin(self.path), destfile
            )
        dest_fs.invalidate_cache_entry(dest_path)

    def open(self, mode: str):
        """Retrieve remote file to temporary buffer and return handle."""
        temp_file = tempfile.NamedTemporaryFile(mode="w+b", delete=True)
        self.fso.get_smb_conn().retrieveFile(
            self.fso.share, uxtowin(self.path), temp_file
        )
        temp_file.seek(0)
        return temp_file

    def filesize(self) -> int:
        return self.attr.file_size

    def isdir(self) -> bool:
        return bool(self.attr.file_attributes & smb_constants.ATTR_DIRECTORY)

    def isfile(self) -> bool:
        return not self.isdir()

    def utc_mtime(self) -> int:
        return int(self.attr.last_write_time // 1)
    
    def set_mtime(self, mtime: float):
        """Set the last modification time of the file or folder on the SMB share."""
        try:
            conn = self.fso.get_smb_conn()
            conn.setLastWriteTime(self.fso.share, uxtowin(self.path), mtime)
        except Exception as ex:
            logger.error(f"Failed to set mtime for SMB path '{self.path}': {ex}")

    def accessible(self) -> bool:
        """Check if the SMB file/folder object is accessible."""
        try:
            self.refresh_attr()
            return True
        except Exception:
            return False

class SMBFS(FSBase):
    """Concrete FSBase implementation for SMB/CIFS network shares via pysmb."""

    def __init__(
        self,
        server: str = "",
        share: str = "",
        nbserver: str = "",
        username: str = "",
        domain: str = "",
        password: str = "",
        port: int = 445,
        **kwargs,
    ):
        super().__init__(supportsopen=False)
        self.server = server
        self.share = share
        self.nbserver = nbserver or server.split(".")[0].upper()
        self.username = username
        self.password = password
        self.domain = domain
        self.port = int(port)
        self.smb_conn: Optional[SMBConnection] = None
        self.connect()

    def connect(self):
        """Establish SMB TCP session."""
        if self.smb_conn is not None:
            self.cleanup()

        client_name = myshortname()
        self.smb_conn = SMBConnection(
            self.username,
            self.password,
            client_name,
            self.nbserver,
            domain=self.domain,
            is_direct_tcp=(self.port == 445),
        )
        if not self.smb_conn.connect(self.server, self.port):
            self.smb_conn = None
            raise ConnectionError(f"Failed to connect to SMB server '{self.server}:{self.port}'")

    def get_smb_conn(self) -> SMBConnection:
        """Ensure an active SMB connection exists, reconnecting if needed."""
        if self.smb_conn is None:
            self.connect()
        return self.smb_conn

    def refresh(self):
        """Reconnect to SMB server."""
        self.connect()

    def cleanup(self):
        """Close active SMB connection."""
        if self.smb_conn is not None:
            try:
                self.smb_conn.close()
            except Exception:
                pass
            self.smb_conn = None

    def __del__(self):
        self.cleanup()

    def copyfrom(self, source, path: str):
        """Upload stream to target SMB path."""
        conn = self.get_smb_conn()
        conn.storeFile(self.share, uxtowin(path), source)

    def fileexists(self, path: str) -> bool:
        conn = self.get_smb_conn()
        try:
            attr = conn.getAttributes(self.share, uxtowin(path))
            return not bool(attr.file_attributes & smb_constants.ATTR_DIRECTORY)
        except OperationFailure:
            return False

    def folderexists(self, path: str) -> bool:
        conn = self.get_smb_conn()
        try:
            attr = conn.getAttributes(self.share, uxtowin(path))
            return bool(attr.file_attributes & smb_constants.ATTR_DIRECTORY)
        except OperationFailure:
            return False

    def _getfile(self, path: str) -> SMBFSObject:
        return SMBFSObject(self, path)

    def getfolder(self, path: str) -> SMBFSObject:
        """Return an SMBFSObject handle for a directory folder path."""
        return SMBFSObject(self, path)

    def ls(self, path: str, skip_inaccessible: bool = False) -> List[SMBFSObject]:
        conn = self.get_smb_conn()
        result = []
        try:
            entries = conn.listPath(self.share, uxtowin(path))
            for entry in entries:
                if entry.filename not in [".", ".."]:
                    fullpath = posixpath.join(path, entry.filename)
                    try:
                        obj = self.getfile(fullpath)
                        result.append(obj)
                    except Exception as e:
                        if not skip_inaccessible:
                            raise e
        except OperationFailure as e:
            if not skip_inaccessible:
                raise e
        return result

    def lsdirnames(self, path: str) -> List[str]:
        conn = self.get_smb_conn()
        result = []
        entries = conn.listPath(
            self.share,
            uxtowin(path),
            search=smb_constants.SMB_FILE_ATTRIBUTE_DIRECTORY,
        )
        for entry in entries:
            if entry.filename not in [".", ".."] and (entry.file_attributes & smb_constants.ATTR_DIRECTORY):
                result.append(entry.filename)
        return result

    def lsfilenames(self, path: str) -> List[str]:
        conn = self.get_smb_conn()
        result = []
        entries = conn.listPath(self.share, uxtowin(path))
        for entry in entries:
            if entry.filename not in [".", ".."] and not (entry.file_attributes & smb_constants.ATTR_DIRECTORY):
                result.append(entry.filename)
        return result

    def mkdir(self, path: str, parents: bool = False):
        conn = self.get_smb_conn()
        if parents:
            parentdir, _ = os.path.split(path)
            if parentdir and not self.folderexists(parentdir):
                self.mkdir(parentdir, parents=True)
        conn.createDirectory(self.share, uxtowin(path))

    def createfile(self, path: str) -> SMBWriteStream:
        """Create a new writable SMB stream for the given path."""
        self.invalidate_cache_entry(path)
        return SMBWriteStream(self, path)

    def deletefile(self, path: str):
        conn = self.get_smb_conn()
        conn.deleteFiles(self.share, uxtowin(path))
        self.invalidate_cache_entry(path)

    def open(self, path: str, mode: str):
        raise NotImplementedError("Direct streaming open is not supported by SMBFS; use copyto/copyfrom.")


# Register SMB filesystem factory
factory.register(
    "smb",
    SMBFS,
    "server=<server>, share=<share>, nbserver=<netbios_name>, username=<user>, domain=<domain>, password=<password>",
)