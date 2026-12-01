import os
import threading
import time
from datetime import datetime
from uuid import uuid7

import pytest
from flask import Flask
from sqlalchemy import func, select, text
from sqlalchemy.dialects import postgresql

from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.organization import Organization
from core.model.osint_source import OSINTSource
from core.model.report_item import ReportItem, ReportItemCpe
from core.model.revision import ReportRevision
from core.model.story import ReportItemStory, Story
from core.model.task import Task
from core.model.user import User
from core.model.word_list import WordList, WordListEntry
from core.service.news_item import NewsItemService


def test_filtered_count_preserves_group_filters_and_ignores_paging(session):
    organizations = [Organization(name=f"count-{index}", description=group) for index, group in enumerate(["a", "a", "b", "b", "c"])]
    session.add_all(organizations)
    session.flush()
    query = (
        select(Organization.description)
        .where(Organization.id.in_([organization.id for organization in organizations]))
        .group_by(Organization.description)
        .having(func.count() > 1)
        .order_by(Organization.description)
        .offset(1)
        .limit(1)
    )

    assert Organization.get_filtered_count(query) == 2
    assert session.execute(query).scalars().all() == ["b"]


def test_report_cpe_matches_return_each_report_once(session):
    report = ReportItem("CPE matches", None, report_item_cpes=[ReportItemCpe("cpe-a"), ReportItemCpe("cpe-b")])
    other = ReportItem("Other CPE", None, report_item_cpes=[ReportItemCpe("cpe-c")])
    session.add_all([report, other])

    assert ReportItem.get_by_cpe(["cpe-a", "cpe-b"]) == [report]
    assert ReportItem.get_by_cpe([]) == []


def test_row_locks_compile_for_postgres(session):
    # SQLite ignores FOR UPDATE, and PostgreSQL rejects it together with DISTINCT.
    report_ids = select(ReportItemStory.report_item_id).where(ReportItemStory.story_id.in_(["story-a"]))
    statements = [
        ("story", Story.lock_select(["story-b", "story-a"])),
        ("report_item", ReportItem.lock_select(["report-a"])),
        ("report_item", ReportItem.lock_select(report_ids)),
    ]

    for table, statement in statements:
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert sql.endswith(f"ORDER BY {table}.id FOR UPDATE"), sql
        assert "DISTINCT" not in sql, sql


def test_word_list_entry_updates_skip_existing_values(session):
    word_list = WordList("Entry updates", entries=[WordListEntry("existing")])
    session.add(word_list)
    session.flush()
    entries = [{"value": "existing"}, {"value": "new"}]

    WordListEntry.update_word_list_entries(word_list.id, entries)
    WordListEntry.update_word_list_entries(word_list.id, entries)

    assert sorted(entry.value for entry in word_list.entries) == ["existing", "new"]


def test_schedule_history_matches_legacy_and_cron_runs_without_manual_jobs(session):
    legacy = Task(id="collect-source", task="collector_task")
    older = Task(id="cron_source_1", task="collector_task")
    latest = Task(id="cron_source_2", task="collector_task")
    bot = Task(id="bot-schedule", task="bot-schedule")
    manual = Task(id="manual-bot", task="bot-schedule", worker_id="bot-schedule")
    wrong_task = Task(id="cron_source_3", task="other_task")
    tasks = [legacy, older, latest, bot, manual, wrong_task]
    for index, task in enumerate(tasks):
        task.last_run = datetime(2025, 1, 1, 0, index)
    # Equal timestamps use job IDs as the final tie-breaker.
    older.last_run = latest.last_run
    session.add_all(tasks)
    session.flush()

    results = Task.get_latest_for_schedules(
        {
            "collect-source": ("cron_source_", "collector_task"),
            "bot-schedule": ("cron_bot_", "bot-schedule"),
            "missing": ("cron_missing_", "collector_task"),
        }
    )

    assert results == {"collect-source": latest, "bot-schedule": bot}
    assert Task.get_latest_for_schedules({}) == {}


def test_postgres_single_source_pages_follow_publication_dates():
    if not (uri := os.getenv("TARANIS_MIGRATION_TEST_DB_URI")):
        pytest.skip("Requires the migration harness's disposable PostgreSQL database")

    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    db.init_app(app)
    with app.app_context():
        assert db.engine.dialect.name == "postgresql"
        source = OSINTSource(
            name="Assess paging test", description="", type="rss_collector", parameters={"FEED_URL": "https://example.invalid/rss"}
        )
        db.session.add(source)
        db.session.flush()
        newest, unrelated, oldest, middle = sorted(str(uuid7()) for _ in range(4))
        for story_id, source_id, day in (
            (newest, source.id, 3),
            (unrelated, "manual", 4),
            (oldest, source.id, 1),
            (middle, source.id, 2),
        ):
            item = NewsItem(title=story_id, osint_source_id=source_id, published=datetime(2025, 1, day))
            db.session.add(Story(id=story_id, title=story_id, news_items=[item]))
        db.session.flush()

        user = User.find_by_name("admin")
        assert user is not None
        for offset, expected in ((0, [newest, middle]), (2, [oldest])):
            stories, counts = Story.get_by_filter({"source": [source.id], "sort": "date_desc", "limit": 2, "offset": offset}, user)
            assert [story["id"] for story in stories] == expected
            assert counts is not None and counts["total_count"] == 3


@pytest.fixture
def postgres_story_and_report(monkeypatch):
    """Commit a story with one news item and an empty report on PostgreSQL; delete both afterwards."""
    if not (uri := os.getenv("TARANIS_MIGRATION_TEST_DB_URI")):
        pytest.skip("Requires the migration harness's disposable PostgreSQL database")

    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    db.init_app(app)
    # The harness has no queue manager for the post-commit MISP refresh.
    monkeypatch.setattr("core.service.news_item.refresh_misp_auto_update_jobs", lambda story_ids: None)
    with app.app_context():
        assert db.engine.dialect.name == "postgresql"
        user = User.find_by_name("admin")
        assert user is not None
        item = NewsItem(title="T1258-pg-lock", osint_source_id=OSINTSource.get_manual().id)
        story = Story(title="T1258-pg-lock", news_items=[item])
        report = ReportItem("T1258-pg-lock", None)
        db.session.add_all([story, report])
        db.session.commit()
        story_id, report_id = story.id, report.id
        try:
            yield app, user, story_id, item.id, report_id
        finally:
            db.session.rollback()
            ReportItem.delete(report_id)
            Story.delete_by_id(story_id, user)


def _run_against_open_transaction(app, monkeypatch, hold, wait):
    """Run `hold` with its commit deferred, then `wait` on a second connection; commit once `wait` blocks on a lock."""
    with monkeypatch.context() as patch:
        patch.setattr(db.session, "commit", db.session.flush)
        hold()
    waiter: dict = {}
    started = threading.Event()

    def run_waiter():
        with app.app_context():
            waiter["pid"] = db.session.execute(text("SELECT pg_backend_pid()")).scalar()
            started.set()
            try:
                waiter["result"] = wait()
            except Exception as exc:  # surfaced through the caller's assertion
                waiter["result"] = exc

    thread = threading.Thread(target=run_waiter)
    thread.start()
    try:
        assert started.wait(10)
        waiting = "SELECT count(*) FROM pg_locks WHERE pid = :pid AND NOT granted"
        deadline = time.monotonic() + 10
        with db.engine.connect() as monitor:
            while not monitor.execute(text(waiting), {"pid": waiter["pid"]}).scalar() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert monitor.execute(text(waiting), {"pid": waiter["pid"]}).scalar(), "second connection did not wait for the lock"
    finally:
        db.session.commit()
        thread.join(10)
    assert not thread.is_alive()
    return waiter["result"]


def _report_link_exists(report_id: str, story_id: str) -> bool:
    link = select(ReportItemStory).where(ReportItemStory.report_item_id == report_id, ReportItemStory.story_id == story_id)
    return db.session.execute(link).scalar() is not None


# #1258: attaching and deleting both lock the story, so whichever runs second waits and sees the first one's result.
def test_postgres_report_attachment_blocks_deleting_the_last_news_item(postgres_story_and_report, monkeypatch):
    app, user, story_id, item_id, report_id = postgres_story_and_report

    result = _run_against_open_transaction(
        app,
        monkeypatch,
        hold=lambda: ReportItem.add_stories(report_id, [story_id], user),
        wait=lambda: NewsItemService.delete(item_id, user),
    )

    assert result == ({"error": "Story is assigned to a report"}, 400)
    assert _report_link_exists(report_id, story_id)


def test_postgres_deleting_the_last_news_item_rejects_report_attachment(postgres_story_and_report, monkeypatch):
    app, user, story_id, item_id, report_id = postgres_story_and_report

    result = _run_against_open_transaction(
        app,
        monkeypatch,
        hold=lambda: NewsItemService.delete(item_id, user),
        wait=lambda: ReportItem.add_stories(report_id, [story_id], user),
    )

    assert result == ({"error": "One or more stories were not found", "story_ids": [story_id]}, 404)
    assert not _report_link_exists(report_id, story_id)


def test_postgres_report_attachment_waits_for_a_report_rename(postgres_story_and_report, monkeypatch):
    app, user, story_id, _item_id, report_id = postgres_story_and_report

    result = _run_against_open_transaction(
        app,
        monkeypatch,
        hold=lambda: ReportItem.update_report_item(report_id, {"title": "T1258-pg-lock-revised"}, user),
        wait=lambda: ReportItem.add_stories(report_id, [story_id], user),
    )

    assert result == ({"message": "Successfully added stories"}, 200)
    db.session.expire_all()
    story = Story.get(story_id)
    report_tag = story.find_attribute_by_key(f"report_{report_id}") if story else None
    assert report_tag is not None and report_tag.value == "T1258-pg-lock-revised"
    latest = select(ReportRevision.data).filter_by(report_item_id=report_id).order_by(ReportRevision.revision.desc()).limit(1)
    assert db.session.execute(latest).scalar_one()["title"] == "T1258-pg-lock-revised"
