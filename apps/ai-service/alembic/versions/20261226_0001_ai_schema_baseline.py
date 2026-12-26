"""Establish the initial Alembic revision for the AI-owned schema.

Revision ID: 20261226_0001
Revises:
Create Date: 2026-12-26
"""

from collections.abc import Sequence

revision: str = "20261226_0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No Phase 1 tables are required; ai.alembic_version records ownership."""


def downgrade() -> None:
    """Keep the AI schema and its version table for safe future revisions."""
