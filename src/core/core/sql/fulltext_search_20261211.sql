CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- Ensure Story has a tsvector column for full-text search
ALTER TABLE story ADD COLUMN IF NOT EXISTS search_vector tsvector DEFAULT ''::tsvector;
ALTER TABLE story ALTER COLUMN search_vector DROP NOT NULL;

CREATE OR REPLACE FUNCTION fts_attachment_descriptions(story_row_id varchar)
RETURNS tsvector LANGUAGE sql STABLE AS $$
    SELECT to_tsvector('simple', left(unaccent(coalesce(string_agg(left(i.description, 16000), ' ' ORDER BY i.id), '')), 200000))
    FROM news_item_attachment i JOIN news_item n ON n.id = i.news_item_id
    WHERE n.story_id = story_row_id AND i.description IS NOT NULL;
$$;

-- Build a weighted tsvector for a Story using the native ID type.
CREATE OR REPLACE FUNCTION fts_build_story_search_vector(story_row_id varchar)
RETURNS tsvector
LANGUAGE sql
AS $$
WITH story_text AS (
    SELECT
        unaccent(coalesce(s.title,  ''))  AS story_title,
        unaccent(coalesce(s.summary,''))  AS story_summary
    FROM story s
    WHERE s.id = story_row_id
),
news_text AS (
    SELECT
        unaccent(coalesce(string_agg(n.title,  ' ' ORDER BY n.id), ''))  AS news_titles,
        -- The 8000/200000 truncations keep the aggregated text well under PostgreSQL's ~1MB tsvector size limit.
        left(unaccent(coalesce(string_agg(left(n.content, 8000),' ' ORDER BY n.id), '')), 200000)  AS news_contents
    FROM news_item n
    WHERE n.story_id = story_row_id
)
SELECT
    setweight(to_tsvector('simple', (SELECT story_title   FROM story_text)), 'A') ||
    setweight(to_tsvector('simple', (SELECT story_summary FROM story_text)), 'B') ||
    setweight(to_tsvector('simple', (SELECT news_titles   FROM news_text)), 'B') ||
    setweight(to_tsvector('simple', (SELECT news_contents FROM news_text)), 'C') ||
    setweight(fts_attachment_descriptions(story_row_id), 'C');
$$;

-- Compatibility wrapper for callers that still pass text.
CREATE OR REPLACE FUNCTION fts_build_story_search_vector(story_row_id text)
RETURNS tsvector
LANGUAGE sql
AS $$
SELECT fts_build_story_search_vector(story_row_id::varchar);
$$;

-- Trigger: story row changed → recompute
CREATE OR REPLACE FUNCTION fts_update_story_search_vector()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    v_news_titles text;
    v_news_contents text;
BEGIN
    SELECT
        unaccent(coalesce(string_agg(n.title, ' ' ORDER BY n.id), '')),
        -- Keep aggregated text well under PostgreSQL's ~1MB tsvector size limit.
        left(unaccent(coalesce(string_agg(left(n.content, 8000), ' ' ORDER BY n.id), '')), 200000)
    INTO
        v_news_titles,
        v_news_contents
    FROM news_item n
    WHERE n.story_id = NEW.id;

    NEW.search_vector :=
        setweight(to_tsvector('simple', unaccent(coalesce(NEW.title, ''))), 'A') ||
        setweight(to_tsvector('simple', unaccent(coalesce(NEW.summary, ''))), 'B') ||
        setweight(to_tsvector('simple', coalesce(v_news_titles, '')), 'B') ||
        setweight(to_tsvector('simple', coalesce(v_news_contents, '')), 'C') ||
        setweight(fts_attachment_descriptions(NEW.id), 'C');

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_story_update_search_vector ON story;
CREATE TRIGGER trg_story_update_search_vector
BEFORE INSERT OR UPDATE OF title, summary
ON story
FOR EACH ROW
EXECUTE FUNCTION fts_update_story_search_vector();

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

CREATE OR REPLACE FUNCTION fts_refresh_attachment_story() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (TG_OP = 'INSERT' AND NEW.description IS NULL) OR (TG_OP = 'DELETE' AND OLD.description IS NULL) THEN
        RETURN NULL;
    END IF;
    UPDATE story s SET search_vector = fts_build_story_search_vector(s.id)
    FROM news_item n WHERE n.id = coalesce(NEW.news_item_id, OLD.news_item_id) AND n.story_id = s.id;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_attachment_story_vector ON news_item_attachment;
CREATE TRIGGER trg_attachment_story_vector AFTER INSERT OR UPDATE OF description OR DELETE
ON news_item_attachment FOR EACH ROW EXECUTE FUNCTION fts_refresh_attachment_story();

CREATE INDEX IF NOT EXISTS ix_story_search_vector_gin
  ON story USING GIN (search_vector);
