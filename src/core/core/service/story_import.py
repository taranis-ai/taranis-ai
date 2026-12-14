"""Reconcile worker stories and approved reviews in one transaction per destination."""

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from operator import attrgetter

from models.assess import MispNewsItem
from models.assess import NewsItem as AssessNewsItem
from models.types import COLLECTOR_TYPES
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
from core.model.taranis_connector import PendingEnrichment
from core.model.user import User
from core.service.report_story_sync import ReportStorySyncService


article_content = attrgetter("title", "content", "author", "language", "link", "source")


@dataclass
class ImportArticles:
    """Keep the incoming order for the conflict editor."""

    items: list[AssessNewsItem]
    matches: dict[int, NewsItem]

    @property
    def fresh(self) -> list[AssessNewsItem]:
        return [item for index, item in enumerate(self.items) if index not in self.matches]

    @staticmethod
    def parse(raw_items: list, misp: bool) -> list[AssessNewsItem]:
        model = MispNewsItem if misp else AssessNewsItem
        items = [model.from_input(raw) for raw in raw_items]
        for item in items:
            if item.id:
                item.id = NewsItem.normalize_uuid_id(item.id)
        return items

    @classmethod
    def lookup(cls, raw_items: list, misp: bool) -> "ImportArticles":
        items = cls.parse(raw_items, misp)
        return cls.from_candidates(items, find_candidates(items))

    @classmethod
    def owners_by_draft(cls, drafts: dict[str, tuple[list, bool]]) -> dict[str, set[str]]:
        """Resolve all pending reviews together. Skip ambiguous drafts just like the editor."""
        groups = {}
        for story_id, (raw_items, misp) in drafts.items():
            try:
                groups[story_id] = cls.parse(raw_items, misp)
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


def rt_attachment_id(payload: AssessNewsItem) -> str | None:
    for attr in payload.attributes or []:
        if isinstance(attr, dict) and attr.get("key") == "rt_attachment_id" and attr.get("value"):
            return str(attr["value"])
    return None


def import_hash(payload: AssessNewsItem, source: OSINTSource | None, local: NewsItem | None = None) -> str:
    if isinstance(payload, MispNewsItem):
        return payload.hash
    if source and source.type == COLLECTOR_TYPES.RT_COLLECTOR:
        # All attachments link to their ticket. Older workers only sent the attachment text.
        attachment_id = rt_attachment_id(payload)
        identity = ["id", attachment_id] if attachment_id else ["content", payload.content or ""]
        return hashlib.sha256(json.dumps(["rt", source.id, payload.link, *identity]).encode()).hexdigest()
    item = local or payload
    title, link, content = item.title or "", item.link or "", item.content or ""
    if source and source.key != "manual":
        return NewsItem.collection_hash(source.id, link, title, content)
    return NewsItem.get_hash(title, link, content)


def find_candidates(items: list[AssessNewsItem]) -> list[set[NewsItem]]:
    """Only ordinary articles may fall back to a title/link hash or an exact link."""
    if not items:
        return []
    sources = {key: OSINTSource.get(key) for key in {item.osint_source_id for item in items if not isinstance(item, MispNewsItem)}}
    hashes = defaultdict(list)
    linked_articles = {}
    attachments = {}
    for index, item in enumerate(items):
        source = sources.get(item.osint_source_id)
        digest = import_hash(item, source)
        hashes[digest].append(index)
        if not item.link or isinstance(item, MispNewsItem):
            continue
        if source and source.type == COLLECTOR_TYPES.RT_COLLECTOR:
            attachments[index] = (source.id, item.link, item.content or "")
            continue
        linked_articles[index] = item.link
        # Older linked articles may use the manual hash. Without a link it can be title-only.
        if item.hash and item.hash != digest:
            hashes[item.hash].append(index)

    matches: list[set[NewsItem]] = [set() for _ in items]
    query = select(NewsItem).options(load_only(NewsItem.id, NewsItem.story_id, NewsItem.hash))
    for row in db.session.scalars(query.where(NewsItem.hash.in_(hashes.keys()))):
        for index in hashes[row.hash]:
            matches[index].add(row)

    # A legacy attachment has no RT ID. Never reuse an identified sibling with the same body.
    legacy = defaultdict(list)
    for index, key in attachments.items():
        if not matches[index]:
            legacy[key].append(index)
    if legacy:
        query = select(NewsItem).options(load_only(NewsItem.id, NewsItem.story_id, NewsItem.osint_source_id, NewsItem.link, NewsItem.content))
        query = query.where(
            NewsItem.osint_source_id.in_({key[0] for key in legacy}),
            NewsItem.link.in_({key[1] for key in legacy}),
            ~NewsItem.attributes.any(NewsItemAttribute.key == "rt_attachment_id"),
        )
        for row in db.session.scalars(query):
            for index in legacy.get((row.osint_source_id, row.link, row.content), []):
                matches[index].add(row)

    links = defaultdict(list)
    for index, link in linked_articles.items():
        if not matches[index]:
            links[link].append(index)
    if links:
        query = select(NewsItem).options(load_only(NewsItem.id, NewsItem.story_id, NewsItem.link))
        for row in db.session.scalars(query.where(NewsItem.link.in_(links.keys()))):
            for index in links[row.link]:
                matches[index].add(row)
    return matches


def import_story(data: dict, pending_enrichment: bool = False) -> tuple[dict, int]:
    if not isinstance(data, dict):
        return {"error": "Invalid story data"}, 400
    try:
        story_id = Story.normalize_uuid_id(data.get("id"))
    except ValueError:
        return {"error": "Invalid story ID"}, 409
    return reconcile_story(Story.get(story_id), {**data, "id": story_id}, pending_enrichment=pending_enrichment)


def source_changes(item: NewsItem, payload: AssessNewsItem) -> dict[str, str]:
    # Workers own article text. Reviews, tags and attributes belong to the analyst.
    changes = {}
    for field in ("title", "content", "author", "language"):
        value = getattr(payload, field)
        if value and value != getattr(item, field):
            changes[field] = value
    return changes


def requires_review(item: NewsItem, payload: AssessNewsItem) -> bool:
    if not source_changes(item, payload):
        return False
    source = OSINTSource.get(payload.osint_source_id)
    return not source or source.key == "manual" or source.id != item.osint_source_id or (item.last_change or "").startswith("user_")


def reconcile_story(
    story: Story | None, data: dict, replace_membership: bool = False, proposal_url: str | None = None, pending_enrichment: bool = False
) -> tuple[dict, int]:
    if not isinstance(data.get("news_items", []), list):
        return {"error": "Invalid story data"}, 400
    try:
        articles = ImportArticles.lookup(data.get("news_items", []), misp=replace_membership)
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
        return create_imported_story(data, articles.items, pending_enrichment=pending_enrichment)
    return apply_import(story, data, articles, replace=replace_membership, pending_enrichment=pending_enrichment)


def create_imported_story(
    data: dict, items: list[AssessNewsItem], user: User | None = None, commit: bool = True, pending_enrichment: bool = False
) -> tuple[dict, int]:
    try:
        story = Story.new_story(data, user)
        for item, payload in zip(story.news_items, items, strict=True):
            item.hash = import_hash(payload, item.osint_source, item)
        result = story.save_new(user, pending_enrichment=pending_enrichment)
        if commit:
            db.session.commit()
        return result, 200
    except IntegrityError:
        db.session.rollback()
        return {"error": "Story already exists"}, 409
    except (ValueError, TypeError):
        db.session.rollback()
        return {"error": "Invalid story data"}, 400


def check_import_version(item: NewsItem, published: datetime | None = None) -> None:
    # Collection can advance published without a story revision. Check it in the write.
    change = db.update(NewsItem).where(
        NewsItem.id == item.id, NewsItem.story_id == item.story_id, NewsItem.published == item.published, NewsItem.updated == item.updated
    )
    if published is not None:
        change = change.values(published=published)
    if db.session.scalar(change.values(updated=item.updated).returning(NewsItem.id)) is None:
        raise StaleDataError("Article changed during import")


def apply_resolution(item: NewsItem, payload: AssessNewsItem, user: User) -> tuple[dict, int]:
    check_import_version(item)
    fields = payload.model_fields_set
    for name in ("title", "review", "author", "link", "content", "language", "source"):
        if name in fields:
            setattr(item, name, getattr(payload, name) or "")
    item.osint_source = OSINTSource.get(payload.osint_source_id) or OSINTSource.get_manual()
    item.hash = import_hash(payload, item.osint_source, item)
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


def apply_import(
    story: Story, data: dict, articles: ImportArticles, user: User | None = None, replace: bool = False, pending_enrichment: bool = False
) -> tuple[dict, int]:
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
        invalidate_bots = bool(fresh or removed)
        for index, local in articles.matches.items():
            payload = articles.items[index]
            if user:
                changed = True
                before = article_content(local)
                result, status = apply_resolution(local, payload, user)
                if status != 200:
                    db.session.rollback()
                    return result, status
                if before != article_content(local):
                    invalidate_bots = True
                continue
            changes = source_changes(local, payload)
            if changes:
                invalidate_bots = True
            attachment_id = rt_attachment_id(payload) if not isinstance(payload, MispNewsItem) else None
            identify_attachment = (
                attachment_id
                and local.osint_source
                and local.osint_source.type == COLLECTOR_TYPES.RT_COLLECTOR
                and local.hash != import_hash(payload, local.osint_source)
            )
            if changes or identify_attachment:
                if payload.published and local.published and payload.published < local.published:
                    db.session.rollback()
                    return {"error": "A newer article is already stored."}, 409
                check_import_version(local)
                if identify_attachment:
                    local.add_attribute(NewsItemAttribute(key="rt_attachment_id", value=attachment_id))
                for name, value in changes.items():
                    setattr(local, name, value)
                local.published = payload.published or local.published
                local.fuzzy_hash = NewsItem.get_fuzzy_hash(local.content)
                local.hash = import_hash(payload, local.osint_source, local)
                changed = True
            elif (
                payload.published
                and (not local.published or payload.published > local.published)
                and OSINTSource.get(payload.osint_source_id) == local.osint_source
            ):
                check_import_version(local, payload.published)
        if fresh or removed:
            with db.session.no_autoflush:
                added = [NewsItem.from_payload(item) for item in fresh]
                for item, payload in zip(added, fresh, strict=True):
                    item.hash = import_hash(payload, item.osint_source, item)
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
        if invalidate_bots:
            story.clear_bot_execution_attributes()
        result, status = Story.apply_update(story, data, user=user, external=True)
        if status != 200:
            db.session.rollback()
            return result, status
        if invalidate_bots and pending_enrichment:
            PendingEnrichment.mark([item.id for item in story.news_items])
        if changed or removed or fresh:
            reports = ReportItem.get_for_stories([story.id])
            ReportStorySyncService.record_report_revisions(reports, user, "import_story")
        db.session.commit()
        return {**result, "story": story.to_detail_dict()}, 200
    except IntegrityError:
        db.session.rollback()
        logger.exception("Could not save imported articles")
        return {"error": "Article conflict. Reload the story."}, 409
