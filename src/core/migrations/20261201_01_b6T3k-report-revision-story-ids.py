"""Keep historical Story IDs in report revisions and discard embedded Story metadata."""

import json

from yoyo import step


__depends__ = {"20261126_01_s7Q3c-index-news-item-source-story"}


def strip_story_metadata(data):
    changed = False
    stories = data.get("stories") or []
    for index, story in enumerate(stories):
        if isinstance(story, dict) and "id" in story:
            stories[index] = story["id"]
            changed = True

    for group in data.get("grouped_attributes") or []:
        for attribute in group.get("attributes") or []:
            render_data = attribute.get("render_data")
            if not isinstance(render_data, dict):
                continue
            choices = render_data.get("story_choices")
            if not isinstance(choices, list):
                continue
            for index, choice in enumerate(choices):
                if isinstance(choice, dict) and "id" in choice and choice.keys() != {"id"}:
                    choices[index] = {"id": choice["id"]}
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
