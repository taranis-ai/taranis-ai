"""Insert a page of new records inside the transaction that advances the cursor."""

from datetime import UTC, datetime
from html import escape

from models.cti import CTIEnrichment
from models.taranis_connector import Attribute, FeedPage, Group, PublishedStory, Source
from sqlalchemy import or_

from core.log import logger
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
            if default_group := OSINTSourceGroup.get_default():
                row.groups.append(default_group)
        db.session.add(MirroredObject("source", str(record.id), row.id))
    # Group ACLs cover every article of a source, including pre-existing local Manual articles.
    if row.key == "manual":
        return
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
        if mapping := _mapping("source", source_id):
            source = OSINTSource.get(mapping.local_id)
            if source and source.key != "manual" and source not in row.osint_sources:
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


def _story(record: PublishedStory, tag_keys: set[tuple[str, str]]) -> bool:
    key = str(record.id)
    # Check the whole story before writing any part of it. Local copies win.
    ids = [str(article.id) for article in record.articles]
    hashes = [article.hash for article in record.articles]
    duplicate = db.exists().where(or_(NewsItem.id.in_(ids), NewsItem.hash.in_(hashes)))
    if Story.get(key) or db.session.scalar(db.select(duplicate)):
        logger.warning("Skipping Taranis story %s that conflicts with local content", key)
        return False
    story = Story(
        title=record.title or "",
        id=key,
        description=record.description or "",
        summary=record.summary or "",
        last_change=record.last_change,
        relevance_override=record.relevance_override,
    )
    story.created, story.updated = _utc(record.created), _utc(record.updated)
    story.attributes = _attributes(record.attributes)
    db.session.add(story)
    for article in record.articles:
        item_id = str(article.id)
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
    story.news_item_order = ids
    db.session.add(MirroredObject("story", key, key))
    db.session.flush()
    story.recompute_relevance()
    story.record_revision(note="Provider import")
    return True


def apply_page(page: FeedPage):
    tag_keys: set[tuple[str, str]] = set()
    enrichments: list[CTIEnrichment] = []
    for record in page.records:
        if isinstance(record, Source):
            _source(record)
        elif isinstance(record, Group):
            _group(record)
        elif not _mapping(record.kind, record.id) and _story(record, tag_keys):
            enrichments.extend(record.enrichments)
        db.session.flush()
    NewsItemTagCluster.refresh_for_keys(tag_keys)
    for result in sorted(enrichments, key=lambda row: row.value):
        values = result.model_dump(include=set(CTIEnrichment.model_fields), exclude_none=False)
        for field in ("submitted_at", "completed_at", "updated_at"):
            if values[field]:
                values[field] = _utc(values[field])
        values["updated_at"] = values["updated_at"] or Story.utcnow()
        db.session.execute(IOC.insert_statement().values(**values).on_conflict_do_nothing(index_elements=[IOC.value]))
