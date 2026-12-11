"""
restrict deleting stories that are linked to a report (#1258)
"""

from yoyo import step


__depends__ = {"20261201_01_b6T3k-report-revision-story-ids"}

steps = [
    step(
        """
        ALTER TABLE report_item_story DROP CONSTRAINT IF EXISTS report_item_story_story_id_fkey;
        ALTER TABLE report_item_story ADD CONSTRAINT report_item_story_story_id_fkey
          FOREIGN KEY (story_id) REFERENCES story(id) ON DELETE RESTRICT;
    """,
        """
        ALTER TABLE report_item_story DROP CONSTRAINT IF EXISTS report_item_story_story_id_fkey;
        ALTER TABLE report_item_story ADD CONSTRAINT report_item_story_story_id_fkey
          FOREIGN KEY (story_id) REFERENCES story(id) ON DELETE CASCADE;
    """,
    )
]
