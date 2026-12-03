#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Mon May  6 14:28:12 2019

@author: Erwin van Wieringen
Purpose: Command-line entry point for intorods replication workflow with graceful signal handling
"""

import argparse
import json
import logging
import os
import re
import signal
import sys
import time
from typing import Any, Dict, List, Optional

import irods.exception as irods_ex
import yaml
from jsonschema import ValidationError, validate

import intorods.filesys.fs_ftp
import intorods.filesys.fs_irods
import intorods.filesys.fs_local
import intorods.filesys.fs_scp
import intorods.filesys.fs_sftp

from .filesys.fs_base import factory
from .filesys.fs_smb import wintoux
from .filesys.loghandlers import log_to_stdout, log_to_syslog
from .filesys.sync import sync

root_logger = logging.getLogger()
logger = logging.getLogger(__name__)

# Suppress verbose third-party loggers
for logger_name in (
    "irods.auth",
    "irods.auth.native",
    "irods.auth.pam_password",
    "irods.connection",
    "irods.manager.metadata_manager",
    "irods.message",
    "irods.pool",
    "irods.session",
    "paramiko.transport.sftp",
    "SMB.SMBConnection",
):
    logging.getLogger(logger_name).disabled = True

FILE_FORMAT_TEXT = "text"
FILE_FORMAT_BASECLEAR = "baseclear"
FILE_FORMAT_GENERIC_JSON = "generic"

PACKAGE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '../..')
BASECLEAR_SCHEMA_FILE = os.path.join(
    PACKAGE_DIR, "schemas", "baseclear_checksum_file_schema.json"
)
GENERIC_JSON_SCHEMA_FILE = os.path.join(
    PACKAGE_DIR, "schemas", "pipeline_output_schema.json"
)

METADATA_TEMPLATE = {
    "%sf": lambda s, d: os.path.basename(s),
    "%sp": lambda s, d: s,
    "%df": lambda s, d: os.path.basename(d),
    "%dp": lambda s, d: d,
    "%t": lambda s, d: str(time.time()),
}


class GracefulShutdown:
    """Signal handler for graceful shutdown on SIGINT and SIGTERM."""

    def __init__(self):
        self.shutdown_requested = False
        signal.signal(signal.SIGINT, self._handle_signal)
        signal.signal(signal.SIGTERM, self._handle_signal)

    def _handle_signal(self, signum, frame):
        sig_name = signal.Signals(signum).name
        logger.warning(
            f"Received signal {sig_name} ({signum}). Initiating graceful shutdown..."
        )
        self.shutdown_requested = True
        cleanup_and_exit(exit_code=128 + signum)


def cleanup_and_exit(exit_code: int = 0):
    """Flush log handlers and close active filesystem connections prior to exit."""
    logger.info("Cleaning up active connections and resources...")
    
    # Flush all attached logging handlers
    for handler in root_logger.handlers:
        try:
            handler.flush()
        except Exception:
            pass

    sys.exit(exit_code)


def formattime(seconds: float) -> str:
    """Format duration in seconds into readable day/time string."""
    days = int(seconds // 86400)
    hours = int((seconds // 3600) % 24)
    minutes = int((seconds // 60) % 60)
    secs = int(seconds % 60)
    return f"{days:2d} days {hours:02d}:{minutes:02d}:{secs:02d}"


def parse_extra_options(options: Optional[str]) -> Dict[str, str]:
    """Parse key=val,key2=val2 string into dictionary."""
    outp = {}
    if options:
        fields = options.split(",")
        for field in fields:
            if "=" in field:
                k, v = field.split("=", 1)
                outp[k.strip()] = v.strip()
    return outp


def load_yaml_options(filepath: str) -> Dict[str, Any]:
    """Load filesystem connection options from a YAML file."""
    if not os.path.isfile(filepath):
        logger.error(f"Options file not found: '{filepath}'")
        cleanup_and_exit(1)
    try:
        with open(filepath, "r") as fh:
            data = yaml.safe_load(fh)
        if data is None:
            return {}
        if not isinstance(data, dict):
            logger.error(f"Options file '{filepath}' must contain a YAML mapping (key: value)")
            cleanup_and_exit(1)
        return data
    except yaml.YAMLError as err:
        logger.error(f"Failed to parse YAML options file '{filepath}': {err}")
        cleanup_and_exit(1)


def parse_checksum_file(
    fs_source: Any,
    folder: Any,
    abs_or_rel_checksumfile: str,
    file_format: str,
    json_schema: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Optional[str]]]:
    """Parse source checksum file into a file path -> checksum mapping dictionary."""
    if not abs_or_rel_checksumfile.startswith("/"):
        checksumfile = os.path.join(folder.path, abs_or_rel_checksumfile)
    else:
        checksumfile = abs_or_rel_checksumfile

    cslist: Dict[str, Optional[str]] = {}
    logger.debug(f"Searching checksum file {checksumfile}")
    csfile_list = fs_source.glob(checksumfile)

    if len(csfile_list) != 1:
        logger.debug(
            f"No definitive match of checksumfile found. Pattern: {checksumfile} "
            f"in folder: {folder.path}, matches: {len(csfile_list)}"
        )
        return None

    checksumfilepath = csfile_list[0]
    if not fs_source.fileexists(checksumfilepath):
        logger.error(f"Required checksumfile {checksumfile} not found")
        return None

    csfile = fs_source.getfile(checksumfilepath)
    if not csfile.accessible():
        logger.error(f"Checksumfile {checksumfilepath} is not accessible")
        return None

    rel_csfile_name = os.path.relpath(checksumfilepath, start=folder.path)
    if not rel_csfile_name.startswith(".."):
        cslist[wintoux(rel_csfile_name)] = None

    if file_format == FILE_FORMAT_TEXT:
        with csfile.open("r") as fh:
            lines = fh.readlines()
            for line in lines:
                if isinstance(line, bytes):
                    line = line.decode("utf-8")
                line_str = line.strip()
                if not line_str or line_str.startswith("#"):
                    continue
                parts = re.split(r"\s+", line_str, maxsplit=1)
                if len(parts) == 2:
                    hashvalue, filename = parts
                    cslist[wintoux(filename)] = hashvalue
        return cslist

    elif file_format == FILE_FORMAT_GENERIC_JSON:
        with csfile.open("r") as fh:
            csf_content = json.load(fh)
            if json_schema:
                try:
                    validate(instance=csf_content, schema=json_schema)
                except ValidationError as err:
                    logger.error(
                        f"Validation error in checksumfile '{checksumfilepath}': {err.message}"
                    )
                    return None

            for data_object in csf_content.get("objects", []):
                if data_object.get("type") != "dataobject":
                    continue
                hashvalue = data_object.get("checksum")
                filepath = wintoux(data_object.get("path", ""))
                if filepath in cslist:
                    logger.error(
                        f"Checksumfile '{checksumfilepath}' references path '{filepath}' multiple times"
                    )
                    return None
                cslist[filepath] = hashvalue
        return cslist

    elif file_format == FILE_FORMAT_BASECLEAR:
        SEQUENCE_FILE_DIR = "raw_sequences"
        with csfile.open("r") as fh:
            csf_content = json.load(fh)
            if json_schema:
                try:
                    validate(instance=csf_content, schema=json_schema)
                except ValidationError as err:
                    logger.error(
                        f"Validation error in checksumfile '{checksumfilepath}': {err.message}"
                    )
                    return None

            for sample in csf_content.get("samples", []):
                flowcellid = sample.get("flowcellid", "")
                for pair in sample.get("pairs", []):
                    path = pair.get("path", os.path.join(SEQUENCE_FILE_DIR, flowcellid))
                    hashvalue = pair.get("checksum")
                    filename = pair.get("filename", "")
                    filepath = os.path.join(path, filename)
                    ux_filepath = wintoux(filepath)

                    if ux_filepath in cslist:
                        logger.error(
                            f"Checksumfile '{checksumfilepath}' references file '{ux_filepath}' multiple times"
                        )
                        return None
                    cslist[ux_filepath] = hashvalue
        return cslist
    else:
        logger.error(f"Unknown checksum file format '{file_format}'")
        return None


def resolve_meta_template(value: str, sourcefolder: str, destfolder: str) -> str:
    """Replace template variables in metadata strings."""
    val_str = str(value)
    for template, func in METADATA_TEMPLATE.items():
        val_str = val_str.replace(template, func(sourcefolder, destfolder))
    return val_str


def test_completion_avu(dfolder: Any, completion_avu: str) -> bool:
    """Check if completion AVU attribute=value is set on target destination folder."""
    if "=" not in completion_avu:
        return False
    completion_attr, completion_value = completion_avu.split("=", 1)
    try:
        value = dfolder.getmeta(completion_attr)
        return completion_value == value
    except (KeyError, Exception):
        return False


def sync_folder(
    fs_source: Any,
    folder: Any,
    fs_dest: Any,
    destfolder: str,
    objdfolder: Any,
    sfs_name: str,
    sfs_opts: Dict[str, Any],
    dfs_name: str,
    dfs_opts: Dict[str, Any],
    compare_checksums: bool,
    cslist: Dict[str, Optional[str]],
    metadata: Dict[str, str],
    copy_procs: int,
    excludelist: List[str],
    compare: bool,
    minimum_age: Optional[int],
    cs_filters: List[Any],
    scan_filters: List[Any],
    scan: bool,
) -> bool:
    """Perform synchronization of a single folder and set associated metadata."""
    logger.debug(f"Replicating to destination folder {objdfolder.path}")
    syncresult = sync(
        fs_source,
        folder.path,
        fs_dest,
        destfolder,
        sfs_name,
        sfs_opts,
        dfs_name,
        dfs_opts,
        compareChecksums=compare_checksums,
        filelist=cslist,
        worker_processes=copy_procs,
        excludelist=excludelist,
        compare=compare,
        minimum_age=minimum_age,
        scan_filters=scan_filters,
        cs_filters=cs_filters,
        scan=scan,
    )
    if syncresult:
        logger.info("Folders are EQUAL")
        for attr, v in metadata.items():
            value = resolve_meta_template(v, folder.path, destfolder)
            objdfolder.replaceorsetmeta(attr, value)
    else:
        logger.error(f"SYNC FAILED for folder {folder.path}")
    return syncresult


def replicate_data_folder(
    sfs_name: str,
    sfs_opts: Dict[str, Any],
    dfs_name: str,
    dfs_opts: Dict[str, Any],
    sourcepath: str,
    destpath: str,
    checksumfile: str = "",
    checksumfileformat: str = "",
    checksumfileschema: str = "",
    compareChecksums: bool = True,
    flagfile: str = "",
    flag_age: int = 0,
    minage: int = 0,
    maxage: int = 999999999,
    pattern: str = "",
    metadata: Dict[str, str] = {},
    skip_subdirs: int = 0,
    copy_procs: int = 1,
    excludelist: List[str] = [],
    completion_avu: Optional[str] = None,
    mark_complete: bool = False,
    compare: bool = True,
    timestamp_list: Dict[str, str] = {},
    minimum_age: Optional[int] = None,
    cs_filter_file: str = "",
    scan: bool = False,
    scan_filter_file: str = "",
):
    """Replicate multiple subfolders under sourcepath to destination."""
    json_schema = None
    if checksumfileformat in [FILE_FORMAT_BASECLEAR, FILE_FORMAT_GENERIC_JSON]:
        schema_path = checksumfileschema or GENERIC_JSON_SCHEMA_FILE
        if os.path.isfile(schema_path):
            with open(schema_path, "r") as f:
                json_schema = json.load(f)

    logger.debug(f"Replicate {sourcepath} to {destpath}")
    fs_source = factory.create_fs(sfs_name, **sfs_opts)
    fs_dest = factory.create_fs(dfs_name, **dfs_opts)

    def folderlist(fs: Any, current_dir: str, levels: int = 0) -> List[Any]:
        if levels == 0:
            try:
                return fs.lsdirs(current_dir, skip_inaccessible=True)
            except Exception:
                logger.error(f"ERROR reading directory {current_dir}")
                return []
        dirs = []
        for subfolder in fs.lsdirs(current_dir, skip_inaccessible=True):
            dirs.extend(folderlist(fs, subfolder.path, levels - 1))
        return dirs

    try:
        for folder in folderlist(fs_source, sourcepath, levels=skip_subdirs):
            logger.debug(f"Process folder {folder.path}")

            if pattern:
                re_pattern = re.compile(pattern + "$", re.IGNORECASE)
                if not re_pattern.match(folder.shortname()):
                    logger.debug(
                        f"Folder {folder.shortname()} does not match pattern {pattern}"
                    )
                    continue

            if flagfile:
                myflagfile = os.path.join(folder.path, flagfile)
                flagfile_list = fs_source.glob(myflagfile)
                if not flagfile_list:
                    logger.debug(f"Cannot find flagfile {myflagfile}")
                    continue

                min_flag_age = min(
                    int(time.time() - fs_source.getfile(ff).utc_mtime())
                    for ff in flagfile_list
                )
                if min_flag_age < flag_age:
                    logger.info(
                        f"Flag file(s) too new. Age is {min_flag_age}, min age is {flag_age}"
                    )
                    continue

            if minage > 0 or maxage < 999999999:
                logger.debug(f"Checking folder age bounds: {minage} - {maxage}")
                folderage = int(time.time()) - fs_source.foldermtime(folder.path)
                if minage > 0 and folderage < minage:
                    logger.info("Recent changes - skipping folder")
                    continue
                if folderage > maxage:
                    logger.info(f"Folder too old ({formattime(folderage)}) - skipping")
                    continue

            cslist = {}
            if checksumfile:
                parsed_cs = parse_checksum_file(
                    fs_source, folder, checksumfile, checksumfileformat, json_schema
                )
                if parsed_cs is None:
                    continue
                cslist = parsed_cs

            destfolder = os.path.join(destpath, folder.shortname())
            if not fs_dest.folderexists(destfolder):
                fs_dest.mkdir(destfolder)

            objdfolder = fs_dest.getfolder(destfolder)
            sync_this_folder = True

            if timestamp_list:
                now = int(time.time())
                for t_attr, t_age in timestamp_list.items():
                    try:
                        v_str = objdfolder.getmeta(t_attr)
                        v = float(v_str)
                        if now < (int(v) + int(t_age)):
                            logger.info(
                                f"Timestamp attr '{t_attr}' on folder '{objdfolder.path}' too new."
                            )
                            sync_this_folder = False
                            break
                    except (KeyError, ValueError, Exception) as err:
                        logger.error(
                            f"Timestamp attr '{t_attr}' error on folder '{objdfolder.path}': {err}"
                        )
                        sync_this_folder = False
                        break

            if completion_avu and sync_this_folder:
                if test_completion_avu(objdfolder, completion_avu):
                    logger.debug(
                        f"Import for folder '{folder.path}' is already marked complete"
                    )
                    sync_this_folder = False

            cs_filters = []
            if cs_filter_file and os.path.isfile(cs_filter_file):
                with open(cs_filter_file, "r") as f:
                    cs_filters = yaml.safe_load(f).get("filter", [])

            scan_filters = []
            if scan_filter_file and os.path.isfile(scan_filter_file):
                with open(scan_filter_file, "r") as f:
                    scan_filters = yaml.safe_load(f).get("filter", [])

            if sync_this_folder:
                logger.info(f"Syncing folder: {folder.path}")
                sync_folder(
                    fs_source,
                    folder,
                    fs_dest,
                    destfolder,
                    objdfolder,
                    sfs_name,
                    sfs_opts,
                    dfs_name,
                    dfs_opts,
                    compareChecksums,
                    cslist,
                    metadata,
                    copy_procs,
                    excludelist,
                    compare,
                    minimum_age,
                    cs_filters,
                    scan_filters,
                    scan,
                )
                fs_source.refresh()
                fs_dest.refresh()
    finally:
        fs_source.cleanup()
        fs_dest.cleanup()


def replicate_single_folder(
    sfs_name: str,
    sfs_opts: Dict[str, Any],
    dfs_name: str,
    dfs_opts: Dict[str, Any],
    sourcepath: str,
    destpath: str,
    compareChecksums: bool = True,
    checksumfile: str = "",
    checksumfileformat: str = "",
    checksumfileschema: str = "",
    metadata: Dict[str, str] = {},
    copy_procs: int = 1,
    excludelist: List[str] = [],
    completion_avu: Optional[str] = None,
    mark_complete: bool = False,
    compare: bool = True,
    timestamp_list: Dict[str, str] = {},
    minimum_age: Optional[int] = None,
    scan: bool = False,
    cs_filter_file: str = "",
    scan_filter_file: str = "",
):
    """Replicate a single source folder directly to destination."""
    fs_source = factory.create_fs(sfs_name, **sfs_opts)
    fs_dest = factory.create_fs("irods", **dfs_opts)

    try:
        folder = fs_source.getfolder(sourcepath)
        destfolder = destpath

        try:
            objdfolder = fs_dest.getfolder(destfolder)
        except Exception:
            objdfolder = fs_dest.mkdir(destfolder)

        if completion_avu and test_completion_avu(objdfolder, completion_avu):
            logger.debug(f"Import for folder '{sourcepath}' is already marked complete")
            cleanup_and_exit(0)

        json_schema = None
        if checksumfileformat in [FILE_FORMAT_BASECLEAR, FILE_FORMAT_GENERIC_JSON]:
            schema_path = checksumfileschema or GENERIC_JSON_SCHEMA_FILE
            if os.path.isfile(schema_path):
                with open(schema_path, "r") as f:
                    json_schema = json.load(f)

        cslist = {}
        if checksumfile:
            parsed_cs = parse_checksum_file(
                fs_source, folder, checksumfile, checksumfileformat, json_schema
            )
            if parsed_cs is None:
                logger.error(f"Failed to parse specified checksum file '{checksumfile}'")
                cleanup_and_exit(1)
            cslist = parsed_cs

        cs_filters = []
        if cs_filter_file and os.path.isfile(cs_filter_file):
            with open(cs_filter_file, "r") as f:
                cs_filters = yaml.safe_load(f).get("filter", [])

        scan_filters = []
        if scan_filter_file and os.path.isfile(scan_filter_file):
            with open(scan_filter_file, "r") as f:
                scan_filters = yaml.safe_load(f).get("filter", [])

        success = sync_folder(
            fs_source,
            folder,
            fs_dest,
            destfolder,
            objdfolder,
            sfs_name,
            sfs_opts,
            "irods",
            dfs_opts,
            compareChecksums,
            cslist,
            metadata,
            copy_procs,
            excludelist,
            compare,
            minimum_age,
            cs_filters,
            scan_filters,
            scan,
        )
        cleanup_and_exit(0 if success else 1)
    finally:
        fs_source.cleanup()
        fs_dest.cleanup()


def loglevel_convert(level: int) -> int:
    """Convert integer level 1..5 to standard Python logging level."""
    levels = [
        logging.CRITICAL,
        logging.ERROR,
        logging.WARNING,
        logging.INFO,
        logging.DEBUG,
    ]
    idx = max(0, min(level - 1, len(levels) - 1))
    return levels[idx]


def main():
    shutdown = GracefulShutdown()

    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("-l", "--listfs", action="store_true", default=False)
    args_pre, _ = pre.parse_known_args()

    if args_pre.listfs:
        print(factory.format_list())
        sys.exit(0)

    parser = argparse.ArgumentParser(
        description="Data synchronisation between iRODS and other file protocols."
    )
    parser.add_argument("source_path", help="Source path", type=str)
    parser.add_argument("coll", help="Destination collection", type=str)

    parser.add_argument(
        "-s", "--source_fs", help="Source filesystem name", default="local"
    )
    parser.add_argument("-o", "--source_options", help="Source options")
    parser.add_argument(
        "--source_options_file", help="YAML file containing source options", default=None
    )    
    parser.add_argument("-d", "--irods_options", help="iRODS options")
    parser.add_argument(
        "--irods_options_file", help="YAML file containing iRODS options", default=None
    )    
    parser.add_argument("-R", "--resource", help="Destination resource", default="")

    parser.add_argument(
        "--search",
        help="Search for subdirectories under supplied path",
        action="store_true",
    )
    parser.add_argument(
        "-n",
        "--skip_subdirs",
        help="Skip directory levels during search",
        type=int,
        default=0,
    )
    parser.add_argument(
        "-P", "--folder_pattern", help="Folder name pattern filter", default=""
    )
    parser.add_argument("-f", "--flag_filename", help="Flag filename", default="")
    parser.add_argument(
        "-g", "--flag_age", help="Flag filename min age", type=int, default=0
    )
    parser.add_argument(
        "-c", "--checksum_file", help="Checksum file pattern", default=""
    )
    parser.add_argument(
        "-cf",
        "--checksum_file_format",
        help="Checksum file format",
        default=FILE_FORMAT_TEXT,
    )
    parser.add_argument(
        "-cs",
        "--checksum_file_schema",
        help="JSON Schema file for checksum validation",
        default=GENERIC_JSON_SCHEMA_FILE,
    )

    parser.add_argument(
        "--checksum_filter_file",
        "--filter_file",
        help="YAML filter file for checksum entries",
        default="",
    )
    parser.add_argument(
        "--scan",
        help="Scan source directory for files to copy",
        action="store_true",
    )
    parser.add_argument(
        "--scan_filter_file", help="YAML filter file for scanner", default=""
    )
    parser.add_argument(
        "-a", "--minage", help="Minimum folder age (seconds)", type=int, default=0
    )
    parser.add_argument(
        "-A",
        "--maxage",
        help="Maximum folder age (seconds)",
        type=int,
        default=999999999,
    )
    parser.add_argument(
        "-X",
        "--exclude",
        help="Exclude regex pattern",
        action="append",
        default=[],
    )
    parser.add_argument(
        "-T",
        "--timestamp_age",
        help="Supply attr=age filter",
        action="append",
        default=[],
    )
    parser.add_argument(
        "-w",
        "--last_write",
        help="Minimum file write age (seconds)",
        type=int,
        default=0,
    )

    parser.add_argument(
        "-m",
        "--metadata",
        help="Metadata key=value pairs",
        action="append",
        default=[],
    )
    parser.add_argument(
        "-M", "--metadata-file", help="JSON metadata file", default=None
    )
    parser.add_argument(
        "-O", "--completion_avu", help="Completion attr=val check", default=None
    )

    parser.add_argument(
        "-x",
        "--verify_checksums",
        help="Verify checksums post-copy",
        action="store_true",
    )
    parser.add_argument(
        "-z",
        "--no_compare",
        help="Disable size/mtime comparisons",
        action="store_true",
    )
    parser.add_argument(
        "-t", "--copy_procs", help="Parallel copy processes", type=int, default=1
    )

    parser.add_argument(
        "--data_source_name", help="Data source logger tag", default="intorods"
    )
    parser.add_argument(
        "--debuglevel", help="Debug level (1..5)", type=int, default=4
    )
    parser.add_argument("--syslog", help="Log to syslog", action="store_true")

    args = parser.parse_args()

    loglevel = loglevel_convert(args.debuglevel)
    root_logger.setLevel(loglevel)
    log_to_stdout(root_logger, loglevel)
    if args.syslog:
        log_to_syslog(root_logger, loglevel)

    logger.debug(f"{__name__} startup for data source '{args.data_source_name}'.")

    source_options: Dict[str, Any] = {}
    if args.source_options_file:
        source_options.update(load_yaml_options(args.source_options_file))
    source_options.update(parse_extra_options(args.source_options))    

    metadata: Dict[str, str] = {}

    if args.metadata_file:
        fs_source = factory.create_fs(args.source_fs, **source_options)
        meta_file_obj = fs_source.getfile(args.metadata_file)
        if not meta_file_obj.accessible():
            logger.error(f"Metadata file '{args.metadata_file}' is not accessible")
            cleanup_and_exit(1)
        with meta_file_obj.open("r") as fh:
            metadata.update(json.load(fh))

    for m in args.metadata:
        if "=" in m:
            k, v = m.split("=", 1)
            metadata[k] = v

    dest_options: Dict[str, Any] = {}
    if args.irods_options_file:
        dest_options.update(load_yaml_options(args.irods_options_file))
    dest_options.update(parse_extra_options(args.irods_options))
    if args.resource or "resource" not in dest_options:
        dest_options["resource"] = args.resource

    timestamp_list = {}
    for item in args.timestamp_age:
        if "=" in item:
            k, v = item.split("=", 1)
            timestamp_list[k] = v

    scan = True if not args.checksum_file else args.scan

    try:
        if args.search:
            if args.checksum_file and args.checksum_file.startswith("/"):
                logger.error(
                    "Checksum file path cannot be absolute when --search is enabled"
                )
                cleanup_and_exit(1)

            replicate_data_folder(
                args.source_fs,
                source_options,
                "irods",
                dest_options,
                args.source_path,
                args.coll,
                compareChecksums=args.verify_checksums,
                minage=args.minage,
                maxage=args.maxage,
                flagfile=args.flag_filename,
                flag_age=args.flag_age,
                checksumfile=args.checksum_file,
                checksumfileformat=args.checksum_file_format,
                checksumfileschema=args.checksum_file_schema,
                pattern=args.folder_pattern,
                metadata=metadata,
                skip_subdirs=args.skip_subdirs,
                copy_procs=args.copy_procs,
                excludelist=args.exclude,
                completion_avu=args.completion_avu,
                compare=not args.no_compare,
                timestamp_list=timestamp_list,
                minimum_age=args.last_write,
                cs_filter_file=args.checksum_filter_file,
                scan=scan,
                scan_filter_file=args.scan_filter_file,
            )
        else:
            if args.coll.endswith("/"):
                destination_coll = os.path.join(
                    args.coll, os.path.basename(args.source_path)
                )
            else:
                destination_coll = args.coll

            replicate_single_folder(
                args.source_fs,
                source_options,
                "irods",
                dest_options,
                args.source_path,
                destination_coll,
                compareChecksums=args.verify_checksums,
                checksumfile=args.checksum_file,
                checksumfileformat=args.checksum_file_format,
                checksumfileschema=args.checksum_file_schema,
                metadata=metadata,
                copy_procs=args.copy_procs,
                excludelist=args.exclude,
                completion_avu=args.completion_avu,
                compare=not args.no_compare,
                minimum_age=args.last_write,
                scan_filter_file=args.scan_filter_file,
                cs_filter_file=args.checksum_filter_file,
                scan=scan,
            )
    except Exception as err:
        logger.error(f"Execution failed: {err}")
        cleanup_and_exit(1)


if __name__ == "__main__":
    main()