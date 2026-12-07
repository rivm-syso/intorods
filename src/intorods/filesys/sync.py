#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Created on Mon May  6 14:28:12 2019

@author: Erwin van Wieringen
Purpose: Multithreaded synchronization module for filesystem transfer with signal handling
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import math
import os
import queue
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from intorods.filesys.fs_base import factory, FSBase
from intorods.filesys.yml_filter import PathFilter

MAX_RETRIES = 2
MAX_ERRQUEUE_RETRIES = 2
MONITOR_INTERVAL = 5

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Queue Helper Functions
# ---------------------------------------------------------------------------

def queue_copyjobs_from_filelist(
    filelist: Dict[str, Optional[str]],
    sourcepath: str,
    destfs: FSBase,
    destpath: str,
    copy_jobs: Dict[str, Tuple[str, str, bool, Optional[str]]],
    compare_checksums: bool = True,
    excludelist: Optional[List[str]] = None,
    path_filter: Optional[PathFilter] = None,
) -> int:
    """Queue copy jobs from an explicit filelist map."""
    dircache: Set[str] = set()
    copy_counter = 0
    excludelist = excludelist or []
    exclude_relist = [re.compile(ex, re.IGNORECASE) for ex in excludelist]

    for filename, checksum in filelist.items():
        if path_filter and not path_filter.isFileIncluded(filename):
            continue

        if any(ex_re.match(filename) for ex_re in exclude_relist):
            continue

        destfile = os.path.normpath(os.path.join(destpath, filename))
        destdir = os.path.dirname(destfile)

        if destdir not in dircache:
            if not destfs.folderexists(destdir):
                destfs.mkdir(destdir, parents=True)
            dircache.add(destdir)

        src_filename = os.path.join(sourcepath, filename)
        copy_jobs[src_filename] = (
            src_filename,
            destfile,
            compare_checksums,
            checksum,
        )
        copy_counter += 1

    return copy_counter


def queue_copyjobs(
    sourcefs: FSBase,
    sourcebase: str,
    destfs: FSBase,
    destbase: str,
    copy_jobs: Dict[str, Tuple[str, str, bool, Optional[str]]],
    compare_checksums: bool = False,
    excludelist: Optional[List[str]] = None,
    relpath: str = "",
    path_filter: Optional[PathFilter] = None,
    dircache: Optional[Set[str]] = None,
) -> int:
    """Recursively scan source filesystem and queue copy jobs."""
    excludelist = excludelist or []
    dircache = dircache if dircache is not None else set()
    copy_counter = 0
    exclude_relist = [re.compile(ex, re.IGNORECASE) for ex in excludelist]

    sourcepath = os.path.join(sourcebase, relpath)

    for entry in sourcefs.lsdirnames(sourcepath):
        relsubdir = os.path.join(relpath, entry)
        copy_counter += queue_copyjobs(
            sourcefs,
            sourcebase,
            destfs,
            destbase,
            copy_jobs,
            compare_checksums=compare_checksums,
            excludelist=excludelist,
            relpath=relsubdir,
            path_filter=path_filter,
            dircache=dircache,
        )

    for entry in sourcefs.lsfilenames(sourcepath):
        relfilepath = os.path.join(relpath, entry)

        if path_filter and not path_filter.isFileIncluded(relfilepath):
            continue

        if any(ex_re.match(relfilepath) for ex_re in exclude_relist):
            continue

        destdir = os.path.join(destbase, relpath).rstrip("/")
        if destdir and destdir not in dircache:
            if not destfs.folderexists(destdir):
                logger.debug(f'Create destination folder {destdir}')
                destfs.mkdir(destdir, parents=True)
            dircache.add(destdir)

        src_filename = os.path.join(sourcebase, relfilepath)
        dest_filename = os.path.join(destbase, relfilepath)
        copy_jobs[src_filename] = (
            src_filename,
            dest_filename,
            compare_checksums,
            None,
        )
        copy_counter += 1

    return copy_counter


# ---------------------------------------------------------------------------
# Worker Thread Execution
# ---------------------------------------------------------------------------

def sync_worker(
    thread_id: int,
    job_queue: queue.Queue,
    stats_queue: queue.Queue,
    failed_jobs_list: List[Tuple[str, str, bool, Optional[str]]],
    shutdown_event: threading.Event,
    sfs_name: str,
    sfs_opts: Dict[str, Any],
    dfs_name: str,
    dfs_opts: Dict[str, Any],
    compare: bool,
    minimum_age: Optional[int],
):
    """Worker function executed inside a thread pool with signal cancellation support."""

    def copyobj(entry: Any, dfs: FSBase, dfile: str) -> bool:
        try:
            entry.copyto(dfs, dfile)
            try:
                dfs.getfile(dfile).set_mtime(entry.utc_mtime())
            except (NotImplementedError, AttributeError):
                pass
            return True
        except Exception as ex:
            err_code = getattr(ex, "code", "None")
            logger.error(
                f"T{thread_id}: ERROR COPYING {entry.path}. Exception code: {err_code}"
            )
            return False

    source_fs = factory.create_fs(sfs_name, **sfs_opts)
    destfs = factory.create_fs(dfs_name, **dfs_opts)

    try:
        while not shutdown_event.is_set():
            try:
                item = job_queue.get(block=True, timeout=0.5)
            except queue.Empty:
                break

            if item is None or shutdown_event.is_set():
                job_queue.task_done()
                break

            sourcefile, destfile, compare_checksums, checksum = item

            try:
                entry = source_fs.getfile(sourcefile)
                if minimum_age:
                    now = math.floor(time.time())
                    if entry.utc_mtime() >= (now - minimum_age):
                        logger.debug(
                            f"T{thread_id}: Skipping recent file {sourcefile}"
                        )
                        job_queue.task_done()
                        continue
            except Exception as ex:
                logger.debug(f"T{thread_id}: Error fetching source file {sourcefile}: {ex}")
                failed_jobs_list.append(item)
                job_queue.task_done()
                continue

            if checksum:
                entry.checksum = checksum

            retry_counter = 0
            equal = False

            while retry_counter < MAX_RETRIES and not shutdown_event.is_set():
                try:
                    dest_exists = destfs.fileexists(destfile)
                except Exception as ex:
                    logger.error(f"T{thread_id}: Error querying dest path {destfile}: {ex}")
                    break

                if dest_exists:
                    if compare:
                        try:
                            dfile = destfs.getfile(destfile)
                            equal = entry.compare_to(dfile, compare_checksums=compare_checksums)
                        except Exception as ex:
                            logger.error(
                                f"T{thread_id}: Error comparing {entry.path} to {destfile}: {ex}"
                            )
                            equal = False
                    else:
                        equal = True

                    if equal:
                        stats_queue.put(entry.filesize())
                        break
                    else:
                        logger.debug(
                            f"T{thread_id}: Objects {entry.path} and {destfile} differ"
                        )
                        try:
                            destfs.deletefile(destfile)
                        except Exception as ex:
                            logger.error(f"T{thread_id}: Error deleting {destfile}: {ex}")

                if copyobj(entry, destfs, destfile):
                    destfs.invalidate_cache_entry(destfile)
                    try:
                        dfile = destfs.getfile(destfile)
                        equal = entry.compare_to(dfile, compare_checksums=compare_checksums)
                    except Exception:
                        equal = False

                if equal:
                    stats_queue.put(entry.filesize())
                    break

                retry_counter += 1

            if not equal and not shutdown_event.is_set():
                logger.error(f"T{thread_id}: Failed syncing {entry.path} to {destfile}")
                failed_jobs_list.append(item)

            job_queue.task_done()
    finally:
        source_fs.cleanup()
        destfs.cleanup()
        logger.debug(f"T{thread_id}: Thread worker finished")


# ---------------------------------------------------------------------------
# Main Sync Orchestration
# ---------------------------------------------------------------------------

def sync(
    sourcefs: FSBase,
    sourcepath: str,
    destfs: FSBase,
    destpath: str,
    sfs_name: str,
    sfs_opts: Dict[str, Any],
    dfs_name: str,
    dfs_opts: Dict[str, Any],
    compareChecksums: bool = False,
    filelist: Optional[Dict[str, Optional[str]]] = None,
    scan: bool = False,
    worker_processes: int = 1,
    excludelist: Optional[List[str]] = None,
    compare: bool = True,
    minimum_age: Optional[int] = 0,
    cs_filters: Optional[List[Any]] = None,
    scan_filters: Optional[List[Any]] = None,
) -> bool:
    """Synchronize files using multi-threading with immediate SIGINT/SIGTERM cancellation."""
    excludelist = excludelist or []
    filelist = filelist or {}
    cs_filters = cs_filters or []
    scan_filters = scan_filters or []

    job_queue: queue.Queue = queue.Queue()
    stats_queue: queue.Queue = queue.Queue()
    shutdown_event = threading.Event()

    if not destfs.folderexists(destpath):
        destfs.mkdir(destpath, parents=True)

    ts_start = time.time()
    copy_jobs: Dict[str, Tuple[str, str, bool, Optional[str]]] = {}

    if scan:
        logger.debug("Queueing copy jobs via filesystem scanner")
        spf = PathFilter(scan_filters)
        try:
            queue_copyjobs(
                sourcefs,
                sourcepath,
                destfs,
                destpath,
                copy_jobs,
                compare_checksums=compareChecksums,
                excludelist=excludelist,
                path_filter=spf,
            )
        except Exception as ex:
            logger.error(f"ERROR queueing jobs for {sourcepath}: {ex}")
            return False

    if filelist:
        logger.debug("Queueing copy jobs via provided filelist")
        cpf = PathFilter(cs_filters)
        try:
            queue_copyjobs_from_filelist(
                filelist,
                sourcepath,
                destfs,
                destpath,
                copy_jobs,
                compare_checksums=compareChecksums,
                excludelist=excludelist,
                path_filter=cpf,
            )
        except Exception as ex:
            logger.error(f"ERROR queueing filelist jobs for {sourcepath}: {ex}")
            return False

    total_files = len(copy_jobs)
    for job in copy_jobs.values():
        job_queue.put(job)

    total_bytes_copied = 0
    total_files_copied = 0
    error_retries = 0
    failed_jobs: List[Tuple[str, str, bool, Optional[str]]] = []

    def handle_statistics(
        ts_start: float, total_bytes: int, total_files: int
    ) -> Tuple[int, int]:
        ts_now = time.time()
        elapsed = max(ts_now - ts_start, 0.001)

        while not stats_queue.empty():
            try:
                b_copied = stats_queue.get_nowait()
                total_files += 1
                total_bytes += b_copied
            except queue.Empty:
                break

        q_size = job_queue.qsize()
        err_count = len(failed_jobs)

        byterate = total_bytes / elapsed
        filerate = total_files / elapsed
        timeleft = (q_size / filerate) if filerate > 0 else 0.0
        avg_size = (total_bytes / total_files) if total_files > 0 else 0.0

        logger.info(
            f"QUEUE SIZE : {q_size:6d} | COPYRATE: {filerate:4.0f} files/s | "
            f"BYTERATE: {byterate / (1024 * 1024):5.2f} MB/s | "
            f"AVG SIZE: {avg_size / 1024:8.2f} kB | TIME REMAINING: {timeleft:.2f} s | ERRORS: {err_count:6d}"
        )
        return total_bytes, total_files

    num_threads = max(1, worker_processes)

    try:
        while error_retries <= MAX_ERRQUEUE_RETRIES:
            if job_queue.empty() or shutdown_event.is_set():
                break

            failed_jobs.clear()
            logger.debug(
                f"Starting ThreadPoolExecutor with {num_threads} threads (Run #{error_retries + 1})"
            )

            with ThreadPoolExecutor(
                max_workers=num_threads, thread_name_prefix="SyncWorker"
            ) as executor:
                futures = [
                    executor.submit(
                        sync_worker,
                        t_idx,
                        job_queue,
                        stats_queue,
                        failed_jobs,
                        shutdown_event,
                        sfs_name,
                        sfs_opts,
                        dfs_name,
                        dfs_opts,
                        compare,
                        minimum_age,
                    )
                    for t_idx in range(num_threads)
                ]

                while not job_queue.empty() or any(not f.done() for f in futures):
                    if shutdown_event.is_set():
                        executor.shutdown(wait=False, cancel_futures=True)
                        break
                    total_bytes_copied, total_files_copied = handle_statistics(
                        ts_start, total_bytes_copied, total_files_copied
                    )
                    time.sleep(MONITOR_INTERVAL)

                for f in as_completed(futures):
                    try:
                        f.result()
                    except Exception as ex:
                        logger.error(f"Uncaught thread exception: {ex}")

            if not failed_jobs or shutdown_event.is_set():
                break

            logger.debug(f"Re-queueing {len(failed_jobs)} failed jobs for retry")
            for item in failed_jobs:
                job_queue.put(item)

            error_retries += 1
    except (KeyboardInterrupt, SystemExit):
        logger.warning("Cancellation signal caught inside sync loop. Aborting workers...")
        shutdown_event.set()
        while not job_queue.empty():
            try:
                job_queue.get_nowait()
                job_queue.task_done()
            except queue.Empty:
                break
        return False

    total_bytes_copied, total_files_copied = handle_statistics(
        ts_start, total_bytes_copied, total_files_copied
    )

    remaining_errors = len(failed_jobs)
    logger.info(f"Handled {total_files_copied} / {total_files} files")
    logger.info(f"Files with sync error: {remaining_errors}")

    return (remaining_errors == 0) and (total_files_copied == total_files)