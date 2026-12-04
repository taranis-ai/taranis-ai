"""Record when auto-publish was turned off because the acting user couldn't read all linked content."""

from yoyo import step


__depends__ = {"20261201_01_b6T3k-report-revision-story-ids"}


steps = [
    step(
        "ALTER TABLE product ADD COLUMN IF NOT EXISTS auto_publish_restricted BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE product DROP COLUMN IF EXISTS auto_publish_restricted",
    ),
]
