"""Persist exact parser-unit provenance for policy chunks.

Revision ID: 20261229_0004
Revises: 20261229_0003
Create Date: 2026-12-29
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import text

from alembic import op

revision: str = "20261229_0004"
down_revision: str | Sequence[str] | None = "20261229_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    has_chunks = bind.execute(
        text("SELECT EXISTS (SELECT 1 FROM ai.policy_chunk)")
    ).scalar_one()
    if has_chunks:
        raise RuntimeError(
            "Cannot add exact chunk source mapping while policy chunks exist; "
            "preserve the rows and perform an owner-reviewed mapping backfill first"
        )

    op.execute(
        "ALTER TABLE ai.policy_chunk "
        "ADD COLUMN source_unit_kind text NOT NULL, "
        "ADD COLUMN source_unit_start integer NOT NULL, "
        "ADD COLUMN source_unit_end integer NOT NULL"
    )
    op.create_check_constraint(
        "policy_chunk_source_unit_kind_check",
        "policy_chunk",
        "source_unit_kind IN ('page', 'paragraph', 'line')",
        schema="ai",
    )
    op.create_check_constraint(
        "policy_chunk_source_unit_range_check",
        "policy_chunk",
        "source_unit_start > 0 AND source_unit_end >= source_unit_start",
        schema="ai",
    )
    op.create_check_constraint(
        "policy_chunk_source_unit_page_check",
        "policy_chunk",
        "(source_unit_kind = 'page') = (page_start IS NOT NULL) "
        "AND (source_unit_kind <> 'page' OR "
        "(page_start = source_unit_start AND page_end = source_unit_end "
        "AND source_unit_start = source_unit_end))",
        schema="ai",
    )
    op.create_check_constraint(
        "policy_chunk_source_unit_offsets_check",
        "policy_chunk",
        "(source_unit_kind = 'line') = (source_start IS NOT NULL) "
        "AND (source_unit_kind <> 'line' OR source_end > source_start)",
        schema="ai",
    )


def downgrade() -> None:
    has_chunks = (
        op.get_bind()
        .execute(text("SELECT EXISTS (SELECT 1 FROM ai.policy_chunk)"))
        .scalar_one()
    )
    if has_chunks:
        raise RuntimeError(
            "Refusing to remove exact chunk source mapping while policy chunks exist"
        )
    for name in (
        "policy_chunk_source_unit_offsets_check",
        "policy_chunk_source_unit_page_check",
        "policy_chunk_source_unit_range_check",
        "policy_chunk_source_unit_kind_check",
    ):
        op.drop_constraint(name, "policy_chunk", schema="ai", type_="check")
    op.drop_column("policy_chunk", "source_unit_end", schema="ai")
    op.drop_column("policy_chunk", "source_unit_start", schema="ai")
    op.drop_column("policy_chunk", "source_unit_kind", schema="ai")
