"""Alembic environment for the AI-owned PostgreSQL schema."""

from __future__ import annotations

import os
from logging.config import fileConfig

import psycopg
from sqlalchemy import create_engine, pool

from alembic import context
from app.db.identity import database_url_from_environment, verify_migration_database

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = None


def run_migrations_offline() -> None:
    raise RuntimeError(
        "Offline AI migrations are refused because the database identity "
        "must be checked before any migration operation"
    )


def run_migrations_online() -> None:
    try:
        database_url = database_url_from_environment("AI_MIGRATION_DATABASE_URL")
    except RuntimeError:
        raise RuntimeError(
            "AI migration database connection is not configured"
        ) from None
    expected_database = os.environ.get("AI_MIGRATION_EXPECTED_DATABASE")
    if not expected_database:
        raise RuntimeError(
            "AI_MIGRATION_EXPECTED_DATABASE must be explicitly configured"
        )

    raw_connection = psycopg.connect(database_url)
    try:
        # Check with psycopg before SQLAlchemy performs dialect discovery SQL.
        verify_migration_database(raw_connection, expected_database)
        raw_connection.commit()
        with raw_connection.cursor() as cursor:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace "
                "WHERE nspname = 'ai')"
            )
            schema_exists = cursor.fetchone()
        if schema_exists != (True,):
            raise RuntimeError(
                "The AI schema must be provisioned before running migrations"
            )
        raw_connection.rollback()
        connectable = create_engine(
            "postgresql+psycopg://",
            creator=lambda: raw_connection,
            poolclass=pool.NullPool,
            hide_parameters=True,
        )
        try:
            with connectable.connect() as connection:
                # Keep Alembic's transaction independent of driver initialization.
                if connection.in_transaction():
                    connection.rollback()
                context.configure(
                    connection=connection,
                    target_metadata=target_metadata,
                    version_table_schema="ai",
                    compare_type=True,
                )
                with context.begin_transaction():
                    context.run_migrations()
        finally:
            connectable.dispose()
    finally:
        raw_connection.close()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
