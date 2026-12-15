"""Append the first eligible copy of each article to the provider feed."""

from base64 import b64encode
from datetime import timedelta
from hashlib import sha256

from models.assess import TAG_MAX_LENGTH
from models.cti import normalize_ioc_type, normalize_ioc_value
from models.taranis_connector import Article, Attribute, FeedPage, Group, Position, PublishedStory, Source
from models.types import COLLECTOR_TYPES
from pydantic import ValidationError
from sqlalchemy import and_, or_
from sqlalchemy.orm import selectinload

from core.log import logger
from core.managers.db_manager import db
from core.model.base_model import BaseModel
from core.model.bot import Bot
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.osint_source import OSINTSource, OSINTSourceGroup, OSINTSourceGroupOSINTSource
from core.model.story import Story
from core.model.taranis_connector import FeedRecord, PublishedArticle, TaranisConnector


INTEGRATION_COLLECTORS = (COLLECTOR_TYPES.MISP_COLLECTOR, COLLECTOR_TYPES.RT_COLLECTOR)
INTEGRATION_ATTRIBUTES = ("rt_id", "misp_event_uuid", "misp_object_uuid", "has_proposals")
ENRICHMENT_GRACE = timedelta(minutes=5)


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
        if not row.key.startswith("report_") and row.key not in INTEGRATION_ATTRIBUTES
    ]


def _story_payload(story: Story, items: list[NewsItem], publication_id: str) -> PublishedStory:
    articles = []
    iocs: set[tuple[str, str]] = set()
    for item in items:
        tags = [
            {"name": tag.name, "tag_type": tag.tag_type or "misc"}
            for tag in item.tags
            # SQLite may contain older tags that cannot fit in a subscriber's columns.
            if tag.name
            and len(tag.name) <= TAG_MAX_LENGTH
            and len(tag.tag_type or "") <= TAG_MAX_LENGTH
            and not (tag.tag_type or "").lower().startswith("report_")
        ]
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
    complete_story = len(items) == len(story.news_items)
    return PublishedStory(
        id=publication_id,
        title=story.title if complete_story else items[0].title,
        created=story.created if complete_story else min(item.published for item in items),
        updated=story.updated if complete_story else max(item.updated for item in items),
        last_change=story.last_change if complete_story else items[0].last_change,
        summary=story.summary if complete_story else None,
        description=story.description if complete_story else None,
        relevance_override=story.relevance_override if complete_story else 0,
        attributes=_attributes(attr for attr in story.attributes if complete_story or attr.key in {"TLP", "tlp_override"}),
        articles=articles,
        enrichments=list(IOC.get_for_iocs(iocs).values()),
    )


def _shareable_story(member_ids):
    # A summary can describe every article in a cluster.
    return ~Story.news_items.any(or_(NewsItem.osint_source_id.is_(None), NewsItem.osint_source_id.not_in(member_ids)))


def _publish_new(head: int, group_id: str, member_ids, limit: int) -> int:
    """Append at most one page and return the new publication sequence."""
    stop = head + limit
    for kind, ids in (
        ("group", db.select(OSINTSourceGroup.id).where(OSINTSourceGroup.id == group_id)),
        ("source", db.select(OSINTSource.id).where(OSINTSource.id.in_(member_ids))),
    ):
        column = ids.selected_columns.id
        ids = ids.where(~db.exists().where(FeedRecord.kind == kind, FeedRecord.object_id == column))
        for object_id in db.session.scalars(ids.order_by(column).limit(stop - head)):
            head += 1
            db.session.add(FeedRecord(seq=head, kind=kind, object_id=object_id))
        if head == stop:
            return head

    unpublished = ~db.exists().where(PublishedArticle.id == NewsItem.id)
    new_items = db.select(NewsItem.story_id).where(unpublished)
    stories = (
        db.select(Story)
        .where(Story.id.in_(new_items), _shareable_story(member_ids))
        .options(
            selectinload(Story.attributes).undefer(NewsItemAttribute.binary_data),
            selectinload(Story.news_items).options(
                selectinload(NewsItem.osint_source),
                selectinload(NewsItem.tags),
                selectinload(NewsItem.attributes).undefer(NewsItemAttribute.binary_data),
            ),
        )
        .order_by(Story.id)
        .limit(stop - head)
    )
    bots, _ = Bot.get_collector_run_graph()
    if bots:
        # A lost or partial bot run must never hold up the feed.
        now = BaseModel.utcnow()
        recent = NewsItem.last_change.startswith("collector_", autoescape=True) & NewsItem.updated.between(now - ENRICHMENT_GRACE, now)
        completed = and_(*(Story.attributes.any(NewsItemAttribute.key == bot.type.name) for bot in bots))
        stories = stories.where(or_(completed, ~Story.news_items.any(unpublished & recent)))
    for story in db.session.scalars(stories):
        ordered = story.ordered_news_items
        seen = set(
            db.session.scalars(
                db.select(PublishedArticle.id).join(NewsItem, NewsItem.id == PublishedArticle.id).where(NewsItem.story_id == story.id)
            )
        )
        items = [item for item in ordered if item.id not in seen]
        if not items:
            continue
        publication_id = story.id
        if db.session.scalar(db.select(FeedRecord.seq).where(FeedRecord.kind == "story", FeedRecord.object_id == story.id)):
            publication_id = Story.uuid7_str()
        try:
            payload = _story_payload(story, items, publication_id).model_dump(mode="json")
        except ValidationError:
            # Consume the slot even on a one-record page so the next pull can advance.
            logger.warning("Skipping invalid Taranis feed story %s", story.id)
            payload = None
        head += 1
        db.session.add(
            FeedRecord(
                seq=head,
                kind="story",
                object_id=publication_id,
                collected=max(item.collected for item in items) if payload else None,
                payload=payload,
            )
        )
        db.session.execute(db.insert(PublishedArticle), [{"id": item.id, "publication_seq": head} for item in items])
    return head


def _records(rows: list[FeedRecord], group_id: str, member_ids, members: set[str]):
    # Recheck current provenance before releasing even an earlier, already enriched snapshot.
    restricted = (
        db.select(PublishedArticle.publication_seq)
        .outerjoin(NewsItem, NewsItem.id == PublishedArticle.id)
        .where(PublishedArticle.publication_seq.in_([row.seq for row in rows]), ~NewsItem.story.has(_shareable_story(member_ids)))
    )
    excluded = set(db.session.scalars(restricted))
    for row in rows:
        if row.kind == "story":
            if row.payload and row.seq not in excluded and all(article["osint_source_id"] in members for article in row.payload["articles"]):
                yield PublishedStory.model_validate(row.payload)
        elif row.kind == "source":
            source = OSINTSource.get(row.object_id)
            if source and source.id in members:
                yield Source(
                    id=source.id,
                    key=source.key if len(source.key or "") <= 64 else None,
                    manual=source.key == "manual",
                    name=source.name,
                    description=source.description,
                    rank=source.rank if 0 <= source.rank <= 5 else 0,
                    type=source.type,
                    tlp=source.tlp_level,
                    icon=b64encode(source.icon).decode() if source.icon else None,
                    groups=[group_id],
                )
        elif row.object_id == group_id and (group := OSINTSourceGroup.get(group_id)):
            yield Group(
                id=group.id,
                name=group.name,
                description=group.description,
                key=group.key if len(group.key or "") <= 64 else None,
                default=group.default,
                sources=sorted(members),
            )


def feed_page(state: TaranisConnector, position: Position | None, days: int | None, limit: int = 50) -> FeedPage:
    if position and (str(position.provider) != state.identity or position.after > state.head):
        raise ValueError("Invalid feed position")
    group_id = state.source_group_id
    if not group_id:
        raise ValueError("A publishing source group is required")
    membership = OSINTSourceGroupOSINTSource
    member_ids = db.select(membership.osint_source_id).where(membership.osint_source_group_id == group_id)
    members = set(db.session.scalars(member_ids))
    # Revisit previously withheld records if the operator edits the group. Imports are idempotent.
    scope = sha256("|".join([group_id, *sorted(members)]).encode()).hexdigest()
    if position is None:
        # Save the original window before transferring any data, even if a page needs a retry.
        now = BaseModel.utcnow()
        position = Position(
            provider=state.identity,
            scope=scope,
            cutoff=now - timedelta(days=days) if days is not None else None,
            history_until=now if days else None,
        )
        return FeedPage(version=1, records=[], position=position, caught_up=False)
    if position.scope != scope:
        position = position.model_copy(update={"after": 0, "scope": scope})

    caught_up = False
    if position.after == state.head:
        start = state.head
        state.head = _publish_new(start, group_id, member_ids, limit)
        caught_up = state.head - start < limit
        db.session.flush()
    query = db.select(FeedRecord).where(FeedRecord.seq > position.after)
    if position.cutoff is not None:
        included = or_(FeedRecord.kind != "story", FeedRecord.collected >= position.cutoff)
        if position.history_until:
            # A matching article can still be waiting for enrichment.
            recent_stories = db.select(NewsItem.story_id).where(NewsItem.collected.between(position.cutoff, position.history_until))
            related = (
                db.select(PublishedArticle.publication_seq)
                .join(NewsItem, NewsItem.id == PublishedArticle.id)
                .where(NewsItem.story_id.in_(recent_stories))
            )
            included = or_(included, FeedRecord.seq.in_(related))
        query = query.where(included)
    rows = list(db.session.scalars(query.order_by(FeedRecord.seq).limit(limit)))
    position = position.model_copy(update={"after": rows[-1].seq if len(rows) == limit else state.head})
    return FeedPage(
        version=1,
        records=list(_records(rows, group_id, member_ids, members)),
        position=position,
        caught_up=caught_up,
    )
