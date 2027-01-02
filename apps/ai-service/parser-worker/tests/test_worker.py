from __future__ import annotations

import hashlib
import io
import time
import zipfile
from pathlib import Path
from typing import cast
from uuid import uuid4

import pytest
from app.policies.parser import MediaType, ParserTask, validate_task_result
from app.policies.spool import ParserSpool, ParserSpoolBusy
from pydantic import ValidationError
from pypdf import PdfReader, PdfWriter

from parser_worker.worker import (
    DOCX_MIME,
    ParserRejected,
    WorkerLimits,
    parse_source,
    process_once,
)


def _task(source: bytes, media_type: MediaType, *, fence: int = 1) -> ParserTask:
    return ParserTask(
        run_id=uuid4(),
        policy_version_id=uuid4(),
        source_sha256=hashlib.sha256(source).hexdigest(),
        parser_version="policy-parser-v1",
        stage="PARSE",
        fencing_token=fence,
        media_type=media_type,
    )


def _pdf(text: str) -> bytes:
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (
            b"<< /Length "
            + str(len(content)).encode("ascii")
            + b" >>\nstream\n"
            + content
            + b"\nendstream"
        ),
    ]
    result = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, body in enumerate(objects, start=1):
        offsets.append(len(result))
        result.extend(f"{index} 0 obj\n".encode("ascii"))
        result.extend(body)
        result.extend(b"\nendobj\n")
    xref_offset = len(result)
    result.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    result.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        result.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    result.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(result)


def _encrypted_pdf() -> bytes:
    source = PdfReader(io.BytesIO(_pdf("secret")))
    writer = PdfWriter()
    writer.append(source)
    writer.encrypt("test-password")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _two_page_pdf() -> bytes:
    reader = PdfReader(io.BytesIO(_pdf("first page")))
    writer = PdfWriter()
    writer.append(reader)
    writer.add_blank_page()
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _docx(paragraphs: tuple[tuple[str, str], ...]) -> bytes:
    body: list[str] = []
    for style, text in paragraphs:
        style_xml = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        body.append(f"<w:p>{style_xml}<w:r><w:t>{text}</w:t></w:r></w:p>")
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/'
        'wordprocessingml/2006/main"><w:body>'
        + "".join(body)
        + "</w:body></w:document>"
    )
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
            'content-types"/>',
        )
        archive.writestr("word/document.xml", document)
    return output.getvalue()


def test_utf8_text_preserves_line_and_character_offsets() -> None:
    source = "Policy: α\n\nNever run [shell].\n".encode()
    task = _task(source, "text/plain")
    units = parse_source(source, task)
    assert [(unit.source_index, unit.text) for unit in units] == [
        (1, "Policy: α"),
        (3, "Never run [shell]."),
    ]
    assert (units[0].source_start, units[0].source_end) == (0, 9)
    assert (units[1].source_start, units[1].source_end) == (11, 29)


def test_pdf_extracts_page_text_and_preserves_page_number() -> None:
    source = _pdf("Policy amount is limited.")
    task = _task(source, "application/pdf")
    units = parse_source(source, task)
    assert len(units) == 1
    assert units[0].kind == "page"
    assert units[0].source_index == 1
    assert "Policy amount is limited." in units[0].text


def test_encrypted_pdf_is_rejected() -> None:
    source = _encrypted_pdf()
    task = _task(source, "application/pdf")
    with pytest.raises(ParserRejected, match="ENCRYPTED_DOCUMENT"):
        parse_source(source, task)


def test_pdf_page_and_text_limits_are_enforced() -> None:
    source = _pdf("a long policy sentence")
    task = _task(source, "application/pdf")
    with pytest.raises(ParserRejected, match="LIMIT_EXCEEDED"):
        parse_source(source, task, WorkerLimits(max_text_chars=3))
    two_pages = _two_page_pdf()
    task = _task(two_pages, "application/pdf")
    with pytest.raises(ParserRejected, match="LIMIT_EXCEEDED"):
        parse_source(two_pages, task, WorkerLimits(max_pdf_pages=1))


def test_docx_extracts_headings_and_does_not_follow_external_links() -> None:
    source = _docx(
        (
            ("Heading1", "Travel Policy"),
            ("", "Inspect https://example.invalid/policy as inert text."),
        )
    )
    task = _task(source, DOCX_MIME)
    units = parse_source(source, task)
    assert units[0].section_path == "Travel Policy"
    assert "example.invalid" in units[1].text


def test_docx_rejects_invalid_xml_and_compression_bombs() -> None:
    invalid = io.BytesIO()
    with zipfile.ZipFile(invalid, "w") as archive:
        archive.writestr("[Content_Types].xml", "ok")
        archive.writestr("word/document.xml", "<w:document")
    task = _task(invalid.getvalue(), DOCX_MIME)
    with pytest.raises(ParserRejected, match="MALFORMED_DOCUMENT"):
        parse_source(invalid.getvalue(), task)

    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "x")
        archive.writestr("word/document.xml", "x" * 100_000)
    bomb_bytes = bomb.getvalue()
    bomb_task = _task(bomb_bytes, DOCX_MIME)
    with pytest.raises(ParserRejected, match="LIMIT_EXCEEDED"):
        parse_source(bomb_bytes, bomb_task)


def test_docx_rejects_traversal_archive_member() -> None:
    malicious = io.BytesIO()
    with zipfile.ZipFile(malicious, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<root/>")
        archive.writestr("../outside.txt", "must not be extracted")
    source = malicious.getvalue()
    task = _task(source, DOCX_MIME)
    with pytest.raises(ParserRejected, match="MALFORMED_DOCUMENT"):
        parse_source(source, task)


@pytest.mark.parametrize(
    ("source", "media_type", "code"),
    [
        (b"not a pdf", "application/pdf", "INVALID_SIGNATURE"),
        (b"\xff\xfe", "text/plain", "MALFORMED_DOCUMENT"),
        (b"%PDF-1.4\nbroken", "application/pdf", "MALFORMED_DOCUMENT"),
        (b"PK\x03\x04no doc", DOCX_MIME, "MALFORMED_DOCUMENT"),
    ],
)
def test_bad_or_mismatched_content_fails_closed(
    source: bytes, media_type: str, code: str
) -> None:
    task = _task(source, cast(MediaType, media_type))
    with pytest.raises(ParserRejected, match=code):
        parse_source(source, task)


def test_task_schema_rejects_caller_paths_and_extra_fields() -> None:
    source = b"valid"
    task = _task(source, "text/plain")
    with pytest.raises(ValidationError):
        ParserTask.model_validate(
            {**task.model_dump(), "path": "../../etc/passwd"}, strict=True
        )


def test_worker_environment_cannot_raise_compiled_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from parser_worker.worker import MAX_INPUT_BYTES, WorkerLimits

    monkeypatch.setenv("PARSER_MAX_INPUT_BYTES", str(MAX_INPUT_BYTES + 1))
    with pytest.raises(ValueError, match="compiled safety ceiling"):
        WorkerLimits.from_environment()


def test_spool_duplicate_delivery_acknowledgement_and_cleanup(tmp_path: Path) -> None:
    input_root = tmp_path / "input"
    output_root = tmp_path / "output"
    input_root.mkdir()
    output_root.mkdir()
    spool = ParserSpool(input_root, output_root)
    source = b"policy text\n"
    task = _task(source, "text/plain")

    spool.stage(task, source)
    spool.stage(task, source)  # exact stage replay is a no-op
    assert process_once(input_root, output_root)
    result = spool.read_result(task)
    validate_task_result(task, result)
    assert result.status == "SUCCEEDED"
    assert not process_once(input_root, output_root)  # no second publication

    with pytest.raises(ParserSpoolBusy):
        spool.stage(_task(b"another", "text/plain"), b"another")
    spool.acknowledge(task, "ACCEPTED")
    assert process_once(input_root, output_root)
    spool.finish_terminal_cleanup(task, verified_terminal=True)
    assert list(input_root.iterdir()) == []
    assert list(output_root.iterdir()) == []


def test_stale_fence_output_is_rejected_and_recovered(tmp_path: Path) -> None:
    input_root = tmp_path / "input"
    output_root = tmp_path / "output"
    input_root.mkdir()
    output_root.mkdir()
    spool = ParserSpool(input_root, output_root)
    source = b"policy text"
    old_task = _task(source, "text/plain", fence=1)
    spool.stage(old_task, source)
    process_once(input_root, output_root)

    new_task = old_task.model_copy(update={"fencing_token": 2})
    with pytest.raises(ValueError, match="does not match"):
        spool.read_result(new_task)
    spool.acknowledge(old_task, "DISCARDED")
    process_once(input_root, output_root)
    spool.finish_terminal_cleanup(old_task, verified_terminal=True)

    spool.stage(new_task, source)
    process_once(input_root, output_root)
    assert spool.read_result(new_task).fencing_token == 2


def test_worker_rejects_symlink_source(tmp_path: Path) -> None:
    input_root = tmp_path / "input"
    output_root = tmp_path / "output"
    input_root.mkdir()
    output_root.mkdir()
    source = b"safe"
    task = _task(source, "text/plain")
    spool = ParserSpool(input_root, output_root)
    spool.stage(task, source)
    job_dir = input_root / str(task.run_id)
    (job_dir / "source.bin").unlink()
    (job_dir / "source.bin").symlink_to(tmp_path / "outside")
    (tmp_path / "outside").write_bytes(source)
    with pytest.raises(OSError):
        process_once(input_root, output_root)


def test_worker_cleans_partial_output_after_crash_and_retries(tmp_path: Path) -> None:
    input_root = tmp_path / "input"
    output_root = tmp_path / "output"
    input_root.mkdir()
    output_root.mkdir()
    source = b"recover me"
    task = _task(source, "text/plain")
    spool = ParserSpool(input_root, output_root)
    spool.stage(task, source)
    partial = output_root / str(task.run_id)
    partial.mkdir()
    (partial / ".result.0123456789abcdef0123456789abcdef.tmp").write_bytes(b"partial")
    assert process_once(input_root, output_root)
    assert spool.read_result(task).status == "SUCCEEDED"


def test_expired_worker_lease_can_clear_only_incomplete_staging(
    tmp_path: Path,
) -> None:
    input_root = tmp_path / "input"
    output_root = tmp_path / "output"
    input_root.mkdir()
    output_root.mkdir()
    spool = ParserSpool(input_root, output_root)
    run_id = uuid4()
    (input_root / ".active.lock").write_text(str(run_id), encoding="ascii")
    staging = input_root / ".staging.0123456789abcdef0123456789abcdef"
    staging.mkdir()
    (staging / "source.bin").write_bytes(b"partial")
    spool.discard_incomplete_stage(run_id, verified_no_live_lease=True)
    assert list(input_root.iterdir()) == []


def test_worker_timeout_produces_safe_failure_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parser_worker.worker as worker

    input_root = tmp_path / "input"
    output_root = tmp_path / "output"
    input_root.mkdir()
    output_root.mkdir()
    source = b"policy text"
    task = _task(source, "text/plain")
    spool = ParserSpool(input_root, output_root)
    spool.stage(task, source)

    def slow_parse(
        _source: bytes, _task: ParserTask, _limits: WorkerLimits
    ) -> tuple[()]:
        time.sleep(2)
        return ()

    monkeypatch.setattr(worker, "parse_source", slow_parse)
    assert process_once(
        input_root,
        output_root,
        WorkerLimits(max_process_seconds=1),
    )
    result = spool.read_result(task)
    assert result.status == "FAILED"
    assert result.failure_code == "TIMEOUT"


def test_oversized_serialized_result_becomes_safe_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import parser_worker.worker as worker

    input_root = tmp_path / "input"
    output_root = tmp_path / "output"
    input_root.mkdir()
    output_root.mkdir()
    source = b"small text that exceeds the deliberately tiny result envelope"
    task = _task(source, "text/plain")
    spool = ParserSpool(input_root, output_root)
    spool.stage(task, source)
    monkeypatch.setattr(worker, "MAX_RESULT_BYTES", 512)
    assert process_once(input_root, output_root)
    result = spool.read_result(task)
    assert result.status == "FAILED"
    assert result.failure_code == "LIMIT_EXCEEDED"


def test_result_bytes_are_not_accepted_for_another_run(tmp_path: Path) -> None:
    input_root = tmp_path / "input"
    output_root = tmp_path / "output"
    input_root.mkdir()
    output_root.mkdir()
    spool = ParserSpool(input_root, output_root)
    source = b"policy"
    task = _task(source, "text/plain")
    spool.stage(task, source)
    process_once(input_root, output_root)
    wrong_task = task.model_copy(update={"run_id": uuid4()})
    with pytest.raises((FileNotFoundError, ValueError)):
        spool.read_result(wrong_task)
