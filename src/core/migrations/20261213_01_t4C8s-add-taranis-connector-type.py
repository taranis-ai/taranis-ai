"""Allow Taranis AI in the connector catalog."""

from yoyo import step


__depends__ = {"20261201_01_b6T3k-report-revision-story-ids"}

steps = [step("ALTER TYPE connector_types ADD VALUE IF NOT EXISTS 'TARANIS_CONNECTOR'")]
