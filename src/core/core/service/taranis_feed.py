"""Append the first eligible copy of each article to the provider feed."""

from base64 import b64encode
from datetime import timedelta

from models.cti import normalize_ioc_type, normalize_ioc_value
from models.taranis_connector import Article, Attribute, FeedPage, Group, Position, PublishedStory, Source
from models.types import COLLECTOR_TYPES
from sqlalchemy import or_
from sqlalchemy.orm import selectinload

from core.managers.db_manager import db
from core.model.base_model import BaseModel
from core.model.ioc import IOC
from core.model.news_item import NewsItem
from core.model.news_item_attribute import NewsItemAttribute
from core.model.osint_source import OSINTSource, OSINTSourceGroup
from core.model.story import Story
from core.model.taranis_connector import FeedRecord, PendingEnrichment, PublishedArticle, TaranisConnector


EXCLUDED_COLLECTORS = (COLLECTOR_TYPES.MISP_COLLECTOR, COLLECTOR_TYPES.RT_COLLECTOR)
PRIVATE_ATTRIBUTES = ("rt_id", "misp_event_uuid", "misp_object_uuid", "has_proposals")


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


def _story_payload(story: Story, items: list[NewsItem], publication_id: str) -> PublishedStory:
    articles = []
    iocs: set[tuple[str, str]] = set()
    for item in items:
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
        enrichments=[row.to_cti_model() for row in IOC.get_for_iocs(iocs).values()],
    )


def _shareable_story():
    private_attr = NewsItemAttribute.key.in_(PRIVATE_ATTRIBUTES)
    private_item = or_(~NewsItem.osint_source.has(OSINTSource.type.not_in(EXCLUDED_COLLECTORS)), NewsItem.attributes.any(private_attr))
    return ~Story.attributes.any(private_attr) & ~Story.news_items.any(private_item)


def _publish_new(state: TaranisConnector) -> None:
    # Called under the instance row lock. Unseen IDs include rows committed out of UUID/date order.
    def unseen(kind, column):
        return ~db.exists().where(FeedRecord.kind == kind, FeedRecord.object_id == column)

    for kind, model in (("source", OSINTSource), ("group", OSINTSourceGroup)):
        ids = db.select(model.id).where(unseen(kind, model.id)).order_by(model.id)
        if kind == "source":
            ids = ids.where(OSINTSource.type.not_in(EXCLUDED_COLLECTORS))
        else:
            ids = ids.where(OSINTSourceGroup.osint_sources.any(OSINTSource.type.not_in(EXCLUDED_COLLECTORS)))
        for object_id in db.session.scalars(ids):
            state.head += 1
            db.session.add(FeedRecord(seq=state.head, kind=kind, object_id=object_id))

    new_items = db.select(NewsItem.story_id).where(~db.exists().where(PublishedArticle.id == NewsItem.id))
    stories = (
        db.select(Story)
        .where(
            Story.id.in_(new_items),
            ~db.exists().where(PendingEnrichment.id == Story.id),
            _shareable_story(),
        )
        .options(
            selectinload(Story.attributes),
            selectinload(Story.news_items).options(
                selectinload(NewsItem.osint_source), selectinload(NewsItem.tags), selectinload(NewsItem.attributes)
            ),
        )
        .order_by(Story.id)
    )
    for story in db.session.scalars(stories.execution_options(yield_per=100)):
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
        payload = _story_payload(story, items, publication_id)
        state.head += 1
        db.session.add(
            FeedRecord(
                seq=state.head,
                kind="story",
                object_id=publication_id,
                collected=max(item.collected for item in items),
                payload=payload.model_dump(mode="json"),
            )
        )
        db.session.execute(db.insert(PublishedArticle), [{"id": item.id, "publication_seq": state.head} for item in items])


def _records(rows: list[FeedRecord]):
    # Recheck current provenance before releasing even an earlier, already enriched snapshot.
    excluded = set(
        db.session.scalars(
            db.select(PublishedArticle.publication_seq)
            .outerjoin(NewsItem, NewsItem.id == PublishedArticle.id)
            .where(PublishedArticle.publication_seq.in_([row.seq for row in rows]), ~NewsItem.story.has(_shareable_story()))
            .distinct()
        )
    )
    for row in rows:
        if row.payload:
            if row.seq not in excluded:
                yield PublishedStory.model_validate(row.payload)
        elif row.kind == "source":
            source = OSINTSource.get(row.object_id)
            if source and source.type not in EXCLUDED_COLLECTORS:
                yield Source(
                    id=source.id,
                    key=source.key,
                    manual=source.key == "manual",
                    name=source.name,
                    description=source.description,
                    rank=source.rank,
                    type=source.type,
                    tlp=source.tlp_level,
                    icon=b64encode(source.icon).decode() if source.icon else None,
                    groups=[group.id for group in source.groups],
                )
        elif group := OSINTSourceGroup.get(row.object_id):
            sources = [source.id for source in group.osint_sources if source.type not in EXCLUDED_COLLECTORS]
            if sources:
                yield Group(
                    id=group.id, name=group.name, description=group.description, key=group.key, default=group.default, sources=sources
                )


def feed_page(state: TaranisConnector, position: Position | None, days: int | None, limit: int = 50) -> FeedPage:
    if position and (str(position.provider) != state.identity or max(position.after, position.baseline) > state.head):
        raise ValueError("Invalid feed position")
    if position is None or position.after == state.head:
        _publish_new(state)
        db.session.flush()
    if position is None:
        cutoff = BaseModel.utcnow() - timedelta(days=days) if days else None
        position = Position(provider=state.identity, baseline=state.head, cutoff=cutoff, skip_history=days == 0)
        return FeedPage(version=1, records=[], position=position, caught_up=False)
    query = db.select(FeedRecord).where(FeedRecord.seq > position.after)
    if position.skip_history or position.cutoff:
        included = or_(FeedRecord.seq > position.baseline, FeedRecord.kind != "story")
        if position.cutoff:
            included = or_(included, FeedRecord.collected >= position.cutoff)
        query = query.where(included)
    rows = list(db.session.scalars(query.order_by(FeedRecord.seq).limit(limit)))
    caught_up = len(rows) < limit or rows[-1].seq == state.head
    position = position.model_copy(update={"after": state.head if caught_up else rows[-1].seq})
    return FeedPage(version=1, records=list(_records(rows)), position=position, caught_up=caught_up)
