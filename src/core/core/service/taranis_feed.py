"""Publish transactionally consistent Assess snapshots for authenticated pull requests."""

from base64 import b64encode
from datetime import timedelta

from models.cti import normalize_ioc_type, normalize_ioc_value
from models.taranis_connector import Article, Attribute, FeedPage, Group, Position, PublishedStory, Removal, Source
from sqlalchemy import event, inspect, or_, text
from sqlalchemy.orm import Session

from core.managers.db_manager import db
from core.model.base_model import BaseModel
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.news_item_tag import NewsItemTag
from core.model.osint_source import OSINTSource, OSINTSourceGroup
from core.model.settings import Settings
from core.model.story import Story
from core.model.taranis_connector import FeedRecord, MirroredObject, PendingEnrichment, TaranisConnector


def _attributes(rows):
    return [
        Attribute(
            key=row.key,
            value=row.value,
            created=row.created,
            binary_mime_type=row.binary_mime_type,
            binary_value=b64encode(row.binary_data).decode() if row.binary_data else None,
        )
        for row in rows
        if not row.key.startswith("report_")
    ]


def _story_payload(story):
    articles = []
    iocs: set[tuple[str, str]] = set()
    for item in story.ordered_news_items:
        tags = [tag.to_dict() for tag in item.tags if not (tag.tag_type or "").lower().startswith("report_")]
        for tag in tags:
            if kind := normalize_ioc_type(tag["tag_type"]):
                iocs.add((kind, normalize_ioc_value(tag["name"], kind)))
        articles.append(
            Article.model_validate(
                {
                    **{name: getattr(item, name) for name in Article.model_fields if name not in {"tags", "attributes"}},
                    "tags": tags,
                    "attributes": _attributes(item.attributes),
                }
            )
        )
    return PublishedStory.model_validate(
        {
            **{
                name: getattr(story, name)
                for name in ("id", "title", "description", "summary", "last_change", "created", "updated", "relevance_override")
            },
            "attributes": _attributes(story.attributes),
            "articles": articles,
            "enrichments": [row.to_cti_model().model_dump(mode="json") for row in IOC.get_for_iocs(iocs).values()],
        }
    )


def _publish(state, kind, object_id, payload, collected=None):
    prev = db.session.scalar(
        db.select(FeedRecord).where(FeedRecord.kind == kind, FeedRecord.object_id == object_id, FeedRecord.replaced.is_(None))
    )
    data = payload.model_dump(mode="json")
    removed = isinstance(payload, Removal)
    if (prev and prev.payload == data) or (removed and (not prev or prev.removed)):
        return
    state.head += 1
    if prev:
        prev.replaced = state.head
    db.session.add(FeedRecord(seq=state.head, kind=kind, object_id=object_id, collected=collected, payload=data, removed=removed))


def _catalog(state):
    source_ids = set()
    for kind, model in (("source", OSINTSource), ("group", OSINTSourceGroup)):
        seen = set()
        builtin = OSINTSource.key == "manual" if kind == "source" else OSINTSourceGroup.default.is_(True)
        for row in db.session.scalars(db.select(model).where(or_(builtin, model.id.not_in(MirroredObject.local_ids(kind))))):
            seen.add(row.id)
            if isinstance(row, OSINTSource):
                source_ids.add(row.id)
                payload = Source(
                    id=row.id,
                    key=row.key,
                    manual=row.key == "manual",
                    name=row.name,
                    description=row.description,
                    rank=row.rank,
                    type=row.type,
                    tlp=row.tlp_level.value,
                    icon=b64encode(row.icon).decode() if row.icon else None,
                )
            else:
                payload = Group(
                    id=row.id,
                    key=row.key,
                    name=row.name,
                    description=row.description,
                    default=row.default,
                    sources=sorted(source.id for source in row.osint_sources if source.id in source_ids),
                )
            _publish(state, kind, row.id, payload)
        for missing in db.session.scalars(
            db.select(FeedRecord.object_id).where(FeedRecord.kind == kind, FeedRecord.replaced.is_(None), FeedRecord.removed.is_(False))
        ):
            if missing not in seen:
                _publish(state, kind, missing, Removal(entity=kind, id=missing))


def _publish_stories(state, ids, successors):
    removals = {}
    for story_id in sorted(ids):
        if PendingEnrichment.get(story_id) or MirroredObject.owns("story", story_id):
            continue
        if story := Story.get(story_id):
            payload = _story_payload(story)
            _publish(state, "story", story.id, payload, max((item.collected for item in payload.articles), default=None))
        else:
            removals[story_id] = successors.get(story_id, [])

    # A partial bot run may have merged a story into a still-unpublished survivor.
    # Retain the old snapshot until the subscriber can apply the entire regrouping.
    pending = db.select(FeedRecord).where(FeedRecord.replaced.is_(None), FeedRecord.pending_successors.is_not(None))
    for previous in db.session.scalars(pending):
        removals[previous.object_id] = successors.get(previous.object_id, previous.pending_successors)
    for story_id, targets in removals.items():
        remaining = list(targets)
        seen = set()
        survivors = []
        while remaining:
            target = remaining.pop(0)
            if target not in seen:
                seen.add(target)
                if target in removals:
                    remaining.extend(removals[target])
                else:
                    survivors.append(target)
        if any(PendingEnrichment.get(target) for target in survivors):
            previous = db.session.scalar(
                db.select(FeedRecord).where(FeedRecord.kind == "story", FeedRecord.object_id == story_id, FeedRecord.replaced.is_(None))
            )
            if previous:
                previous.pending_successors = survivors
        else:
            _publish(state, "story", story_id, Removal(entity="story", id=story_id, successors=survivors))


def publication_barrier(exclusive=False):
    # Activation scans a baseline while other transactions may already have written
    # their stories. Serialize their commit-time mode check with that scan.
    if db.engine.dialect.name == "postgresql":
        operation = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
        db.session.execute(text(f"SELECT {operation}('taranis_connector'::regclass::oid::bigint)"))


def activate(state):
    _catalog(state)
    ids = db.select(Story.id).union(db.select(FeedRecord.object_id).where(FeedRecord.kind == "story", FeedRecord.replaced.is_(None)))
    for batch in db.session.scalars(ids).partitions(100):
        _publish_stories(state, batch, {})


@event.listens_for(Session, "after_flush")
def _track_changes(session, _context):
    for row in session.new | session.dirty | session.deleted:
        if isinstance(row, (Story, PendingEnrichment)) and row.id:
            session.info.setdefault("feed_stories", set()).add(row.id)
        elif isinstance(row, NewsItem):
            ids = {row.story_id, *inspect(row).attrs.story_id.history.deleted} - {None}
            session.info.setdefault("feed_stories", set()).update(ids)
        elif isinstance(row, (OSINTSource, OSINTSourceGroup, Settings)):
            session.info["feed_catalog"] = True
        elif isinstance(row, IOC):
            session.info.setdefault("feed_iocs", set()).add(row.value)


@event.listens_for(Session, "before_commit")
def _publish_changes(session):
    if session.in_nested_transaction() or not (
        session.new or session.dirty or session.deleted or any(k.startswith("feed_") for k in session.info)
    ):
        return
    session.flush()
    ids = session.info.get("feed_stories", set())
    catalog = session.info.get("feed_catalog")
    iocs = session.info.get("feed_iocs")
    if not (ids or catalog or iocs):
        return
    publication_barrier()
    state = db.session.get(TaranisConnector, "instance", populate_existing=True)
    if not state or state.mode != "provider":
        return
    state = TaranisConnector.current(lock=True)
    if not state or state.mode != "provider":
        return
    # Bulk relationship writes and cascades must be read back from this transaction.
    session.expire_all()
    if catalog:
        _catalog(state)
    if iocs:
        ids.update(
            session.scalars(db.select(NewsItem.story_id).join(NewsItemTag).where(NewsItemTag.name.in_(iocs), NewsItem.story_id.is_not(None)))
        )
    _publish_stories(state, ids, session.info.get("feed_successors", {}))


@event.listens_for(Session, "after_transaction_end")
def _clear_changes(session, transaction):
    if transaction.parent is None:
        for key in ("feed_stories", "feed_catalog", "feed_iocs", "feed_successors"):
            session.info.pop(key, None)


def feed_page(state, position, days):
    if position is None:
        cutoff = None if days is None else BaseModel.utcnow() - timedelta(days=days)
        position = Position(provider=state.identity, baseline=state.head, cutoff=cutoff, skip_history=days == 0)
        return FeedPage(version=1, records=[], position=position, caught_up=False)
    if str(position.provider) != state.identity or max(position.after, position.baseline) > state.head:
        raise ValueError("Invalid feed position")
    query = db.select(FeedRecord).where(FeedRecord.seq > position.after)
    if position.phase != "changes":
        query = query.where(
            FeedRecord.kind == position.phase,
            FeedRecord.seq <= position.baseline,
            FeedRecord.removed.is_(False),
            or_(FeedRecord.replaced.is_(None), FeedRecord.replaced > position.baseline),
        )
        if position.phase == "story" and position.cutoff is not None:
            query = query.where(FeedRecord.collected >= position.cutoff)
    else:
        query = query.where(FeedRecord.seq <= state.head)
    rows = list(db.session.scalars(query.order_by(FeedRecord.seq).limit(51)))
    page = rows[:50]
    caught_up = False
    if len(rows) > 50:
        position = position.model_copy(update={"after": page[-1].seq})
    elif position.phase == "changes":
        position = position.model_copy(update={"after": state.head})
        caught_up = True
    else:
        phase = {"source": "group", "group": "story", "story": "changes"}[position.phase]
        if phase == "story" and position.skip_history:
            phase = "changes"
        position = position.model_copy(update={"phase": phase, "after": position.baseline if phase == "changes" else 0})
    return FeedPage(version=1, records=[row.payload for row in page], position=position, caught_up=caught_up)
