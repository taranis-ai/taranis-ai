"""Refresh affected parent stories once per article statement."""

from pathlib import Path

from yoyo import step


__depends__ = {"20261201_01_b6T3k-report-revision-story-ids"}


def migrate(connection):
    definitions = Path(__file__).resolve().parents[1] / "core/sql/fulltext_search.sql"
    with connection.cursor() as cursor:
        cursor.execute(definitions.read_text(encoding="utf-8"))


steps = [
    step(
        migrate,
        """
DROP TRIGGER IF EXISTS trg_newsitem_insert_parent_vector ON news_item;
DROP TRIGGER IF EXISTS trg_newsitem_delete_parent_vector ON news_item;

CREATE OR REPLACE FUNCTION fts_refresh_parent_story_vector()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    old_story_id varchar(64);
    new_story_id varchar(64);
BEGIN
    IF TG_OP = 'INSERT' THEN
        new_story_id := NEW.story_id;
    ELSIF TG_OP = 'DELETE' THEN
        old_story_id := OLD.story_id;
    ELSE
        old_story_id := OLD.story_id;
        new_story_id := NEW.story_id;
    END IF;

    IF new_story_id IS NOT NULL THEN
        UPDATE story s
        SET search_vector = fts_build_story_search_vector(s.id)
        WHERE s.id = new_story_id;
    END IF;

    IF old_story_id IS NOT NULL AND old_story_id IS DISTINCT FROM new_story_id THEN
        UPDATE story s
        SET search_vector = fts_build_story_search_vector(s.id)
        WHERE s.id = old_story_id;
    END IF;

    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_newsitem_refresh_parent_story_vector ON news_item;
CREATE TRIGGER trg_newsitem_refresh_parent_story_vector
AFTER INSERT OR UPDATE OF story_id, title, content OR DELETE
ON news_item
FOR EACH ROW
EXECUTE FUNCTION fts_refresh_parent_story_vector();
""",
    )
]
