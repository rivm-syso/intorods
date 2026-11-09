#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Tue May  7 12:14:23 2019

@author: Erwin van Wieringen
Purpose: iRODS filesystem implementation concrete classes using python-irodsclient
"""

import base64
import calendar as cal
import logging
import math
import os
import re
from typing import Any, Dict, List, Optional

import irods.keywords as kw
from irods.column import Criterion
from irods.exception import CATALOG_ALREADY_HAS_ITEM_BY_THAT_NAME
from irods.models import Collection, CollectionMeta, DataObject
from irods.session import iRODSSession

from intorods.filesys.fs_base import (
    factory,
    FSBase,
    FSObjectBase,
)

logger = logging.getLogger(__name__)


def utc2local(utc: float) -> float:
    """Convert UTC epoch seconds to local time epoch timestamp."""
    import time

    return time.mktime(time.localtime(utc))


class IRODSFileObject(FSObjectBase):
    """Concrete FSObjectBase implementation for iRODS DataObjects."""

    def __init__(self, fso: "IRODSFS", path: str):
        super().__init__(fso, path)
        self.fso: "IRODSFS" = fso
        self._irods_object: Optional[DataObject] = None

    def refresh(self):
        """Fetch fresh DataObject reference from iRODS catalog."""
        self._irods_object = self.fso.irods_session.data_objects.get(self.path)

    @property
    def irods_object(self) -> DataObject:
        if self._irods_object is None:
            self.refresh()
        return self._irods_object

    def isdir(self) -> bool:
        return False

    def isfile(self) -> bool:
        return True

    def calculate_checksum(self) -> str:
        """Return SHA-256 hex checksum using iRODS catalog hash when available."""
        cs = self.irods_object.checksum
        if cs is None or not cs.startswith("sha2:"):
            return super().calculate_checksum()
        
        # Parse standard iRODS sha2: base64-encoded checksum
        sha2_base64 = cs.split(":", 1)[1]
        return base64.b64decode(sha2_base64).hex()

    def filesize(self) -> int:
        return self.irods_object.size

    def open(self, mode: str):
        options = {}
        if self.fso.resource:
            options[kw.RESC_NAME_KW] = self.fso.resource
        return self.fso.irods_session.data_objects.open(self.path, mode[:1], **options)

    def set_mtime(self, mtime: float):
        new_time = utc2local(mtime)
        self.fso.irods_session.data_objects.modDataObjMeta(
            {"objPath": self.path}, {"dataModify": round(new_time)}
        )
        self.refresh()

    def utc_mtime(self) -> int:
        mtime = cal.timegm(self.irods_object.modify_time.timetuple())
        return math.floor(mtime)


class IRODSFolderObject(FSObjectBase):
    """Concrete FSObjectBase implementation for iRODS Collections."""

    def __init__(self, fso: "IRODSFS", path: str):
        super().__init__(fso, path)
        self.fso: "IRODSFS" = fso
        self._irods_object: Optional[Collection] = None

    def refresh(self):
        self._irods_object = self.fso.irods_session.collections.get(self.path)

    @property
    def irods_object(self) -> Collection:
        if self._irods_object is None:
            self.refresh()
        return self._irods_object

    def filesize(self) -> int:
        return 0

    def isdir(self) -> bool:
        return True

    def isfile(self) -> bool:
        return False

    def accessible(self) -> bool:
        try:
            self.fso.irods_session.collections.get(self.path)
            return True
        except Exception:
            return False

    def removemeta(self, name: str):
        for m in self.irods_object.metadata.get_all(name):
            self.irods_object.metadata.remove(m)

    def setmeta(self, name: str, value: str, units: str = ""):
        try:
            self.irods_object.metadata.add(name, value, units)
        except (CATALOG_ALREADY_HAS_ITEM_BY_THAT_NAME, Exception) as e:
            logger.debug(f"Metadata add ignored for {name}: {e}")

    def replaceorsetmeta(self, name: str, value: str):
        self.removemeta(name)
        self.setmeta(name, value)

    def getmeta(self, name: str) -> str:
        meta_item = self.irods_object.metadata.get_one(name)
        return meta_item.value if meta_item else ""

    def getorsetmeta(self, name: str, default: str) -> str:
        if not self.irods_object.metadata.get_all(name):
            self.setmeta(name, default, "")
        return self.getmeta(name)

    def utc_mtime(self) -> int:
        mtime = cal.timegm(self.irods_object.modify_time.timetuple())
        return math.floor(mtime)

    def open(self, mode: str):
        """Opening a directory handle is not supported."""
        raise IsADirectoryError(f"Cannot open directory collection '{self.path}'")

    def set_mtime(self, mtime: float):
        """Directory modification time updates are not supported by iRODS collections."""
        logger.warning(
            f"set_mtime called on collection '{self.path}', but iRODS collection timestamps cannot be updated directly."
        )

class IRODSFS(FSBase):
    """Concrete FSBase implementation for iRODS grid storage."""

    def __init__(
        self,
        resource: str = "",
        timeout: Optional[int] = None,
        authfile: Optional[str] = None,
        **kwargs,
    ):
        super().__init__(supportsopen=True)

        if authfile:
            if not os.path.isfile(authfile):
                raise FileNotFoundError(f"iRODS authentication file not found: {authfile}")
            session_params = {"irods_env_file": authfile}
        else:
            env_file = os.environ.get(
                "IRODS_ENVIRONMENT_FILE",
                os.path.expanduser("~/.irods/irods_environment.json"),
            )
            session_params = {"irods_env_file": env_file}

        self.irods_session = iRODSSession(**session_params)
        if timeout:
            self.irods_session.connection_timeout = int(timeout)

        self.resource = resource

    def cleanup(self):
        if hasattr(self, "irods_session") and self.irods_session:
            try:
                self.irods_session.cleanup()
            except Exception:
                pass
            self.irods_session = None

    def __del__(self):
        self.cleanup()

    @classmethod
    def create_instance(cls, **kwargs) -> "IRODSFS":
        return cls(**kwargs)

    def ls(self, path: str, skip_inaccessible: bool = False) -> List[FSObjectBase]:
        result = []
        try:
            coll = self.irods_session.collections.get(path)
            for subcoll in coll.subcollections:
                result.append(IRODSFolderObject(self, subcoll.path))
            for entry in coll.data_objects:
                result.append(self.getfile(entry.path))
        except Exception as e:
            if not skip_inaccessible:
                raise e
        return result

    def lsdirnames(self, path: str) -> List[str]:
        q = self.irods_session.query(Collection).filter(
            Criterion("=", Collection.parent_name, os.path.abspath(path))
        )
        return [os.path.basename(r[Collection.name]) for r in q]

    def lsfilenames(self, path: str) -> List[str]:
        q = self.irods_session.query(DataObject).filter(
            Criterion("=", Collection.name, os.path.abspath(path))
        )
        return [r[DataObject.name] for r in q]

    def fileexists(self, path: str) -> bool:
        base, file = self._pathsplit(path)
        query = (
            self.irods_session.query(Collection.name, DataObject.name)
            .filter(Criterion("=", Collection.name, base))
            .filter(Criterion("=", DataObject.name, file))
        )
        return bool(list(query.get_results()))

    def folderexists(self, path: str) -> bool:
        query = self.irods_session.query(Collection.name).filter(
            Criterion("=", Collection.name, path)
        )
        return bool(list(query.get_results()))

    def findfolder(self, name: str, meta: Optional[List[Dict[str, Any]]] = None) -> List[IRODSFolderObject]:
        meta = meta or []
        result = []
        query = self.irods_session.query(Collection.name).filter(
            Criterion("like", Collection.name, f"%/{name}")
        )
        for m in meta:
            query = query.filter(
                Criterion("=", CollectionMeta.name, m["field"])
            ).filter(Criterion(m["op"], CollectionMeta.value, m["value"]))

        for coll in query.get_results():
            collname = coll[Collection.name]
            if not re.match(r"^/[^/]+/trash/.*", collname):
                result.append(IRODSFolderObject(self, collname))
        return result

    def _getfile(self, path: str) -> IRODSFileObject:
        return IRODSFileObject(self, path)

    def getfolder(self, path: str) -> IRODSFolderObject:
        return IRODSFolderObject(self, path)

    def mkdir(self, path: str, parents: bool = False) -> IRODSFolderObject:
        if parents:
            parentdir, _ = os.path.split(path)
            if parentdir and not self.folderexists(parentdir):
                self.mkdir(parentdir, parents=True)
        self.irods_session.collections.create(path)
        return IRODSFolderObject(self, path)

    def createfile(self, path: str):
        options = {}
        if self.resource:
            options[kw.DEST_RESC_NAME_KW] = self.resource
        return self.irods_session.data_objects.open(path, "w", create=True, **options)

    def deletefile(self, path: str):
        self.irods_session.data_objects.unlink(path, force=True)
        self.invalidate_cache_entry(path)

    def open(self, path: str, mode: str):
        options = {}
        if self.resource:
            options[kw.DEST_RESC_NAME_KW] = self.resource
        return self.irods_session.data_objects.open(path, mode[:1], **options)


# Register iRODS filesystem with factory
factory.register(
    "irods",
    IRODSFS.create_instance,
    "resource=<dest resource>,timeout=<timeout>,authfile=<authfile>",
)