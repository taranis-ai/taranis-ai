-- Refresh each affected story once per article statement.
-- depends: 20261201_01_b6T3k-report-revision-story-ids

-- INSERT and DELETE expose the affected rows under the same transition-table name.
CREATE OR REPLACE FUNCTION fts_refresh_parent_story_vector()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        UPDATE story s SET search_vector = fts_build_story_search_vector(s.id)
        WHERE s.id IN (
            SELECT parent.id
            FROM old_items o FULL JOIN new_items n USING (id)
            CROSS JOIN LATERAL (VALUES (o.story_id), (n.story_id)) AS parent(id)
            WHERE (o.story_id, o.title, o.content) IS DISTINCT FROM (n.story_id, n.title, n.content)
        );
    ELSE
        UPDATE story s SET search_vector = fts_build_story_search_vector(s.id)
        WHERE s.id IN (SELECT story_id FROM changed_items);
    END IF;

    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_newsitem_refresh_parent_story_vector ON news_item;
CREATE TRIGGER trg_newsitem_refresh_parent_story_vector
AFTER UPDATE ON news_item REFERENCING OLD TABLE AS old_items NEW TABLE AS new_items
FOR EACH STATEMENT
EXECUTE FUNCTION fts_refresh_parent_story_vector();

DROP TRIGGER IF EXISTS trg_newsitem_insert_parent_vector ON news_item;
CREATE TRIGGER trg_newsitem_insert_parent_vector
AFTER INSERT ON news_item REFERENCING NEW TABLE AS changed_items
FOR EACH STATEMENT
EXECUTE FUNCTION fts_refresh_parent_story_vector();

DROP TRIGGER IF EXISTS trg_newsitem_delete_parent_vector ON news_item;
CREATE TRIGGER trg_newsitem_delete_parent_vector
AFTER DELETE ON news_item REFERENCING OLD TABLE AS changed_items
FOR EACH STATEMENT
EXECUTE FUNCTION fts_refresh_parent_story_vector();
