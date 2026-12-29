import os

import pytest
from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import connections

from sync_worker.seed_mock_pos import get_sync_writer_connection, seed_mock_pos
from sync_worker.sync_pos import (
    ensure_pos_medallions_inspection_columns,
    ensure_pos_parts_order_lines_table,
    ensure_pos_statement_tables,
    ensure_pos_unassigned_tolls_table,
)

TEST_DB_NAME = os.getenv("POSTGRES_TEST_DB", "test_fleet_2_0")


@pytest.fixture(autouse=True)
def clear_django_cache():
    """Ensure isolated Django cache state before and after every test."""
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(scope="session", autouse=True)
def configure_test_static_root(tmp_path_factory):
    """Point STATIC_ROOT at an existing temp dir so WhiteNoise emits zero warnings in pytest."""
    settings.STATIC_ROOT = tmp_path_factory.mktemp("staticfiles")


@pytest.fixture(scope="session")
def django_db_setup(django_db_blocker):
    """
    Use the pre-created test_fleet_2_0 database (initialized by db/init.sql)
    instead of pytest-django's default setup_databases(), so web_app never
    requires CREATEDB privileges.
    """
    with django_db_blocker.unblock():
        connections.close_all()
        settings.DATABASES["default"]["NAME"] = TEST_DB_NAME
        connections.databases["default"]["NAME"] = TEST_DB_NAME
        connections["default"].settings_dict["NAME"] = TEST_DB_NAME
        connections["default"].close()
        call_command("migrate", verbosity=0, interactive=False)
        sw_conn = get_sync_writer_connection(dbname=TEST_DB_NAME)
        try:
            with sw_conn.cursor() as cur:
                ensure_pos_medallions_inspection_columns(cur)
                ensure_pos_unassigned_tolls_table(cur)
                ensure_pos_parts_order_lines_table(cur)
                ensure_pos_statement_tables(cur)
            sw_conn.commit()
        finally:
            sw_conn.close()


@pytest.fixture
def sync_writer_conn():
    """Direct psycopg connection as sync_writer against test_fleet_2_0."""
    conn = get_sync_writer_connection(dbname=TEST_DB_NAME)
    try:
        yield conn
    finally:
        conn.close()


@pytest.fixture
def seeded_pos_mirror(sync_writer_conn):
    """Ensure test_fleet_2_0's pos_mirror tables have fresh synthetic data."""
    seed_mock_pos(sync_writer_conn)
    return sync_writer_conn
