"""Apply one feed page inside the transaction that advances its cursor."""

from datetime import UTC

from models.taranis_connector import Group, PublishedStory, Removal, Source
from models.types import TLPLevel
from sqlalchemy.orm.attributes import flag_modified

from core.managers.db_manager import db
from core.model.comment import Comment
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.news_item_tag import NewsItemTag, NewsItemTagCluster
from core.model.osint_source import OSINTSource, OSINTSourceGroup
from core.model.report_item import ReportItem
from core.model.story import Story, StoryBookmarkStory
from core.model.taranis_connector import MirroredObject
from core.service.report_story_sync import ReportStorySyncService
from core.service.story_operations import StoryOperationsService


class SyncConflict(ValueError):
    def __init__(self, kind, object_id):
        # IDs originate in the validated feed. Never render remote error text or content.
        self.public_message = f"Resolve the local {kind} conflict for provider ID {object_id}, then sync again."
        super().__init__(self.public_message)


def _utc(value):
    return value.astimezone(UTC).replace(tzinfo=None) if value and value.tzinfo else value


def _mapping(kind, remote_id):
    return db.session.get(MirroredObject, (kind, str(remote_id)))


def _claim(kind, remote_id, model, existing=None):
    key = str(remote_id)
    mapping = _mapping(kind, key)
    if mapping:
        mapping.withdrawn = False
        return model.get(mapping.local_id)
    if model.get(key) and (existing is None or existing.id != key):
        raise SyncConflict(kind, key)
    db.session.add(MirroredObject(kind=kind, remote_id=key, local_id=existing.id if existing else key))
    return existing


def _source(record):
    row = _claim("source", record.id, OSINTSource, OSINTSource.get_manual() if record.manual else None)
    if row and record.manual:
        return
    existing = db.session.scalar(db.select(OSINTSource.id).where(OSINTSource.name == record.name))
    if existing and existing != str(record.id):
        raise SyncConflict("source name", record.id)
    if row is None:
        row = OSINTSource(name=record.name, description=record.description or "", type="MANUAL_COLLECTOR", id=str(record.id), enabled=False)
        db.session.add(row)
    if record.key and (alias := OSINTSource.get_by_key(record.key)) and alias.id != row.id:
        raise SyncConflict("source key", record.id)
    row.key = record.key
    row.name, row.description, row.rank, row.type = record.name, record.description, record.rank, record.type
    row.parameters = {"TLP_LEVEL": record.tlp}
    row.icon = row._parse_icon(record.icon) if record.icon else None


def _group(record):
    row = _claim("group", record.id, OSINTSourceGroup, OSINTSourceGroup.get_default() if record.default else None)
    if not record.default:
        existing = db.session.scalar(db.select(OSINTSourceGroup.id).where(OSINTSourceGroup.name == record.name))
        if existing and existing != str(record.id):
            raise SyncConflict("group name", record.id)
    if row is None:
        row = OSINTSourceGroup(record.name, id=str(record.id))
        db.session.add(row)
    if not record.default:
        if record.key and (alias := OSINTSourceGroup.get_by_key(record.key)) and alias.id != row.id:
            raise SyncConflict("group key", record.id)
        row.key = record.key
        row.name, row.description = record.name, record.description
    sources = []
    for source_id in record.sources:
        mapping = _mapping("source", source_id)
        if not mapping or not (source := OSINTSource.get(mapping.local_id)):
            raise SyncConflict("source reference", source_id)
        sources.append(source)
    if row.default:
        sources.extend(source for source in row.osint_sources if source.key == "manual" or not MirroredObject.owns("source", source.id))
    row.osint_sources = list(dict.fromkeys(sources))


def _attributes(record, local):
    # Report references are maintained exclusively by the local Analyze workflow.
    attributes = [row for row in local if row.key.startswith("report_")]
    for attr in record.attributes:
        if attr.key.startswith("report_"):
            continue
        row = NewsItemAttribute(attr.key, attr.value, binary_mime_type=attr.binary_mime_type, binary_value=attr.binary_value)
        row.created = _utc(attr.created)
        attributes.append(row)
    return attributes


def _story(record):
    key = str(record.id)
    story = _claim("story", key, Story)
    if not story:
        story = Story(title=record.title or "", id=key)
        db.session.add(story)
    for field in ("title", "description", "summary", "last_change", "relevance_override"):
        setattr(story, field, getattr(record, field))
    story.created, story.updated = _utc(record.created), _utc(record.updated)
    story.attributes = _attributes(record, story.attributes)
    wanted = {str(article.id) for article in record.articles}
    tag_keys = set()
    local_items = [item for item in story.ordered_news_items if item.id not in wanted and not _mapping("article", item.id)]
    for previous in list(story.news_items):
        tag_keys.update(previous.get_tag_summary_keys())
        if previous.id not in wanted and previous not in local_items:
            story.news_items.remove(previous)
            db.session.delete(previous)
    for article in record.articles:
        item_id = str(article.id)
        duplicate = NewsItem.get_by_hash(article.hash)
        if duplicate and duplicate.id != item_id:
            raise SyncConflict("news item", item_id)
        existing = duplicate if duplicate and MirroredObject.owns("story", duplicate.story_id) else None
        item = _claim("article", item_id, NewsItem, existing)
        mapping = _mapping("source", article.osint_source_id) if article.osint_source_id else None
        if article.osint_source_id and not mapping:
            raise SyncConflict("source reference", article.osint_source_id)
        if not item:
            item = NewsItem(
                id=item_id, title=article.title or "", hash=article.hash, osint_source_id=mapping.local_id if mapping else "manual"
            )
            db.session.add(item)
        tag_keys.update(item.get_tag_summary_keys())
        for field in ("hash", "title", "review", "author", "source", "link", "language", "content", "last_change"):
            setattr(item, field, getattr(article, field))
        item.osint_source = OSINTSource.get(mapping.local_id) if mapping else None
        item.story = story
        item.fuzzy_hash = NewsItem.get_fuzzy_hash(item.content or "")
        item.collected, item.published, item.updated = _utc(article.collected), _utc(article.published), _utc(article.updated)
        # A relationship change can otherwise invoke the column's local onupdate clock.
        flag_modified(item, "updated")
        item.attributes = _attributes(article, item.attributes)
        if item.tlp_level != article.tlp_level and not item.has_attribute("TLP"):
            item.attributes.append(NewsItemAttribute("TLP", article.tlp_level.value))
        for tag in list(item.tags):
            item.tags.remove(tag)
            db.session.delete(tag)
        item.tags.extend(NewsItemTag(tag.name, tag.tag_type) for tag in article.tags if not tag.tag_type.lower().startswith("report_"))
        tag_keys.update(item.get_tag_summary_keys())
    story.news_item_order = [str(article.id) for article in record.articles] + [item.id for item in local_items]
    for result in record.enrichments:
        row = IOC.get_by_value(result.value)
        updated = _utc(result.updated_at)
        if row and updated and row.updated_at >= updated:
            continue
        if row is None:
            row = IOC()
            db.session.add(row)
        row.ioc_type, row.value, row.status = result.ioc_type, result.value, result.status
        row.analyzers, row.errors = result.analyzers, result.errors
        row.submitted_at, row.completed_at = _utc(result.submitted_at), _utc(result.completed_at)
        row.updated_at = updated or Story.utcnow()
    db.session.flush()
    db.session.expire(story, ["news_items"])
    if local_items:
        tlp = TLPLevel.get_most_restrictive_tlp([story.tlp_level, *(item.tlp_level for item in local_items)])
        story.upsert_attribute(NewsItemAttribute("TLP", tlp.value))
    story.recompute_relevance()
    story.record_revision(note="Provider synchronization")
    ReportStorySyncService.clear_product_renders(ReportItem.get_for_stories([story.id]))
    NewsItemTagCluster.refresh_for_keys(tag_keys)


def _remove(record):
    mapping = _mapping(record.entity, record.id)
    if not mapping or mapping.withdrawn:
        return
    mapping.withdrawn = True
    if record.entity == "group":
        group = OSINTSourceGroup.get(mapping.local_id)
        if group and not group.default:
            group.osint_sources = []
        return
    if record.entity != "story" or not record.successors:
        return
    old = Story.get(mapping.local_id)
    if not old:
        return
    targets = Story.get_bulk([str(key) for key in record.successors])
    by_id = {row.id: row for row in targets if MirroredObject.owns("story", row.id)}
    if len(by_id) != len(record.successors):
        raise SyncConflict("regrouped story", record.id)
    target = by_id[str(record.successors[0])]
    other_targets = [by_id[str(key)] for key in record.successors[1:]]

    for item in list(old.ordered_news_items):
        if not _mapping("article", item.id):
            StoryOperationsService.transfer_news_item_to_story(target, item, {})
            tlp = TLPLevel.get_most_restrictive_tlp([target.tlp_level, old.tlp_level, item.tlp_level])
            target.upsert_attribute(NewsItemAttribute("TLP", tlp.value))
    reports = ReportStorySyncService.keep_memberships_after_merge(target, [old], [old.id])
    for report in reports:
        additions = [row for row in other_targets if row not in report.stories]
        report.stories.extend(additions)
        ReportStorySyncService.sync_report_membership(report, additions, "attach", record_revision=False)
    db.session.execute(db.update(Comment).where(Comment.story_id == old.id).values(story_id=target.id))
    for link in db.session.scalars(db.select(StoryBookmarkStory).where(StoryBookmarkStory.story_id == old.id)):
        for row in targets:
            if not db.session.get(StoryBookmarkStory, (link.bookmark_id, row.id)):
                db.session.execute(db.insert(StoryBookmarkStory).values(bookmark_id=link.bookmark_id, story_id=row.id))
    StoryOperationsService.merge_votes_into_story(target, [old.id])
    target.important |= old.important
    target.read &= old.read
    target.recompute_relevance()
    db.session.delete(old)
    ReportStorySyncService.record_report_revisions(reports, None, "Provider merge")


def apply_page(page):
    for record in page.records:
        if isinstance(record, Source):
            _source(record)
        elif isinstance(record, Group):
            _group(record)
        elif isinstance(record, PublishedStory):
            _story(record)
        elif isinstance(record, Removal):
            _remove(record)
        db.session.flush()
