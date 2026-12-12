"""Reconcile worker stories and approved reviews in one transaction per destination."""

from collections import defaultdict
from dataclasses import dataclass

from models.assess import NewsItem as AssessNewsItem
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only
from sqlalchemy.orm.exc import StaleDataError

from core.log import logger
from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.news_item_conflict import NewsItemConflict
from core.model.osint_source import OSINTSource
from core.model.report_item import ReportItem
from core.model.revision import check_edit_revision
from core.model.story import Story
from core.model.story_conflict import StoryConflict
from core.model.user import User
from core.service.report_story_sync import ReportStorySyncService


@dataclass
class ImportArticles:
    """Map incoming positions to local rows. Producer IDs can differ for the same article."""

    items: list[AssessNewsItem]
    matches: dict[int, NewsItem]

    @property
    def fresh(self) -> list[AssessNewsItem]:
        return [item for index, item in enumerate(self.items) if index not in self.matches]

    @staticmethod
    def parse(raw_items: list) -> list[AssessNewsItem]:
        items = [AssessNewsItem.from_input(raw) for raw in raw_items]
        for item in items:
            if item.id:
                item.id = NewsItem.normalize_uuid_id(item.id)
        return items

    @classmethod
    def lookup(cls, raw_items: list) -> "ImportArticles":
        items = cls.parse(raw_items)
        return cls.from_candidates(items, find_candidates(items))

    @classmethod
    def owners_by_draft(cls, drafts: dict[str, list]) -> dict[str, set[str]]:
        """Resolve all pending reviews together. Skip ambiguous drafts just like the editor."""
        groups = {}
        for story_id, raw_items in drafts.items():
            try:
                groups[story_id] = cls.parse(raw_items)
            except ValueError:
                continue
        candidates = find_candidates([item for items in groups.values() for item in items])
        owners = {}
        start = 0
        for story_id, items in groups.items():
            rows = candidates[start : start + len(items)]
            start += len(items)
            try:
                articles = cls.from_candidates(items, rows)
            except ValueError:
                continue
            owners[story_id] = {item.story_id for item in articles.matches.values()}
        return owners

    @classmethod
    def from_candidates(cls, items: list[AssessNewsItem], candidates: list[set[NewsItem]]) -> "ImportArticles":
        matches = {}
        seen = set()
        for index, rows in enumerate(candidates):
            if len(rows) > 1:
                raise ValueError("Ambiguous article identity")
            if rows:
                local = next(iter(rows))
                if not local.story_id or local.id in seen:
                    raise ValueError("Ambiguous article owner")
                matches[index] = local
                seen.add(local.id)
        return cls(items, matches)


def find_candidates(items: list[AssessNewsItem]) -> list[set[NewsItem]]:
    """Check indexed IDs and both hashes independently. Only hash misses need legacy fields."""
    if not items:
        return []
    sources = {key: OSINTSource.get(key) for key in {item.osint_source_id for item in items}}
    ids = {item.id for item in items if item.id}
    hashes = defaultdict(list)
    for index, item in enumerate(items):
        hashes[item.hash].append(index)
        source = sources[item.osint_source_id]
        if source and source.key != "manual":
            hashes[NewsItem.collection_hash(source.id, item.link, item.title, item.content)].append(index)

    candidates: list[set[NewsItem]] = [set() for _ in items]
    query = select(NewsItem).options(load_only(NewsItem.id, NewsItem.story_id, NewsItem.hash))
    for row in db.session.scalars(query.where(NewsItem.hash.in_(hashes.keys()))):
        for index in hashes[row.hash]:
            candidates[index].add(row)

    # Batch the fallback too, so counting drafts never scans the article table once per input.
    by_link = defaultdict(list)
    by_title = defaultdict(list)
    by_content = defaultdict(list)
    for index, item in enumerate(items):
        if candidates[index]:
            continue
        if item.link:
            by_link[item.link].append(index)
        elif item.title:
            by_title[item.title].append(index)
        else:
            by_content[item.content].append(index)

    if by_link:
        links = select(NewsItem).options(load_only(NewsItem.id, NewsItem.story_id, NewsItem.link, NewsItem.title, NewsItem.osint_source_id))
        for row in db.session.scalars(links.where(NewsItem.link.in_(by_link.keys()))):
            for index in by_link[row.link]:
                item = items[index]
                source = sources[item.osint_source_id]
                same_source = source and source.key != "manual" and row.osint_source_id == source.id
                if same_source or not item.title or row.title == item.title:
                    candidates[index].add(row)
    for column, values in ((NewsItem.title, by_title), (NewsItem.content, by_content)):
        if values:
            blank = select(NewsItem, column).options(load_only(NewsItem.id, NewsItem.story_id))
            for row, value in db.session.execute(blank.where(NewsItem.link == "", column.in_(values.keys()))):
                for index in values[value]:
                    candidates[index].add(row)

    if ids:
        by_id = {row.id: row for row in db.session.scalars(query.where(NewsItem.id.in_(ids)))}
        for index, item in enumerate(items):
            if item.id and item.id in by_id:
                candidates[index].add(by_id[item.id])
    return candidates


def import_story(data: dict) -> tuple[dict, int]:
    if not isinstance(data, dict):
        return {"error": "Invalid story data"}, 400
    try:
        story_id = Story.normalize_uuid_id(data.get("id"))
    except ValueError:
        return {"error": "Invalid story ID"}, 409
    return reconcile_story(Story.get(story_id), {**data, "id": story_id})


def source_changes(item: NewsItem, payload: AssessNewsItem) -> dict[str, str]:
    # Workers own article text. Reviews, tags and attributes belong to the analyst.
    changes = {}
    for field in ("title", "content", "author", "language"):
        value = getattr(payload, field)
        if value and value != getattr(item, field):
            changes[field] = value
    return changes


def requires_review(item: NewsItem, payload: AssessNewsItem) -> bool:
    if payload.link and payload.link != item.link:
        return True
    if not source_changes(item, payload):
        return False
    source = OSINTSource.get(payload.osint_source_id)
    return not source or source.key == "manual" or source.id != item.osint_source_id or (item.last_change or "").startswith("user_")


def reconcile_story(story: Story | None, data: dict, replace_membership: bool = False, proposal_url: str | None = None) -> tuple[dict, int]:
    if not isinstance(data.get("news_items", []), list):
        return {"error": "Invalid story data"}, 400
    try:
        articles = ImportArticles.lookup(data.get("news_items", []))
    except ValidationError as exc:
        return AssessNewsItem.validation_error_response(exc, prefix="Invalid news item data"), 400
    except ValueError:
        return {"error": "Invalid or ambiguous article identity"}, 409

    pending = NewsItemConflict.get(data["id"])
    if pending and (pending.reviewed or not articles.items):
        return {"error": "An analyst must resolve the pending article review."}, 409
    if story and not pending:
        analyst_edit = "revision" not in data and (story.last_change or "").startswith("user_")
        # Match rows initially carry only identity columns. Read destination content together.
        current = {item.id: item for item in story.news_items} if articles.matches else {}
        review_edits = any(
            item.id in current and requires_review(current[item.id], articles.items[i]) for i, item in articles.matches.items()
        )
        if data.get("conflict") or analyst_edit or review_edits or StoryConflict.get(story.id):
            if not StoryConflict.save(story.id, incoming_story=data, replace_membership=replace_membership, has_proposals=proposal_url):
                return {"error": "Conflict retention is disabled"}, 409
            return {"warning": "Story Conflict detected", "conflict": {"local": story.to_worker_dict(), "new": data}}, 409
        if conflict := check_edit_revision(story, data):
            return conflict
    if pending or any(item.story_id != data["id"] for item in articles.matches.values()):
        if not NewsItemConflict.save(data["id"], incoming_story=data, replace_membership=replace_membership, reviewed=False):
            return {"error": "Conflict retention is disabled"}, 409
        return {"error": {"conflicts_number": len(articles.matches)}}, 409
    if story is None:
        if not articles.items:
            return {"error": "A new story requires at least one article"}, 400
        return create_imported_story(data)
    return apply_import(story, data, articles, replace=replace_membership)


def create_imported_story(data: dict, user: User | None = None) -> tuple[dict, int]:
    try:
        story = Story.new_story(data, user)
        for item in story.news_items:
            set_import_hash(item)
        result = story.save_new(user)
        db.session.commit()
        return result, 200
    except IntegrityError:
        db.session.rollback()
        return {"error": "Story already exists"}, 409
    except (ValueError, TypeError):
        db.session.rollback()
        return {"error": "Invalid story data"}, 400


def set_import_hash(item: NewsItem) -> None:
    source = item.osint_source
    if source and source.key != "manual":
        item.hash = item.collection_hash(source.id, item.link, item.title, item.content)
    else:
        item.hash = item.get_hash(item.title, item.link, item.content)


def check_import_version(item: NewsItem) -> None:
    # Collection can advance published without a story revision. Check it in the write.
    change = db.update(NewsItem).where(
        NewsItem.id == item.id, NewsItem.story_id == item.story_id, NewsItem.published == item.published, NewsItem.updated == item.updated
    )
    if db.session.scalar(change.values(updated=item.updated).returning(NewsItem.id)) is None:
        raise StaleDataError("Article changed during import")


def apply_resolution(item: NewsItem, payload: AssessNewsItem, user: User) -> tuple[dict, int]:
    check_import_version(item)
    fields = payload.model_fields_set
    for name in ("title", "review", "author", "link", "content", "language", "source"):
        if name in fields:
            setattr(item, name, getattr(payload, name) or "")
    item.osint_source = OSINTSource.get(payload.osint_source_id) or OSINTSource.get_manual()
    set_import_hash(item)
    item.fuzzy_hash = item.get_fuzzy_hash(item.content)
    item.last_change = Story.last_change_for_user(user) or "internal"
    if payload.published:
        item.published = payload.published
    if payload.collected:
        item.collected = payload.collected
    if "attributes" in fields:
        incoming = NewsItemAttribute.parse_attributes(payload.attributes or [])
        item.attributes[:] = [attribute for attribute in item.attributes if attribute.key in incoming]
        for attribute in incoming.values():
            item.upsert_attribute(attribute)
    if "tags" in fields:
        return item.set_tags(payload.tags or [], update_story=False, commit=False)
    return {"id": item.id}, 200


def apply_import(story: Story, data: dict, articles: ImportArticles, user: User | None = None, replace: bool = False) -> tuple[dict, int]:
    """Apply reviewed edits and membership to the destination in one revision."""
    current = {item.id: item for item in story.ordered_news_items}
    retained = {item.id for item in articles.matches.values()}
    if not retained.issubset(current):
        return {"error": "Article ownership changed. Reload the story."}, 409
    requested = data.get("news_items_to_delete") or []
    if not isinstance(requested, list) or not all(isinstance(item_id, str) for item_id in requested):
        return {"error": "Invalid article deletion list"}, 400
    removed = set(current) if replace and "news_items" in data else set(requested)
    removed.difference_update(retained)
    missing = removed - current.keys()
    if missing and NewsItem.get_bulk(list(missing)):
        return {"error": "Article ownership changed. Reload the story."}, 409
    removed.intersection_update(current)
    fresh = articles.fresh
    if current and len(removed) == len(current) and not fresh:
        return {"error": "A story requires at least one article"}, 400
    try:
        changed = False
        for index, local in articles.matches.items():
            payload = articles.items[index]
            if user:
                changed = True
                result, status = apply_resolution(local, payload, user)
                if status != 200:
                    db.session.rollback()
                    return result, status
            elif changes := source_changes(local, payload):
                if payload.published and local.published and payload.published < local.published:
                    db.session.rollback()
                    return {"error": "A newer article is already stored."}, 409
                check_import_version(local)
                for name, value in changes.items():
                    setattr(local, name, value)
                local.published = payload.published or local.published
                local.fuzzy_hash = NewsItem.get_fuzzy_hash(local.content)
                set_import_hash(local)
                changed = True
        if fresh or removed:
            with db.session.no_autoflush:
                added = [NewsItem.from_payload(item) for item in fresh]
                for item in added:
                    set_import_hash(item)
                    item.last_change = Story.article_actor(item)
                story.news_items.extend(added)
            story.news_item_order = [item_id for item_id in current if item_id not in removed] + [item.id for item in added]
            deleted = [current[item_id] for item_id in removed]
            for item in deleted:
                check_import_version(item)
                db.session.delete(item)
            story.refresh_tag_summaries_for_news_items(added + deleted)
            db.session.flush()
            db.session.expire(story, ["news_items"])
        result, status = Story.apply_update(story, data, user=user, external=True)
        if status != 200:
            db.session.rollback()
            return result, status
        if changed or removed or fresh:
            reports = ReportItem.get_for_stories([story.id])
            ReportStorySyncService.record_report_revisions(reports, user, "import_story")
        db.session.commit()
        return {**result, "story": story.to_detail_dict()}, 200
    except IntegrityError:
        db.session.rollback()
        logger.exception("Could not save imported articles")
        return {"error": "Article conflict. Reload the story."}, 409
