"""Insert a page of new records inside the transaction that advances the cursor."""

from datetime import UTC, datetime
from html import escape

from models.taranis_connector import Attribute, FeedPage, Group, PublishedStory, Source

from core.managers.db_manager import db
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.news_item_tag import NewsItemTag, NewsItemTagCluster
from core.model.osint_source import OSINTSource, OSINTSourceGroup
from core.model.story import Story
from core.model.taranis_connector import MirroredObject


class SyncConflict(ValueError):
    def __init__(self, kind, object_id):
        self.public_message = f"Resolve the local {kind} conflict for provider ID {object_id}, then sync again."
        super().__init__(self.public_message)


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _mapping(kind, remote_id):
    return db.session.get(MirroredObject, (kind, str(remote_id)))


def _catalog_identity(record, model, builtin) -> tuple[str, str | None]:
    remote_id = str(record.id)
    if model.get(remote_id) and (builtin is None or builtin.id != remote_id):
        raise SyncConflict(record.kind, remote_id)
    name, key = record.name, record.key
    if not builtin:
        existing = db.session.scalar(db.select(model).where(model.name == name))
        if existing:
            if not _mapping(record.kind, existing.id):
                raise SyncConflict(f"{record.kind} name", remote_id)
            # A provider may recreate an old name under a new ID. Keep both local identities.
            name = f"{name} ({remote_id})"
        if alias := model.get_by_key(key):
            if not _mapping(record.kind, alias.id):
                raise SyncConflict(f"{record.kind} key", remote_id)
            key = None
    return name, key


def _source(record: Source) -> None:
    existing = _mapping("source", record.id)
    if existing:
        row = OSINTSource.get(existing.local_id)
        if row is None:
            raise SyncConflict("source reference", record.id)
    else:
        builtin = OSINTSource.get_manual() if record.manual else None
        name, key = _catalog_identity(record, OSINTSource, builtin)
        row = builtin
        if row is None:
            row = OSINTSource(name, record.description or "", "MANUAL_COLLECTOR", id=str(record.id), enabled=False)
            row.type, row.rank, row.key = record.type, record.rank, key
            row.parameters = {"TLP_LEVEL": record.tlp}
            if record.icon:
                row.icon = row._parse_icon(record.icon)
            db.session.add(row)
        db.session.add(MirroredObject("source", str(record.id), row.id))
    for group_id in record.groups:
        if (mapping := _mapping("group", group_id)) and (group := OSINTSourceGroup.get(mapping.local_id)) and group not in row.groups:
            row.groups.append(group)


def _group(record: Group) -> None:
    existing = _mapping("group", record.id)
    if existing:
        row = OSINTSourceGroup.get(existing.local_id)
        if row is None:
            raise SyncConflict("group reference", record.id)
    else:
        builtin = OSINTSourceGroup.get_default() if record.default else None
        name, key = _catalog_identity(record, OSINTSourceGroup, builtin)
        row = builtin
        if row is None:
            row = OSINTSourceGroup(name, record.description or "", id=str(record.id))
            row.key = key
            db.session.add(row)
        db.session.add(MirroredObject("group", str(record.id), row.id))
    for source_id in record.sources:
        if (mapping := _mapping("source", source_id)) and (source := OSINTSource.get(mapping.local_id)) and source not in row.osint_sources:
            row.osint_sources.append(source)


def _attributes(attributes: list[Attribute]) -> list[NewsItemAttribute]:
    rows = []
    for attr in attributes:
        if attr.key.startswith("report_"):
            continue
        row = NewsItemAttribute(attr.key, attr.value, binary_mime_type=attr.binary_mime_type, binary_value=attr.binary_value)
        if attr.created:
            row.created = _utc(attr.created)
        rows.append(row)
    return rows


def _story(record: PublishedStory):
    key = str(record.id)
    if Story.get(key):
        raise SyncConflict("story", key)
    story = Story(
        title=record.title or "",
        id=key,
        description=record.description or "",
        summary=record.summary or "",
        last_change=record.last_change,
        relevance_override=record.relevance_override,
    )
    story.created, story.updated = _utc(record.created), _utc(record.updated)
    db.session.add(story)
    story.attributes = _attributes(record.attributes)
    tag_keys = set()
    for article in record.articles:
        item_id = str(article.id)
        if NewsItem.get(item_id) or NewsItem.get_by_hash(article.hash):
            raise SyncConflict("news item", item_id)
        mapping = _mapping("source", article.osint_source_id) if article.osint_source_id else None
        source = OSINTSource.get(mapping.local_id) if mapping else None
        if article.osint_source_id and not source:
            raise SyncConflict("source reference", article.osint_source_id)
        item = NewsItem(
            id=item_id,
            # NewsItem accepts HTML input; the wire fields already contain plain text.
            title=escape(article.title or ""),
            content=escape(article.content or ""),
            osint_source_id=mapping.local_id if mapping else "manual",
            author=article.author or "",
            link=article.link or "",
            review=article.review or "",
            source="manual" if source and source.key == "manual" else "",
            language=article.language or "",
            last_change=article.last_change,
        )
        item.hash = article.hash
        if not mapping:
            item.osint_source = None
        item.collected, item.published, item.updated = _utc(article.collected), _utc(article.published), _utc(article.updated)
        item.attributes = _attributes(article.attributes)
        with db.session.no_autoflush:
            story.news_items.append(item)
        if item.tlp_level != article.tlp_level and not item.has_attribute("TLP"):
            item.attributes.append(NewsItemAttribute("TLP", article.tlp_level.value))
        item.tags = [NewsItemTag(tag.name, tag.tag_type) for tag in article.tags if not tag.tag_type.lower().startswith("report_")]
        tag_keys.update(item.get_tag_summary_keys())
    story.news_item_order = [str(article.id) for article in record.articles]
    for result in record.enrichments:
        if IOC.get_by_value(result.value):
            continue
        row = IOC()
        row.ioc_type, row.value, row.status = result.ioc_type, result.value, result.status
        row.analyzers, row.errors = result.analyzers, result.errors
        row.submitted_at = _utc(result.submitted_at) if result.submitted_at else None
        row.completed_at = _utc(result.completed_at) if result.completed_at else None
        row.updated_at = _utc(result.updated_at) if result.updated_at else Story.utcnow()
        db.session.add(row)
    db.session.add(MirroredObject("story", key, key))
    story.recompute_relevance()
    story.record_revision(note="Provider import")
    NewsItemTagCluster.refresh_for_keys(tag_keys)


def apply_page(page: FeedPage):
    for record in page.records:
        if isinstance(record, Source):
            _source(record)
        elif isinstance(record, Group):
            _group(record)
        elif not _mapping(record.kind, record.id):
            _story(record)
        db.session.flush()
