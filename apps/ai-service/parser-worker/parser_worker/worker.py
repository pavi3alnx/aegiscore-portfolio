"""No-network parser process for a single fenced policy-document job."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import signal
import stat
import time
import uuid
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Literal
from xml.etree import ElementTree

from app.policies.parser import (
    MediaType,
    ParsedUnit,
    ParserAcknowledgement,
    ParserFailureCode,
    ParserResult,
    ParserTask,
    units_digest,
)
from pydantic import ValidationError
from pypdf import PdfReader

LOGGER = logging.getLogger("aegiscore.parser_worker")
PARSER_VERSION = "policy-parser-v1"
MAX_INPUT_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 200
MAX_TEXT_CHARS = 5 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 2048
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
MAX_MANIFEST_BYTES = 16 * 1024
MAX_RESULT_BYTES = 8 * 1024 * 1024
MAX_PROCESS_SECONDS = 60
POLL_SECONDS = 0.5
UUID_NAME = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
PDF_SIGNATURE = re.compile(rb"^%PDF-[12]\.[0-9]")
DOCX_MIME: MediaType = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)
WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class ParserRejected(Exception):
    """An expected fail-closed document rejection with a safe public code."""

    def __init__(self, code: ParserFailureCode) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class WorkerLimits:
    max_input_bytes: int = MAX_INPUT_BYTES
    max_pdf_pages: int = MAX_PDF_PAGES
    max_text_chars: int = MAX_TEXT_CHARS
    max_archive_entries: int = MAX_ARCHIVE_ENTRIES
    max_uncompressed_bytes: int = MAX_UNCOMPRESSED_BYTES
    max_compression_ratio: int = MAX_COMPRESSION_RATIO
    max_process_seconds: int = MAX_PROCESS_SECONDS

    @classmethod
    def from_environment(cls) -> WorkerLimits:
        values = {
            "max_input_bytes": _positive_int("PARSER_MAX_INPUT_BYTES", MAX_INPUT_BYTES),
            "max_pdf_pages": _positive_int("PARSER_MAX_PDF_PAGES", MAX_PDF_PAGES),
            "max_text_chars": _positive_int("PARSER_MAX_TEXT_CHARS", MAX_TEXT_CHARS),
            "max_archive_entries": _positive_int(
                "PARSER_MAX_ARCHIVE_ENTRIES", MAX_ARCHIVE_ENTRIES
            ),
            "max_uncompressed_bytes": _positive_int(
                "PARSER_MAX_UNCOMPRESSED_BYTES", MAX_UNCOMPRESSED_BYTES
            ),
            "max_compression_ratio": _positive_int(
                "PARSER_MAX_COMPRESSION_RATIO", MAX_COMPRESSION_RATIO
            ),
            "max_process_seconds": _positive_int(
                "PARSER_MAX_PROCESS_SECONDS", MAX_PROCESS_SECONDS
            ),
        }
        hard_limits = {
            "max_input_bytes": MAX_INPUT_BYTES,
            "max_pdf_pages": MAX_PDF_PAGES,
            "max_text_chars": MAX_TEXT_CHARS,
            "max_archive_entries": MAX_ARCHIVE_ENTRIES,
            "max_uncompressed_bytes": MAX_UNCOMPRESSED_BYTES,
            "max_compression_ratio": MAX_COMPRESSION_RATIO,
            "max_process_seconds": MAX_PROCESS_SECONDS,
        }
        if any(values[key] > maximum for key, maximum in hard_limits.items()):
            raise ValueError("parser environment limit exceeds compiled safety ceiling")
        return cls(**values)


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _read_regular_file(directory: Path, filename: str, limit: int) -> bytes:
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            filename,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory_fd,
        )
    finally:
        os.close(directory_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ParserRejected("LIMIT_EXCEEDED")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                raise ParserRejected("LIMIT_EXCEEDED")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _validate_job_directory(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("parser spool entry is not a directory")
    if path.resolve(strict=True) != path.absolute():
        raise RuntimeError("parser spool path escaped its configured root")


def _list_job_dirs(root: Path, *, input_root: bool = False) -> set[str]:
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError("parser spool root is unavailable")
    result: set[str] = set()
    for entry in root.iterdir():
        if input_root and (
            entry.name == ".active.lock"
            or re.fullmatch(r"\.staging\.[0-9a-f]{32}", entry.name)
        ):
            continue
        if not input_root and entry.name == ".worker.lock":
            if entry.is_symlink() or not entry.is_file():
                raise RuntimeError("parser worker lock is unsafe")
            continue
        if UUID_NAME.fullmatch(entry.name) is None:
            raise RuntimeError("parser spool contains a non-canonical entry")
        _validate_job_directory(entry)
        result.add(entry.name)
    return result


def _canonical_bytes(model: Any) -> bytes:
    return json.dumps(
        model.model_dump(mode="json"),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _check_source_digest(source: bytes, task: ParserTask) -> None:
    if hashlib.sha256(source).hexdigest() != task.source_sha256:
        raise ParserRejected("INVALID_SIGNATURE")


def _check_text_limit(units: list[ParsedUnit], limits: WorkerLimits) -> None:
    if sum(len(unit.text) for unit in units) > limits.max_text_chars:
        raise ParserRejected("LIMIT_EXCEEDED")
    if len(units) > 100_000:
        raise ParserRejected("LIMIT_EXCEEDED")


def _parse_text(source: bytes, limits: WorkerLimits) -> list[ParsedUnit]:
    try:
        decoded = source.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ParserRejected("MALFORMED_DOCUMENT") from exc
    if "\x00" in decoded:
        raise ParserRejected("MALFORMED_DOCUMENT")
    units: list[ParsedUnit] = []
    offset = 0
    for line_number, line in enumerate(decoded.splitlines(keepends=True), start=1):
        content = line.rstrip("\r\n")
        if content.strip():
            units.append(
                ParsedUnit(
                    kind="line",
                    source_index=line_number,
                    text=content,
                    source_start=offset,
                    source_end=offset + len(content),
                )
            )
        offset += len(line)
    if not decoded and source:
        raise ParserRejected("MALFORMED_DOCUMENT")
    _check_text_limit(units, limits)
    return units


def _parse_pdf(source: bytes, limits: WorkerLimits) -> list[ParsedUnit]:
    if PDF_SIGNATURE.match(source[:16]) is None:
        raise ParserRejected("INVALID_SIGNATURE")
    try:
        reader = PdfReader(BytesIO(source), strict=True)
        if reader.is_encrypted:
            raise ParserRejected("ENCRYPTED_DOCUMENT")
        if len(reader.pages) > limits.max_pdf_pages:
            raise ParserRejected("LIMIT_EXCEEDED")
        units = []
        for page_number, page in enumerate(reader.pages, start=1):
            text = page.extract_text() or ""
            if text.strip():
                units.append(
                    ParsedUnit(kind="page", source_index=page_number, text=text)
                )
            _check_text_limit(units, limits)
    except ParserRejected:
        raise
    except Exception as exc:
        raise ParserRejected("MALFORMED_DOCUMENT") from exc
    return units


def _safe_zip_members(
    archive: zipfile.ZipFile, limits: WorkerLimits
) -> dict[str, zipfile.ZipInfo]:
    infos = archive.infolist()
    if len(infos) > limits.max_archive_entries:
        raise ParserRejected("LIMIT_EXCEEDED")
    total_size = 0
    members: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        name = info.filename
        if (
            "\x00" in name
            or "\\" in name
            or name.startswith("/")
            or any(part in ("", ".", "..") for part in name.rstrip("/").split("/"))
        ):
            raise ParserRejected("MALFORMED_DOCUMENT")
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode) or info.flag_bits & 0x1:
            raise ParserRejected("MALFORMED_DOCUMENT")
        total_size += info.file_size
        if total_size > limits.max_uncompressed_bytes:
            raise ParserRejected("LIMIT_EXCEEDED")
        if info.file_size and (
            info.compress_size == 0
            or info.file_size > info.compress_size * limits.max_compression_ratio
        ):
            raise ParserRejected("LIMIT_EXCEEDED")
        if name in members:
            raise ParserRejected("MALFORMED_DOCUMENT")
        members[name] = info
    if "[Content_Types].xml" not in members or "word/document.xml" not in members:
        raise ParserRejected("INVALID_SIGNATURE")
    return members


def _parse_docx(source: bytes, limits: WorkerLimits) -> list[ParsedUnit]:
    if not source.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        raise ParserRejected("INVALID_SIGNATURE")
    try:
        with zipfile.ZipFile(BytesIO(source), mode="r") as archive:
            members = _safe_zip_members(archive, limits)
            info = members["word/document.xml"]
            if info.file_size > limits.max_text_chars * 4:
                raise ParserRejected("LIMIT_EXCEEDED")
            xml = archive.read(info)
        upper_xml = xml.upper()
        if b"<!DOCTYPE" in upper_xml or b"<!ENTITY" in upper_xml:
            raise ParserRejected("MALFORMED_DOCUMENT")
        root = ElementTree.fromstring(xml)
    except ParserRejected:
        raise
    except Exception as exc:
        raise ParserRejected("MALFORMED_DOCUMENT") from exc

    if root.find(f".//{WORD_NS}altChunk") is not None:
        raise ParserRejected("MALFORMED_DOCUMENT")
    units: list[ParsedUnit] = []
    heading_stack: list[tuple[int, str]] = []
    for paragraph_number, paragraph in enumerate(root.iter(f"{WORD_NS}p"), start=1):
        text = "".join(node.text or "" for node in paragraph.iter(f"{WORD_NS}t"))
        if not text.strip():
            continue
        style = paragraph.find(f"./{WORD_NS}pPr/{WORD_NS}pStyle")
        style_name = "" if style is None else style.get(f"{WORD_NS}val", "")
        if style_name.lower().startswith("heading"):
            try:
                level = min(6, max(1, int(style_name.removeprefix("Heading").strip())))
            except ValueError:
                level = 1
            heading_stack = [item for item in heading_stack if item[0] < level]
            heading_stack.append((level, text))
        section = " > ".join(title for _, title in heading_stack)
        units.append(
            ParsedUnit(
                kind="paragraph",
                source_index=paragraph_number,
                section_path=section,
                text=text,
            )
        )
        _check_text_limit(units, limits)
    return units


def parse_source(
    source: bytes, task: ParserTask, limits: WorkerLimits | None = None
) -> tuple[ParsedUnit, ...]:
    """Parse only the fixed media allowlist without extracting archive members."""

    effective = limits or WorkerLimits()
    if len(source) > effective.max_input_bytes:
        raise ParserRejected("LIMIT_EXCEEDED")
    _check_source_digest(source, task)
    if task.media_type == "text/plain":
        units = _parse_text(source, effective)
    elif task.media_type == "application/pdf":
        units = _parse_pdf(source, effective)
    elif task.media_type == DOCX_MIME:
        units = _parse_docx(source, effective)
    else:
        raise ParserRejected("UNSUPPORTED_MEDIA")
    if not units:
        raise ParserRejected("NO_TEXT")
    _check_text_limit(list(units), effective)
    return tuple(units)


def _result_for(
    task: ParserTask,
    units: tuple[ParsedUnit, ...],
    failure_code: ParserFailureCode | None,
) -> ParserResult:
    status: Literal["SUCCEEDED", "FAILED"]
    if failure_code is None:
        status = "SUCCEEDED"
    else:
        status = "FAILED"
    return ParserResult(
        run_id=task.run_id,
        policy_version_id=task.policy_version_id,
        source_sha256=task.source_sha256,
        parser_version=task.parser_version,
        stage=task.stage,
        fencing_token=task.fencing_token,
        status=status,
        failure_code=failure_code,
        units=units,
        output_sha256=units_digest(units),
    )


def _atomic_publish(output_dir: Path, result: ParserResult) -> None:
    if output_dir.is_symlink() or not output_dir.is_dir():
        raise RuntimeError("parser output directory is unsafe")
    payload = _canonical_bytes(result)
    if len(payload) > MAX_RESULT_BYTES:
        raise ParserRejected("LIMIT_EXCEEDED")
    fd_dir = os.open(output_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    temporary = f".result.{uuid.uuid4().hex}.tmp"
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o640,
        dir_fd=fd_dir,
    )
    try:
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
        os.fsync(fd)
        os.link(
            temporary,
            "result.json",
            src_dir_fd=fd_dir,
            dst_dir_fd=fd_dir,
            follow_symlinks=False,
        )
        os.unlink(temporary, dir_fd=fd_dir)
        os.fsync(fd_dir)
    finally:
        os.close(fd)
        os.close(fd_dir)


def _read_task(job_dir: Path) -> tuple[ParserTask, bytes]:
    manifest = _read_regular_file(job_dir, "manifest.json", MAX_MANIFEST_BYTES)
    source = _read_regular_file(job_dir, "source.bin", MAX_INPUT_BYTES)
    try:
        task = ParserTask.model_validate_json(manifest, strict=True)
    except ValidationError as exc:
        raise ParserRejected("MALFORMED_DOCUMENT") from exc
    if task.parser_version != PARSER_VERSION:
        raise ParserRejected("UNSUPPORTED_MEDIA")
    return task, source


def _remove_output(output_dir: Path) -> None:
    if output_dir.is_symlink() or not output_dir.is_dir():
        raise RuntimeError("parser output directory is unsafe")
    for entry in output_dir.iterdir():
        if entry.name != "result.json" and not re.fullmatch(
            r"\.result\.[0-9a-f]{32}\.tmp", entry.name
        ):
            raise RuntimeError("parser output contains an unexpected file")
        if entry.is_symlink() or not entry.is_file():
            raise RuntimeError("parser output contains an unsafe file")
        entry.unlink()
    output_dir.rmdir()


def _process_ack(job_dir: Path, output_root: Path, task: ParserTask) -> None:
    ack_data = _read_regular_file(job_dir, "ack.json", MAX_MANIFEST_BYTES)
    try:
        ack = ParserAcknowledgement.model_validate_json(ack_data, strict=True)
    except ValidationError as exc:
        raise RuntimeError("parser acknowledgement is invalid") from exc
    if (
        ack.run_id != task.run_id
        or ack.policy_version_id != task.policy_version_id
        or ack.source_sha256 != task.source_sha256
        or ack.parser_version != task.parser_version
        or ack.stage != task.stage
        or ack.fencing_token != task.fencing_token
    ):
        raise RuntimeError("parser acknowledgement does not match task")
    output_dir = output_root / str(task.run_id)
    if output_dir.exists():
        _remove_output(output_dir)
    LOGGER.info(
        "parser spool acknowledged run=%s disposition=%s",
        task.run_id,
        ack.disposition,
    )


def process_once(
    input_root: Path,
    output_root: Path,
    limits: WorkerLimits | None = None,
) -> bool:
    """Process or acknowledge the only worker-visible job; never claim DB work."""

    inputs = _list_job_dirs(input_root, input_root=True)
    outputs = _list_job_dirs(output_root)
    if len(inputs) > 1 or len(outputs) > 1:
        raise RuntimeError("parser spool concurrency limit was exceeded")
    if not inputs:
        if outputs:
            raise RuntimeError("unresolved parser output blocks new jobs")
        return False
    run_name = next(iter(inputs))
    if outputs and run_name not in outputs:
        raise RuntimeError("unresolved parser output belongs to another run")
    job_dir = input_root / run_name
    task, source = _read_task(job_dir)
    if str(task.run_id) != run_name:
        raise RuntimeError("parser run directory does not match manifest")
    names = {entry.name for entry in job_dir.iterdir()}
    allowed = {"manifest.json", "source.bin", "ack.json"}
    allowed.update(
        entry.name
        for entry in job_dir.iterdir()
        if re.fullmatch(r"\.ack\.[0-9a-f]{32}\.tmp", entry.name)
    )
    if names - allowed or not {"manifest.json", "source.bin"} <= names:
        raise RuntimeError("parser input directory contains unexpected files")
    if "ack.json" in names:
        _process_ack(job_dir, output_root, task)
        return True
    output_dir = output_root / run_name
    if output_dir.exists():
        if (output_dir / "result.json").exists():
            return False
        _remove_output(output_dir)
    os.mkdir(output_dir, 0o2770)
    effective = limits or WorkerLimits.from_environment()
    timer_set = False
    previous_handler = signal.signal(signal.SIGALRM, _timeout_handler)
    try:
        signal.setitimer(signal.ITIMER_REAL, effective.max_process_seconds)
        timer_set = True
        units = parse_source(source, task, effective)
        result = _result_for(task, units, None)
    except ParserRejected as exc:
        result = _result_for(task, (), exc.code)
    except (ValidationError, OSError, ValueError):
        result = _result_for(task, (), "WORKER_ERROR")
    finally:
        if timer_set:
            signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
    try:
        _atomic_publish(output_dir, result)
    except ParserRejected as exc:
        failure = _result_for(task, (), exc.code)
        _atomic_publish(output_dir, failure)
    except FileExistsError:
        # A prior process already published this fenced run. Never overwrite it.
        return False
    LOGGER.info(
        "parser result published run=%s status=%s",
        task.run_id,
        result.status,
    )
    return True


def _timeout_handler(_signum: int, _frame: Any) -> None:
    raise ParserRejected("TIMEOUT")


def run(input_root: Path, output_root: Path, poll_seconds: float) -> None:
    signal.signal(signal.SIGALRM, _timeout_handler)
    output_root.mkdir(mode=0o2770, parents=True, exist_ok=True)
    lock_path = output_root / ".worker.lock"
    lock_fd = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o640,
    )
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(lock_fd)
        raise RuntimeError("another parser worker holds the spool lock") from exc
    try:
        while True:
            try:
                process_once(input_root, output_root)
            except Exception:
                LOGGER.exception("parser worker blocked by an unsafe spool state")
                raise
            time.sleep(poll_seconds)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def main() -> None:
    parser = argparse.ArgumentParser(prog="aegiscore-parser-worker")
    parser.add_argument("--input-root", default="/var/spool/aegiscore/parser-input")
    parser.add_argument("--output-root", default="/var/spool/aegiscore/parser-output")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    input_root = Path(args.input_root)
    output_root = Path(args.output_root)
    if args.once:
        process_once(input_root, output_root)
    else:
        run(input_root, output_root, POLL_SECONDS)


if __name__ == "__main__":
    main()
