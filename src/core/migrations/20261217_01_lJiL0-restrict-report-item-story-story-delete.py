"""Keep report links when a story is deleted: deleting a story linked to a report must fail."""

from yoyo import step


__depends__ = {"20261213_01_t4C8s-add-taranis-connector-type"}

steps = [
    step(
        """
        ALTER TABLE report_item_story DROP CONSTRAINT IF EXISTS report_item_story_story_id_fkey;
        ALTER TABLE report_item_story ADD CONSTRAINT report_item_story_story_id_fkey
            FOREIGN KEY (story_id) REFERENCES story (id) ON DELETE RESTRICT;
        """,
        """
        ALTER TABLE report_item_story DROP CONSTRAINT IF EXISTS report_item_story_story_id_fkey;
        ALTER TABLE report_item_story ADD CONSTRAINT report_item_story_story_id_fkey
            FOREIGN KEY (story_id) REFERENCES story (id) ON DELETE CASCADE;
        """,
    )
]
