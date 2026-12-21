"""Seed and verify the migration harness's sample data using the active Core checkout."""

import json
import sys
from pathlib import Path

from sqlalchemy import String, cast, select, text

from core import create_app
from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.product import Product
from core.model.product_type import ProductTypeReportType
from core.model.report_item import ReportItem
from core.model.story import Story


def make_story(title, headline):
    item = NewsItem(title=headline, source="manual", content=headline)
    return Story(title=title, news_items=[item])


def make_product(title, report_title, stories, types):
    report = ReportItem(title=report_title, report_item_type_id=types.report_item_type_id)
    report.stories = stories
    product = Product(title=title, product_type_id=types.product_type_id)
    product.report_items = [report]
    db.session.add(product)
    return product, report


def expected_path(product, report, story):
    (item,) = story.news_items
    # The primary key migration preserves integer type IDs as strings.
    return [
        product.id,
        product.title,
        str(product.product_type_id),
        report.id,
        report.title,
        str(report.report_item_type_id),
        story.id,
        story.title,
        item.id,
        item.title,
    ]


def seed_samples():
    types = db.session.execute(select(ProductTypeReportType).limit(1)).scalar_one()
    river = make_story("River levels rising", "Gauge reaches flood stage")
    harbor = make_story("Harbor reopens", "Ferry service resumes")
    flood_product, flood_report = make_product("Flood bulletin", "Flood assessment", [river, harbor], types)
    port_product, port_report = make_product("Port bulletin", "Port assessment", [harbor], types)

    legacy_comments = {}
    if "comments" in Story.__table__.c:
        river.comments = "Analyst confirmed the upstream gauge reading."
        harbor.comments = " \t "
        legacy_comments = {river.id: river.comments, harbor.id: harbor.comments}
    samples = {
        "paths": [
            expected_path(flood_product, flood_report, river),
            expected_path(flood_product, flood_report, harbor),
            expected_path(port_product, port_report, harbor),
        ],
        "legacy_comments": legacy_comments,
    }
    db.session.commit()
    return samples


def verify_paths(expected):
    query = (
        select(
            Product.id,
            Product.title,
            cast(Product.product_type_id, String),
            ReportItem.id,
            ReportItem.title,
            cast(ReportItem.report_item_type_id, String),
            Story.id,
            Story.title,
            NewsItem.id,
            NewsItem.title,
        )
        .select_from(Product)
        .join(Product.report_items)
        .join(ReportItem.stories)
        .join(Story.news_items)
        .join(
            ProductTypeReportType,
            (ProductTypeReportType.product_type_id == Product.product_type_id)
            & (ProductTypeReportType.report_item_type_id == ReportItem.report_item_type_id),
        )
        .where(Product.id.in_([path[0] for path in expected]))
    )
    actual = [list(row) for row in db.session.execute(query)]
    if sorted(actual) != sorted(expected):
        raise SystemExit(f"Migration sample paths differ. Expected {expected!r}, found {actual!r}")


def verify_comments(expected, *, before_upgrade):
    if not expected:
        return
    if before_upgrade:
        query = select(Story.id, Story.comments).where(Story.id.in_(expected))
        rows = list(expected.items())
    else:
        from core.model.comment import Comment

        query = select(Comment.story_id, Comment.body).where(Comment.story_id.in_(expected))
        rows = [(story_id, body) for story_id, body in expected.items() if body.strip()]
    actual = db.session.execute(query).all()
    if sorted(actual) != sorted(rows):
        raise SystemExit(f"Migration sample comments differ. Expected {rows!r}, found {actual!r}")


def verify_hrag_without_stores():
    """An upgrade with HRAG enabled must start without FalkorDB and, where PostgreSQL lacks it, pgvector."""
    from core.config import Config
    from core.service.hrag.indexing import index_status
    from core.service.hrag.retrieval import search_available
    from core.service.hrag.stores import vectors_supported

    if not Config.HRAG_ENABLED:
        return
    # The harness points FalkorDB at a closed port; pgvector depends on the PostgreSQL image.
    has_pgvector = db.session.scalar(text("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")) is not None
    errors = index_status()["configuration_errors"]
    unreported = not any("FalkorDB" in error for error in errors) or (not has_pgvector and not any("pgvector" in error for error in errors))
    # No index is active right after the upgrade, so HRAG stays unavailable instead of failing turns.
    if vectors_supported() != has_pgvector or search_available() or unreported:
        raise SystemExit(f"HRAG did not report its unavailable stores. Configuration errors: {errors!r}")


if __name__ == "__main__":
    action, snapshot_file = sys.argv[1:]
    snapshot = Path(snapshot_file)
    app = create_app(db_setup=True)
    with app.app_context():
        if action == "seed":
            samples = seed_samples()
            snapshot.write_text(json.dumps(samples))
        else:
            samples = json.loads(snapshot.read_text())
        verify_paths(samples["paths"])
        verify_comments(samples["legacy_comments"], before_upgrade=action == "seed")
        if action == "verify":
            verify_hrag_without_stores()
