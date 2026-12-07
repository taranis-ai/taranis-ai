"""Keep historical Story IDs in report revisions and discard embedded Story metadata."""

import json

from models.revision_diff import report_revision_story_ids
from yoyo import step


__depends__ = {"20261126_01_s7Q3c-index-news-item-source-story"}


def strip_story_metadata(data):
    changed = False
    stories = data.get("stories")
    if stories is not None and stories != (ids := report_revision_story_ids(stories)):
        data["stories"] = ids
        changed = True

    for group in data.get("grouped_attributes") or []:
        for attribute in group.get("attributes") or []:
            render_data = attribute.get("render_data")
            if not isinstance(render_data, dict):
                continue
            choices = render_data.get("story_choices")
            if not isinstance(choices, list):
                continue
            story_choices = [{"id": story_id} for story_id in report_revision_story_ids(choices)]
            if choices != story_choices:
                render_data["story_choices"] = story_choices
                changed = True
    return changed


def migrate(connection):
    with connection.cursor(name="report_revision_stories") as revisions, connection.cursor() as updates:
        revisions.execute("SELECT id, data FROM report_revision")
        while batch := revisions.fetchmany(100):
            changes = []
            for revision_id, data in batch:
                if strip_story_metadata(data):
                    changes.append((json.dumps(data), revision_id))
            if changes:
                updates.executemany("UPDATE report_revision SET data = %s::json WHERE id = %s", changes)


# Historical metadata cannot be reconstructed from current Stories, which can change or be deleted.
steps = [step(migrate)]
