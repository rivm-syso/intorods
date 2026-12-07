"""
Created on Mon May  6 14:28:12 2019
@author: Erwin van Wieringen
Purpose: Abstract filesystem base class
"""

import fnmatch
import hashlib
import logging
import os
import shutil
from abc import ABC, abstractmethod
from contextlib import contextmanager
from typing import Dict, List, Optional, Tuple

BUF_SIZE = 1024 * 1024 * 4

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


class FSFactory:
    """Factory class for registering and creating filesystem instances."""

    def __init__(self):
        self._fs_creators = {}
        self._option_text = {}

    def register(self, name: str, creator, option_text: str):
        self._fs_creators[name] = creator
        self._option_text[name] = option_text

    def create_fs(self, name: str, **params) -> "FSBase":
        if name not in self._fs_creators:
            raise KeyError(f"Filesystem '{name}' is not registered.")
        creator = self._fs_creators[name]
        return creator(**params)

    def get_registered_fs(self) -> Dict[str, str]:
        """Return registered filesystems as a mapping of name -> description."""
        return dict(self._option_text)

    def format_list(self) -> str:
        """Format registered filesystems as a printable string table."""
        lines = [f"{'Filesystem':<12} {'Options':<40}", "=" * 55]
        for name, opts in self._option_text.items():
            lines.append(f"{name:<12} {opts:<40}")
        return "\n".join(lines)


factory = FSFactory()


class FSObjectBase(ABC):
    """Abstract base class representing a single object (file or directory) in a filesystem."""

    def __init__(self, fso: "FSBase", path: str):
        self.fso = fso
        self.path = path
        self._checksum: Optional[str] = None

    @abstractmethod
    def isdir(self) -> bool:
        pass

    @abstractmethod
    def isfile(self) -> bool:
        pass

    def accessible(self) -> bool:
        """Test if the object can be opened for reading."""
        try:
            with fopen(self, "r"):
                return True
        except Exception:
            return False

    def calculate_checksum(self) -> str:
        """Calculate the SHA-256 checksum of the object."""
        sha256 = hashlib.sha256()
        with fopen(self, "rb") as f:
            while True:
                data = f.read(BUF_SIZE)
                if not data:
                    break
                sha256.update(data)
        return sha256.hexdigest()

    @property
    def checksum(self) -> str:
        if self._checksum is None:
            self._checksum = self.calculate_checksum()
        return self._checksum

    @checksum.setter
    def checksum(self, cs: str):
        self._checksum = cs

    def compare_to(self, other: "FSObjectBase", compare_checksums: bool = True) -> bool:
        """Compare this file object to another using checksum or size + mtime."""
        if compare_checksums:
            return self.checksum == other.checksum
        return (
            self.filesize() == other.filesize()
            and self.utc_mtime() == other.utc_mtime()
        )

    def copyto(self, dest_fs: "FSBase", dest_path: str):
        """Copy this file to a target path on a destination filesystem."""
        with fopen(self, "rb") as source_fp:
            dest_fp = dest_fs.createfile(dest_path)
            try:
                shutil.copyfileobj(source_fp, dest_fp, BUF_SIZE)
            finally:
                dest_fp.close()
        dest_fs.invalidate_cache_entry(dest_path)

    @abstractmethod
    def filesize(self) -> int:
        pass

    @abstractmethod
    def open(self, mode: str):
        """Open a file handle for this object."""
        pass

    def shortname(self) -> str:
        return self.path.split("/")[-1]

    @abstractmethod
    def utc_mtime(self) -> float:
        pass

    @abstractmethod
    def set_mtime(self, mtime: float):
        """Set the modification time of this object."""
        pass


@contextmanager
def fopen(fso: FSObjectBase, mode: str):
    """Context manager wrapper around fsobject.open()."""
    fp = fso.open(mode)
    try:
        yield fp
    finally:
        fp.close()


class FSBase(ABC):
    """Abstract base class representing a filesystem."""

    def __init__(self, supportsopen: bool = False):
        self.supportsopen = supportsopen
        self.files: Dict[str, FSObjectBase] = {}

    def refresh(self):
        """Reconnect or re-evaluate state for connection-based filesystems."""
        pass

    def cleanup(self):
        """Clean up filesystem resources."""
        pass

    def invalidate_cache(self):
        self.files = {}

    def invalidate_cache_entry(self, path: str):
        self.files.pop(path, None)

    @abstractmethod
    def ls(self, path: str, skip_inaccessible: bool = False) -> List[FSObjectBase]:
        pass

    def lsdirnames(self, path: str) -> List[str]:
        return [entry.shortname() for entry in self.ls(path) if entry.isdir()]

    def lsfilenames(self, path: str) -> List[str]:
        return [entry.shortname() for entry in self.ls(path) if not entry.isdir()]

    def lsdirs(self, path: str, skip_inaccessible: bool = False) -> List[FSObjectBase]:
        if skip_inaccessible:
            return [
                entry
                for entry in self.ls(path, skip_inaccessible=True)
                if entry.isdir() and entry.accessible()
            ]
        return [entry for entry in self.ls(path) if entry.isdir()]

    def _pathsplit(self, path: str) -> Tuple[str, str]:
        spath = path.split("/")
        base = "/" + "/".join(spath[1:-1])
        return base, spath[-1]

    @abstractmethod
    def fileexists(self, path: str) -> bool:
        pass

    def glob(self, path: str) -> List[str]:
        head, tail = os.path.split(path)
        return [
            os.path.join(head, filename)
            for filename in self.lsfilenames(head)
            if fnmatch.fnmatch(filename, tail)
        ]

    def foldermtime(self, path: str) -> float:
        mtime = 0.0
        for entry in self.ls(path):
            if entry.isdir() and entry.shortname() not in [".", ".."]:
                mtime = max(mtime, self.foldermtime(entry.path))
            else:
                mtime = max(mtime, entry.utc_mtime())
        return mtime

    @abstractmethod
    def folderexists(self, path: str) -> bool:
        pass

    @abstractmethod
    def _getfile(self, path: str) -> FSObjectBase:
        pass

    def getfile(self, path: str) -> FSObjectBase:
        if path not in self.files:
            self.files[path] = self._getfile(path)
        return self.files[path]

    def getfolder(self, path: str) -> FSObjectBase:
        return self.getfile(path)

    @abstractmethod
    def mkdir(self, path: str, parents: bool = False):
        pass

    @abstractmethod
    def createfile(self, path: str):
        """Create a new file handle at target path."""
        pass

    @abstractmethod
    def deletefile(self, path: str):
        """Delete file at target path."""
        pass

    def copyfrom(self, source_fp, dest_path: str):
        """Fallback stream writer for filesystems that do not support open()."""
        raise NotImplementedError(
            f"copyfrom is not implemented for {self.__class__.__name__}"
        )

    def syncfolderto(self, sourcepath: str, destfs: "FSBase", destpath: str) -> int:
        """Recursively synchronize files from sourcepath to destpath on destfs."""
        logger.debug(f"sync_folder {sourcepath} to {destpath}")
        copy_counter = 0

        if not destfs.folderexists(destpath):
            destfs.mkdir(destpath)

        for entry in self.ls(sourcepath):
            destfile = os.path.join(destpath, entry.shortname())
            if entry.isdir():
                if entry.shortname() not in [".", ".."]:
                    copy_counter += self.syncfolderto(entry.path, destfs, destfile)
            else:
                should_copy = False
                if not destfs.fileexists(destfile):
                    logger.debug("Destination not found")
                    should_copy = True
                elif not entry.compare_to(destfs.getfile(destfile)):
                    logger.debug("Comparison failed")
                    should_copy = True

                if should_copy:
                    logger.debug(f"Copy {entry.path} to {destfile}")
                    copy_counter += 1
                    if destfs.supportsopen:
                        entry.copyto(destfs, destfile)
                    elif self.supportsopen:
                        with entry.open("rb") as fp_source:
                            destfs.copyfrom(fp_source, destfile)
                    else:
                        raise RuntimeError(
                            f"Cannot copy {entry.shortname()} to {destfile}: "
                            "neither source nor destination supports open operations."
                        )

                    destfs.getfile(destfile).set_mtime(entry.utc_mtime())

        return copy_counter