CREATE OR REPLACE FUNCTION queue_released_image_blob(removed_digest varchar)
RETURNS boolean LANGUAGE plpgsql AS $$
DECLARE
    first_removal boolean;
BEGIN
    IF to_regclass('pg_temp.released_image_blobs') IS NULL THEN
        CREATE TEMP TABLE released_image_blobs (digest varchar PRIMARY KEY) ON COMMIT DELETE ROWS;
    END IF;
    SELECT NOT EXISTS (SELECT FROM pg_temp.released_image_blobs) INTO first_removal;
    INSERT INTO pg_temp.released_image_blobs VALUES (removed_digest) ON CONFLICT DO NOTHING;
    RETURN first_removal;
END;
$$;

CREATE OR REPLACE FUNCTION release_image_blobs() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Collectors pin shared files in digest order. Lock before checking surviving attachments
    -- so the DELETE sees concurrent changes committed while we waited.
    PERFORM b.digest FROM news_image_blob b JOIN pg_temp.released_image_blobs r USING (digest)
        ORDER BY b.digest COLLATE "C" FOR UPDATE OF b;
    DELETE FROM news_image_blob b USING pg_temp.released_image_blobs r
        WHERE b.digest = r.digest AND NOT EXISTS (SELECT FROM news_item_image i WHERE i.blob_digest = b.digest);
    TRUNCATE pg_temp.released_image_blobs;
    RETURN NULL;
END;
$$;

-- WHEN runs at row deletion. The first removal schedules one cleanup at commit,
-- after all ORM statements and foreign-key cascades have supplied their digests.
CREATE CONSTRAINT TRIGGER release_image_blobs AFTER DELETE ON news_item_image
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
    WHEN (queue_released_image_blob(OLD.blob_digest)) EXECUTE FUNCTION release_image_blobs();
