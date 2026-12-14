import os
import threading
import time
from contextlib import closing
from datetime import datetime
from unittest.mock import Mock
from uuid import uuid7

import psycopg
import pytest
from flask import Flask
from models.task import TaskSubmission
from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.dialects import postgresql
from yoyo import get_backend, read_migrations

from core.managers.db_manager import db
from core.model.bot import Bot
from core.model.news_item import NewsItem
from core.model.organization import Organization
from core.model.osint_source import OSINTSource
from core.model.product import Product, ProductReportItem
from core.model.product_type import ProductType
from core.model.report_item import ReportItem, ReportItemCpe
from core.model.revision import ReportRevision
from core.model.story import ReportItemStory, Story
from core.model.task import Task
from core.model.user import User
from core.model.word_list import WordList, WordListEntry
from core.service.bot_pipeline import BotPipelineService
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
        ("story.id FOR UPDATE", Story.lock_select(["story-b", "story-a"])),
        ("report_item.id FOR NO KEY UPDATE", ReportItem.lock_select(["report-a"])),
        ("report_item.id FOR NO KEY UPDATE", ReportItem.lock_select(report_ids)),
    ]

    for lock, statement in statements:
        sql = str(statement.compile(dialect=postgresql.dialect()))
        assert sql.endswith(f"ORDER BY {lock}"), sql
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


def _run_against_open_transaction(app, monkeypatch, hold, wait, probe=None):
    """Run `hold` with its commit deferred, then `wait` on a second connection; commit once `wait` blocks on a lock.

    `probe` runs on a third connection while `wait` is blocked.
    """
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
            if probe:
                monitor.rollback()
                probe(monitor)
                monitor.rollback()
    finally:
        db.session.commit()
        thread.join(10)
    assert not thread.is_alive()
    return waiter["result"]


def _report_link_exists(report_id: str, story_id: str) -> bool:
    link = select(ReportItemStory).where(ReportItemStory.report_item_id == report_id, ReportItemStory.story_id == story_id)
    return db.session.execute(link).scalar() is not None


# #1258: deleting waits for the attachment's story lock, then sees the committed report link and rejects the deletion.
def test_postgres_report_attachment_blocks_deleting_the_last_news_item(postgres_story_and_report, monkeypatch):
    app, user, story_id, item_id, report_id = postgres_story_and_report

    result = _run_against_open_transaction(
        app,
        monkeypatch,
        hold=lambda: ReportItem.add_stories(report_id, [story_id], user),
        wait=lambda: NewsItemService.delete(item_id, user),
    )

    assert result == ({"error": "Story is used in a report"}, 409)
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


# #1258: deleting a story waits for an ungroup's story lock, so it never deletes the news items the ungroup moved away.
def test_postgres_story_deletion_waits_for_ungroup(postgres_story_and_report, monkeypatch):
    app, user, story_id, item_id, _report_id = postgres_story_and_report

    result = _run_against_open_transaction(
        app,
        monkeypatch,
        hold=lambda: Story.ungroup_story(story_id, user),
        wait=lambda: Story.delete_by_id(story_id, user),
    )

    assert result == ({"error": "Story not found"}, 404)
    db.session.expire_all()
    moved = db.session.get(NewsItem, item_id)
    assert moved is not None and moved.story_id != story_id
    Story.delete_by_id(moved.story_id, user)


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


# #1258: a report lock must not block foreign-key checks of new links to the report; a product transaction that links the
# report while clear_product_renders waits for its product would otherwise deadlock.
def test_postgres_report_lock_lets_product_links_be_added(postgres_story_and_report):
    _, _, _, _, report_id = postgres_story_and_report
    product_type_id = db.session.execute(select(ProductType.id)).scalars().first()
    assert product_type_id is not None
    product = Product("T1258-pg-product", product_type_id)
    db.session.add(product)
    db.session.commit()
    product_id = product.id
    try:
        db.session.execute(ReportItem.lock_select([report_id])).all()
        # The helper asserts that the second connection waits; here it must not, so a lock timeout fails the test instead.
        with db.engine.connect() as other:
            other.execute(text("SET LOCAL lock_timeout = '2s'"))
            other.execute(insert(ProductReportItem).values(product_id=product_id, report_item_id=report_id))
            other.rollback()
    finally:
        db.session.rollback()
        db.session.execute(delete(Product).where(Product.id == product_id))
        db.session.commit()


def test_postgres_report_story_restrict_migration_round_trip(postgres_story_and_report):
    """Roll the #1258 migration back and forward over a linked story; deleting the story must cascade only when rolled back."""
    _, user, story_id, _, report_id = postgres_story_and_report
    assert ReportItem.add_stories(report_id, [story_id], user)[1] == 200
    # End the fixture session's read transaction; its table locks would block the migration's ALTER TABLE.
    db.session.rollback()

    migration = next(m for m in read_migrations("migrations") if m.id == "20261202_01_R4k7w-restrict-report-item-story-story-delete")
    backend = get_backend(os.environ["TARANIS_MIGRATION_TEST_DB_URI"])
    # Every change, including the schema round trip, is rolled back when the outer transaction ends.
    with closing(backend.connection), backend.transaction(rollback_on_exit=True), backend.connection.cursor() as cursor:

        def delete_story() -> bool:
            """Try to delete the story inside a savepoint that is rolled back; if it works, its report link must be gone too."""
            cursor.execute("SAVEPOINT delete_story")
            try:
                cursor.execute("DELETE FROM story WHERE id = %s", (story_id,))
            except psycopg.errors.RestrictViolation:
                cursor.execute("ROLLBACK TO SAVEPOINT delete_story")
                return False
            cursor.execute("SELECT count(*) FROM report_item_story WHERE story_id = %s", (story_id,))
            assert cursor.fetchone()[0] == 0
            cursor.execute("ROLLBACK TO SAVEPOINT delete_story")
            return True

        def link_count() -> int:
            cursor.execute("SELECT count(*) FROM report_item_story WHERE report_item_id = %s AND story_id = %s", (report_id, story_id))
            return cursor.fetchone()[0]

        assert link_count() == 1
        assert not delete_story()
        migration.process_steps(backend, "rollback")
        assert delete_story()
        migration.process_steps(backend, "apply")
        assert not delete_story()
        assert link_count() == 1


@pytest.fixture
def postgres_source_story_in_report(monkeypatch):
    """Commit a source whose news item is the only one of a story in report R, and an empty report R2; delete them afterwards."""
    if not (uri := os.getenv("TARANIS_MIGRATION_TEST_DB_URI")):
        pytest.skip("Requires the migration harness's disposable PostgreSQL database")

    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    db.init_app(app)
    # The harness has no queue manager; a failing cleanup after the deferred commit would roll the held transaction back.
    monkeypatch.setattr("core.managers.queue_manager.queue_manager", Mock(), raising=False)
    monkeypatch.setattr("core.service.misp_auto_update.cancel_misp_auto_update_jobs", lambda story_ids: None)
    monkeypatch.setattr("core.service.misp_auto_update.refresh_misp_auto_update_jobs", lambda story_ids: None)
    with app.app_context():
        assert db.engine.dialect.name == "postgresql"
        user = User.find_by_name("admin")
        assert user is not None
        source = OSINTSource(
            name="T1258-pg-source", description="", type="rss_collector", parameters={"FEED_URL": "https://example.invalid/rss"}
        )
        reports = [ReportItem("T1258-pg-source", None), ReportItem("T1258-pg-source-2", None)]
        db.session.add_all([source, *reports])
        db.session.flush()
        story = Story(title="T1258-pg-source", news_items=[NewsItem(title="T1258-pg-source", osint_source_id=source.id)])
        db.session.add(story)
        db.session.commit()
        source_id, story_id, report_ids = source.id, story.id, [report.id for report in reports]
        assert ReportItem.add_stories(report_ids[0], [story_id], user)[1] == 200
        try:
            yield app, user, source_id, story_id, report_ids
        finally:
            db.session.rollback()
            for report_id in report_ids:
                ReportItem.delete(report_id)
            if OSINTSource.get(source_id):
                OSINTSource.delete_many([source_id], force=True)


def _source_item_count(source_id: str) -> int:
    return db.session.execute(select(func.count()).select_from(NewsItem).where(NewsItem.osint_source_id == source_id)).scalar_one()


# #1258: a forced source deletion locks the source's stories, then their reports. A news item that arrives meanwhile in a
# new, unlocked story makes the deletion fail with 409 instead of deleting an item of a story it never locked.
def test_postgres_forced_source_deletion_rejects_news_items_arriving_meanwhile(postgres_source_story_in_report, monkeypatch):
    app, _user, source_id, story_id, (report_id, _) = postgres_source_story_in_report

    def add_news_item(_monitor):
        # Runs while the deletion holds the story lock and waits for the report lock.
        def add():
            with app.app_context():
                db.session.add(Story(title="T1258-pg-late", news_items=[NewsItem(title="T1258-pg-late", osint_source_id=source_id)]))
                db.session.commit()

        writer = threading.Thread(target=add)
        writer.start()
        writer.join(10)
        assert not writer.is_alive()

    result = _run_against_open_transaction(
        app,
        monkeypatch,
        hold=lambda: db.session.execute(ReportItem.lock_select([report_id])).all(),
        wait=lambda: OSINTSource.delete_many([source_id], force=True),
        probe=add_news_item,
    )

    assert result == ({"error": "The OSINT source received new news items. Try again."}, 409)
    db.session.expire_all()
    assert OSINTSource.get(source_id) is not None
    assert _source_item_count(source_id) == 2
    assert _report_link_exists(report_id, story_id)


def test_postgres_forced_source_deletion_rejects_report_attachment(postgres_source_story_in_report, monkeypatch):
    app, user, source_id, story_id, (_, other_report_id) = postgres_source_story_in_report

    result = _run_against_open_transaction(
        app,
        monkeypatch,
        hold=lambda: OSINTSource.delete_many([source_id], force=True),
        wait=lambda: ReportItem.add_stories(other_report_id, [story_id], user),
    )

    assert result == ({"error": "One or more stories were not found", "story_ids": [story_id]}, 404)
    db.session.expire_all()
    assert OSINTSource.get(source_id) is None
    assert Story.get(story_id) is None
    assert not _report_link_exists(other_report_id, story_id)


@pytest.fixture
def postgres_bot_run_reports(monkeypatch):
    """Commit reports A < B (by id), stories S1 in A and S3 in B, and unlinked S2 and S4; delete them afterwards."""
    if not (uri := os.getenv("TARANIS_MIGRATION_TEST_DB_URI")):
        pytest.skip("Requires the migration harness's disposable PostgreSQL database")

    app = Flask(__name__)
    app.config["SQLALCHEMY_DATABASE_URI"] = uri
    db.init_app(app)
    monkeypatch.setattr("core.service.bot_pipeline.refresh_misp_auto_update_jobs", lambda story_ids: None)
    with app.app_context():
        assert db.engine.dialect.name == "postgresql"
        user = User.find_by_name("admin")
        assert user is not None
        source_id = OSINTSource.get_manual().id
        reports = [ReportItem("T1258-pg-bot", None), ReportItem("T1258-pg-bot", None)]
        stories = [
            Story(title=f"T1258-pg-bot-{index}", news_items=[NewsItem(title=f"T1258-pg-bot-{index}", osint_source_id=source_id)])
            for index in range(4)
        ]
        db.session.add_all([*reports, *stories])
        db.session.commit()
        report_ids = sorted(report.id for report in reports)
        story_ids = [story.id for story in stories]
        task_id = str(uuid7())
        ReportItem.add_stories(report_ids[0], [story_ids[0]], user)
        ReportItem.add_stories(report_ids[1], [story_ids[2]], user)
        try:
            yield app, report_ids, story_ids, task_id
        finally:
            db.session.rollback()
            for report_id in report_ids:
                ReportItem.delete(report_id)
            for story_id in story_ids:
                if Story.get(story_id):
                    Story.delete_by_id(story_id, user)
            if task := Task.get(task_id):
                db.session.delete(task)
                db.session.commit()


# #1258: a bot run locks all its reports in id order before the first merge group, so runs cannot deadlock on reports.
def test_postgres_bot_run_locks_its_reports_before_the_first_group(postgres_bot_run_reports, monkeypatch):
    app, (report_a, report_b), (s1, s2, s3, s4), task_id = postgres_bot_run_reports
    revisions = {story_id: story.revision for story_id in (s1, s2, s3, s4) if (story := Story.get(story_id))}
    bot = Bot.filter_by_type("story_bot")
    assert bot is not None
    stage = {
        "bot_id": bot.id,
        "bot_type": "STORY_BOT",
        "story_ids": [s1, s2, s3, s4],
        # The first group touches report B, the second report A.
        "result": {"message": "Grouped", "changes": {"groups": [[s3, s4], [s1, s2]]}},
    }
    submission = TaskSubmission.model_validate(
        {
            "id": task_id,
            "task": f"bot_{bot.id}",
            "worker_id": bot.id,
            "worker_type": "STORY_BOT",
            "status": "SUCCESS",
            "result": {"message": "Grouped", "data": {"bot_stages": [stage], "story_revisions": revisions}},
        }
    )

    def report_b_is_free(monitor):
        # Raises LockNotAvailable if the run already holds B while it waits for A.
        monitor.execute(text("SELECT id FROM report_item WHERE id = :id FOR UPDATE NOWAIT"), {"id": report_b})

    result = _run_against_open_transaction(
        app,
        monkeypatch,
        hold=lambda: db.session.execute(ReportItem.lock_select([report_a])).all(),
        wait=lambda: BotPipelineService.submit(submission),
        probe=report_b_is_free,
    )

    assert not isinstance(result, Exception), result
    assert result[1] == 200, result
    db.session.expire_all()
    assert Story.get(s2) is None and Story.get(s4) is None
    assert _report_link_exists(report_a, s1)
    assert _report_link_exists(report_b, s3)


def test_postgres_stop_preserves_concurrent_settings_update(redis_client):
    from concurrent.futures import Future, ThreadPoolExecutor
    from time import monotonic, sleep

    from models.queue_suspension import read_queue_state
    from sqlalchemy import text

    from core.api.settings import CollectorControl
    from core.model.settings import Settings

    if not (uri := os.getenv("TARANIS_MIGRATION_TEST_DB_URI")):
        pytest.skip("Requires the migration harness's disposable PostgreSQL database")

    pg = Flask(__name__)
    pg.config["SQLALCHEMY_DATABASE_URI"] = uri
    db.init_app(pg)
    backend = Future()

    def stop():
        with pg.app_context():
            backend.set_result(db.session.scalar(text("select pg_backend_pid()")))
            return CollectorControl.post.__wrapped__(CollectorControl(), "stop")

    with pg.app_context():
        assert db.engine.dialect.name == "postgresql"
        entry = Settings.get_settings_entry(for_update=True)
        original = entry.settings
        entry.settings = {key: value for key, value in original.items() if key != "collector_state"}
        db.session.commit()
        try:
            assert Settings.get_collector_state().model_dump() == {"stopped": False, "resumed_at": 0}
            with ThreadPoolExecutor(1) as pool:
                Settings.get_settings_entry(for_update=True)
                stopped = pool.submit(stop)
                try:
                    pid = backend.result(timeout=5)
                    deadline = monotonic() + 5
                    while not db.session.scalar(text("select cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
                        assert monotonic() < deadline, "Stop did not wait for the settings row"
                        sleep(0.01)
                    assert Settings.update({"settings": {"collection_group_threshold": 42}})[1] == 200
                finally:
                    db.session.rollback()
                assert stopped.result(timeout=5)[1] in (200, 202)
            db.session.remove()
            assert Settings.get_settings_entry().settings["collection_group_threshold"] == 42
            assert Settings.get_collector_state().stopped
            assert read_queue_state(redis_client, "collectors").stopped
        finally:
            Settings.get_settings_entry(for_update=True).settings = original
            db.session.commit()
