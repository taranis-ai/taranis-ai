import os
from contextlib import closing

import psycopg
import pytest
from yoyo import get_backend, read_migrations


def test_postgres_report_story_restrict_migration_round_trip():
    if not (uri := os.getenv("TARANIS_MIGRATION_TEST_DB_URI")):
        pytest.skip("Requires the migration harness's disposable PostgreSQL database")

    migration = next(m for m in read_migrations("migrations") if m.id == "20261217_01_lJiL0-restrict-report-item-story-story-delete")
    backend = get_backend(uri)
    # Temp tables shadow the real ones; everything is rolled back when the transaction ends.
    with closing(backend.connection), backend.transaction(rollback_on_exit=True), backend.connection.cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE story (id text PRIMARY KEY)")
        cursor.execute(
            """
            CREATE TEMP TABLE report_item_story (
                report_item_id text NOT NULL,
                story_id text NOT NULL,
                CONSTRAINT report_item_story_story_id_fkey FOREIGN KEY (story_id) REFERENCES story (id) ON DELETE CASCADE
            )
            """
        )
        cursor.execute("INSERT INTO story VALUES ('linked')")
        cursor.execute("INSERT INTO report_item_story VALUES ('report', 'linked')")

        def delete_story() -> bool:
            cursor.execute("SAVEPOINT delete_story")
            try:
                cursor.execute("DELETE FROM story WHERE id = 'linked'")
            except psycopg.errors.RestrictViolation:
                cursor.execute("ROLLBACK TO SAVEPOINT delete_story")
                return False
            return True

        def link_count() -> int:
            cursor.execute("SELECT count(*) FROM report_item_story WHERE story_id = 'linked'")
            return cursor.fetchone()[0]

        migration.process_steps(backend, "apply")
        assert not delete_story()
        assert link_count() == 1

        migration.process_steps(backend, "rollback")
        assert delete_story()
        assert link_count() == 0
