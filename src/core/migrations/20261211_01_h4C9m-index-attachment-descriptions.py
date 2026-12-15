"""Include attachment descriptions in PostgreSQL story search."""

from pathlib import Path

from yoyo import step


__depends__ = {"20261211_01_u8L4b-batch-article-search-triggers"}

steps = [
    step((Path(__file__).resolve().parents[1] / "core/sql/fulltext_search_20261211.sql").read_text(encoding="utf-8")),
    step("""
        UPDATE story s
        SET search_vector = fts_build_story_search_vector(s.id)
        WHERE EXISTS (
            SELECT 1 FROM news_item n JOIN news_item_attachment i ON i.news_item_id = n.id
            WHERE n.story_id = s.id AND i.description IS NOT NULL
        )
    """),
]
