import json
import os
from contextlib import closing

import pytest
from yoyo import get_backend, read_migrations


def test_postgres_report_revision_migration_preserves_historical_membership():
    if not (uri := os.getenv("TARANIS_MIGRATION_TEST_DB_URI")):
        pytest.skip("Requires the migration harness's disposable PostgreSQL database")

    migration = next(m for m in read_migrations("migrations") if m.id == "20261201_01_b6T3k-report-revision-story-ids")
    backend = get_backend(uri)
    with closing(backend.connection), backend.transaction(), backend.connection.cursor() as cursor:
        cursor.execute("CREATE TEMP TABLE report_revision (id text PRIMARY KEY, data json NOT NULL) ON COMMIT DROP")
        story = {"id": "deleted", "title": "Former title", "links": ["https://example.org"]}
        render_data = {"story_choices": [story], "keep": True}
        attributes = [{"value": "deleted", "render_data": render_data}, {"value": "Report text", "render_data": None}]
        snapshot = {"title": "Historical report", "stories": ["kept", story], "grouped_attributes": [{"attributes": attributes}]}
        cursor.execute("INSERT INTO report_revision VALUES (%s, %s::json)", ("old", json.dumps(snapshot)))

        snapshot["stories"] = ["kept", "deleted"]
        render_data["story_choices"] = [{"id": "deleted"}]
        for _ in range(2):
            migration.process_steps(backend, "apply")
            cursor.execute("SELECT data FROM report_revision WHERE id = 'old'")
            assert cursor.fetchone()[0] == snapshot
