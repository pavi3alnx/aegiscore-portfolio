"""Fixed-path, single-job parser spool helpers for the FastAPI side.

Database lease checks remain authoritative and must happen before staging,
acknowledging, or terminal cleanup. This module never claims or recovers a DB run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path
from typing import Literal

from .parser import (
    ParserAcknowledgement,
    ParserResult,
    ParserTask,
    validate_task_result,
)

MAX_SOURCE_BYTES = 20 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024
MAX_RESULT_BYTES = 8 * 1024 * 1024
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


class ParserSpoolBusy(RuntimeError):
    """An unresolved or concurrent parser job owns the single-job spool."""


class ParserSpool:
    """Safe operations over the pre-mounted input and output roots."""

    def __init__(self, input_root: Path, output_root: Path) -> None:
        if os.name != "posix":
            raise RuntimeError("parser spool requires POSIX no-follow file semantics")
        self.input_root = input_root
        self.output_root = output_root

    def _check_root(self, root: Path) -> None:
        if root.is_symlink() or not root.is_dir():
            raise RuntimeError("parser spool root is unsafe or unavailable")
        if root.resolve(strict=True) != root.absolute():
            raise RuntimeError("parser spool root resolves outside its configured path")

    @staticmethod
    def _regular_file(directory: Path, name: str, max_bytes: int) -> bytes:
        if _UUID.fullmatch(directory.name) is None:
            raise RuntimeError("parser spool directory name is not canonical")
        directory_fd = os.open(directory, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
        try:
            fd = os.open(
                name,
                os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK,
                dir_fd=directory_fd,
            )
        finally:
            os.close(directory_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
                raise RuntimeError("parser spool file is invalid or oversized")
            data = bytearray()
            while True:
                block = os.read(fd, min(1024 * 1024, max_bytes + 1 - len(data)))
                if not block:
                    break
                data.extend(block)
                if len(data) > max_bytes:
                    raise RuntimeError("parser spool file is oversized")
            return bytes(data)
        finally:
            os.close(fd)

    @staticmethod
    def _write_exclusive(directory: Path, name: str, data: bytes, mode: int) -> None:
        directory_fd = os.open(directory, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
        try:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
                mode,
                dir_fd=directory_fd,
            )
            try:
                offset = 0
                while offset < len(data):
                    offset += os.write(fd, data[offset:])
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _root_jobs(self, root: Path) -> set[str]:
        self._check_root(root)
        jobs: set[str] = set()
        for entry in root.iterdir():
            if _UUID.fullmatch(entry.name) is None:
                is_staging = re.fullmatch(r"\.staging\.[0-9a-f]{32}", entry.name)
                if entry.name in (".active.lock", ".worker.lock") or is_staging:
                    if entry.is_symlink():
                        raise RuntimeError("parser spool control entry is unsafe")
                    continue
                raise RuntimeError("parser spool root contains an unexpected entry")
            if entry.is_symlink() or not entry.is_dir():
                raise RuntimeError("parser spool job is not a regular directory")
            jobs.add(entry.name)
        return jobs

    def stage(self, task: ParserTask, source: bytes) -> None:
        """Atomically stage a source; caller must already own a live DB lease."""

        if len(source) > MAX_SOURCE_BYTES:
            raise ValueError("parser source exceeds the fixed spool input limit")
        if hashlib.sha256(source).hexdigest() != task.source_sha256:
            raise ValueError("parser source digest does not match its task")
        self._check_root(self.input_root)
        self._check_root(self.output_root)
        active_lock = self.input_root / ".active.lock"
        try:
            fd = os.open(
                active_lock,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
                0o640,
            )
            try:
                lock_data = str(task.run_id).encode("ascii")
                offset = 0
                while offset < len(lock_data):
                    offset += os.write(fd, lock_data[offset:])
                os.fsync(fd)
            finally:
                os.close(fd)
        except FileExistsError as exc:
            jobs = self._root_jobs(self.input_root)
            if str(task.run_id) in jobs and not self._root_jobs(self.output_root) - {
                str(task.run_id)
            }:
                manifest = self._regular_file(
                    self.input_root / str(task.run_id),
                    "manifest.json",
                    MAX_MANIFEST_BYTES,
                )
                if ParserTask.model_validate_json(manifest, strict=True) == task:
                    return
            raise ParserSpoolBusy("parser spool has an unresolved job") from exc

        staging: Path | None = None
        try:
            if self._root_jobs(self.input_root) or self._root_jobs(self.output_root):
                raise ParserSpoolBusy("parser spool has unresolved files")
            staging = self.input_root / f".staging.{uuid.uuid4().hex}"
            staging.mkdir(mode=0o770)
            self._write_exclusive(
                staging,
                "source.bin",
                source,
                0o640,
            )
            manifest = json.dumps(
                task.model_dump(mode="json"),
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
            self._write_exclusive(staging, "manifest.json", manifest, 0o640)
            destination = self.input_root / str(task.run_id)
            if destination.exists():
                raise ParserSpoolBusy("parser task directory already exists")
            os.rename(staging, destination)
        except Exception:
            if staging is not None and staging.exists():
                if staging.is_symlink() or not staging.is_dir():
                    raise RuntimeError(
                        "parser staging directory became unsafe"
                    ) from None
                for name in ("source.bin", "manifest.json"):
                    path = staging / name
                    if path.exists() and path.is_file() and not path.is_symlink():
                        path.unlink()
                if not any(staging.iterdir()):
                    staging.rmdir()
            active_lock.unlink(missing_ok=True)
            raise

    def read_result(self, task: ParserTask) -> ParserResult:
        """Read bounded output and verify its identity before any DB write."""

        self._check_root(self.output_root)
        output_dir = self.output_root / str(task.run_id)
        if output_dir.is_symlink() or not output_dir.is_dir():
            raise FileNotFoundError("parser result is not available")
        result_bytes = self._regular_file(output_dir, "result.json", MAX_RESULT_BYTES)
        result = ParserResult.model_validate_json(result_bytes, strict=True)
        validate_task_result(task, result)
        return result

    def current_task(self) -> ParserTask | None:
        """Read the only staged task when recovering an expired parser lease."""

        jobs = self._root_jobs(self.input_root)
        if not jobs:
            return None
        if len(jobs) != 1:
            raise ParserSpoolBusy("parser input contains multiple jobs")
        run_id = next(iter(jobs))
        manifest = self._regular_file(
            self.input_root / run_id, "manifest.json", MAX_MANIFEST_BYTES
        )
        task = ParserTask.model_validate_json(manifest, strict=True)
        if str(task.run_id) != run_id:
            raise RuntimeError("parser task does not match its spool directory")
        return task

    def has_output(self, run_id: uuid.UUID) -> bool:
        """Check whether a worker-owned output directory still needs cleanup."""

        return str(run_id) in self._root_jobs(self.output_root)

    def acknowledge(
        self,
        task: ParserTask,
        disposition: Literal["ACCEPTED", "DISCARDED"],
    ) -> None:
        """Request worker cleanup after the caller has made a durable DB decision."""

        self._check_root(self.input_root)
        job_dir = self.input_root / str(task.run_id)
        if job_dir.is_symlink() or not job_dir.is_dir():
            raise FileNotFoundError("parser input job is not available")
        manifest = self._regular_file(job_dir, "manifest.json", MAX_MANIFEST_BYTES)
        if ParserTask.model_validate_json(manifest, strict=True) != task:
            raise RuntimeError("parser acknowledgement task does not match input")
        ack = ParserAcknowledgement(
            run_id=task.run_id,
            policy_version_id=task.policy_version_id,
            source_sha256=task.source_sha256,
            parser_version=task.parser_version,
            stage=task.stage,
            fencing_token=task.fencing_token,
            disposition=disposition,
        )
        if (job_dir / "ack.json").exists():
            existing = ParserAcknowledgement.model_validate_json(
                self._regular_file(job_dir, "ack.json", MAX_MANIFEST_BYTES),
                strict=True,
            )
            if existing != ack:
                raise RuntimeError("parser acknowledgement conflicts with prior result")
            return
        temporary = job_dir / f".ack.{uuid.uuid4().hex}.tmp"
        self._write_exclusive(
            job_dir,
            temporary.name,
            json.dumps(
                ack.model_dump(mode="json"),
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8"),
            0o640,
        )
        directory_fd = os.open(job_dir, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
        try:
            os.link(
                temporary.name,
                "ack.json",
                src_dir_fd=directory_fd,
                dst_dir_fd=directory_fd,
                follow_symlinks=False,
            )
            os.unlink(temporary.name, dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def finish_terminal_cleanup(
        self, task: ParserTask, *, verified_terminal: Literal[True]
    ) -> None:
        """Remove API-owned input only after terminal DB state and worker cleanup."""

        if verified_terminal is not True:
            raise ValueError("terminal database verification is required")
        self._check_root(self.input_root)
        self._check_root(self.output_root)
        run_name = str(task.run_id)
        if run_name in self._root_jobs(self.output_root):
            raise ParserSpoolBusy("worker has not acknowledged spool cleanup")
        job_dir = self.input_root / run_name
        if job_dir.exists():
            if job_dir.is_symlink() or not job_dir.is_dir():
                raise RuntimeError("parser input directory is unsafe")
            for name in ("manifest.json", "source.bin", "ack.json"):
                path = job_dir / name
                if path.exists():
                    if path.is_symlink() or not path.is_file():
                        raise RuntimeError("parser input file is unsafe")
                    path.unlink()
            for path in job_dir.iterdir():
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or not path.name.startswith(".ack.")
                ):
                    raise RuntimeError("parser input contains an unexpected file")
                path.unlink()
            job_dir.rmdir()
        lock = self.input_root / ".active.lock"
        if lock.exists():
            if lock.is_symlink() or not lock.is_file():
                raise RuntimeError("parser spool lock is unsafe")
            if lock.read_text(encoding="ascii") != run_name:
                raise RuntimeError("parser spool lock belongs to another run")
            lock.unlink()

    def finish_stale_attempt_cleanup(
        self, task: ParserTask, *, verified_stale_fence: Literal[True]
    ) -> None:
        """Remove an old fenced attempt after DB CAS and worker acknowledgement."""

        if verified_stale_fence is not True:
            raise ValueError("the database must prove this parser fence is stale")
        self.finish_terminal_cleanup(task, verified_terminal=True)

    def discard_incomplete_stage(
        self,
        run_id: uuid.UUID,
        *,
        verified_no_live_lease: Literal[True],
    ) -> None:
        """Clear an interrupted pre-publication stage after a DB lease check."""

        if verified_no_live_lease is not True:
            raise ValueError("the database must prove the parser lease is not live")
        self._check_root(self.input_root)
        self._check_root(self.output_root)
        run_name = str(run_id)
        if run_name in self._root_jobs(self.input_root):
            raise ParserSpoolBusy("canonical job requires fenced acknowledgement")
        if self._root_jobs(self.output_root):
            raise ParserSpoolBusy("unresolved output must be reconciled first")
        lock = self.input_root / ".active.lock"
        if not lock.exists():
            return
        if lock.is_symlink() or not lock.is_file():
            raise RuntimeError("parser spool lock is unsafe")
        lock_owner = lock.read_text(encoding="ascii")
        if lock_owner not in ("", run_name):
            raise ParserSpoolBusy("parser spool lock belongs to another run")
        for entry in self.input_root.iterdir():
            if not re.fullmatch(r"\.staging\.[0-9a-f]{32}", entry.name):
                continue
            if entry.is_symlink() or not entry.is_dir():
                raise RuntimeError("parser staging directory is unsafe")
            for name in ("manifest.json", "source.bin"):
                path = entry / name
                if path.exists():
                    if path.is_symlink() or not path.is_file():
                        raise RuntimeError("parser staging file is unsafe")
                    path.unlink()
            if any(entry.iterdir()):
                raise RuntimeError("parser staging directory has unexpected contents")
            entry.rmdir()
        lock.unlink()
