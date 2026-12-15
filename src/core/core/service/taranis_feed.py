"""Append the first eligible copy of each article to the provider feed."""

from base64 import b64encode
from datetime import timedelta
from hashlib import sha256

from models.assess import TAG_MAX_LENGTH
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
from core.model.osint_source import OSINTSource, OSINTSourceGroup, OSINTSourceGroupOSINTSource
from core.model.story import Story
from core.model.taranis_connector import FeedRecord, PendingEnrichment, PublishedArticle, TaranisConnector


INTEGRATION_COLLECTORS = (COLLECTOR_TYPES.MISP_COLLECTOR, COLLECTOR_TYPES.RT_COLLECTOR)
INTEGRATION_ATTRIBUTES = ("rt_id", "misp_event_uuid", "misp_object_uuid", "has_proposals")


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
        enrichments=[row.to_cti_model() for row in IOC.get_for_iocs(iocs).values()],
    )


def _shareable_story(member_ids):
    # A summary can describe every article in a cluster.
    return ~Story.news_items.any(or_(NewsItem.osint_source_id.is_(None), NewsItem.osint_source_id.not_in(member_ids)))


def _restricted_publications(member_ids):
    return (
        db.select(PublishedArticle.publication_seq)
        .outerjoin(NewsItem, NewsItem.id == PublishedArticle.id)
        .where(~NewsItem.story.has(_shareable_story(member_ids)))
    )


def _publish_new(state: TaranisConnector, member_ids, limit: int) -> bool:
    """Append at most one page under the provider lock. Return whether another batch may be needed."""
    start = state.head
    for kind, ids in (
        ("group", db.select(OSINTSourceGroup.id).where(OSINTSourceGroup.id == state.source_group_id)),
        ("source", db.select(OSINTSource.id).where(OSINTSource.id.in_(member_ids))),
    ):
        column = ids.selected_columns.id
        ids = ids.where(~db.exists().where(FeedRecord.kind == kind, FeedRecord.object_id == column))
        for object_id in db.session.scalars(ids.order_by(column).limit(limit - (state.head - start))):
            state.head += 1
            db.session.add(FeedRecord(seq=state.head, kind=kind, object_id=object_id))
        if state.head - start == limit:
            return True

    # Requeue a withheld snapshot once its articles are shareable again. Keep its original history boundary.
    recovered = (
        db.select(FeedRecord)
        .where(
            FeedRecord.delivery_seq.is_(None),
            ~_restricted_publications(member_ids).where(PublishedArticle.publication_seq == FeedRecord.seq).exists(),
        )
        .order_by(FeedRecord.seq)
        .limit(limit - (state.head - start))
    )
    for row in db.session.scalars(recovered):
        state.head += 1
        row.delivery_seq = state.head
    if state.head - start == limit:
        return True

    new_items = db.select(NewsItem.story_id).where(~db.exists().where(PublishedArticle.id == NewsItem.id))
    stories = (
        db.select(Story)
        .where(
            Story.id.in_(new_items),
            ~Story.news_items.any(NewsItem.id.in_(db.select(PendingEnrichment.id))),
            _shareable_story(member_ids),
        )
        .options(
            selectinload(Story.attributes).undefer(NewsItemAttribute.binary_data),
            selectinload(Story.news_items).options(
                selectinload(NewsItem.osint_source),
                selectinload(NewsItem.tags),
                selectinload(NewsItem.attributes).undefer(NewsItemAttribute.binary_data),
            ),
        )
        .order_by(Story.id)
        .limit(limit - (state.head - start))
    )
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
    return state.head - start == limit


def _records(rows: list[FeedRecord], group_id: str, member_ids, members: set[str]):
    # Recheck current provenance before releasing even an earlier, already enriched snapshot.
    restricted = _restricted_publications(member_ids).where(PublishedArticle.publication_seq.in_([row.seq for row in rows]))
    excluded = set()
    deleted = set()
    for seq, missing in db.session.execute(restricted.add_columns(NewsItem.id.is_(None)).distinct()):
        excluded.add(seq)
        if missing:
            deleted.add(seq)
    for row in rows:
        if row.payload:
            if row.seq in excluded:
                # A deleted article cannot regain membership. Skip it on replay without queuing recovery on every pull.
                if row.seq not in deleted:
                    row.delivery_seq = None
            elif all(article["osint_source_id"] in members for article in row.payload["articles"]):
                yield PublishedStory.model_validate(row.payload)
        elif row.kind == "source":
            source = OSINTSource.get(row.object_id)
            if source and source.id in members:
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
                    groups=[group_id],
                )
        elif row.object_id == group_id and (group := OSINTSourceGroup.get(group_id)):
            yield Group(
                id=group.id, name=group.name, description=group.description, key=group.key, default=group.default, sources=sorted(members)
            )


def feed_page(state: TaranisConnector, position: Position | None, days: int | None, limit: int = 50) -> FeedPage:
    if position and (str(position.provider) != state.identity or max(position.after, position.baseline) > state.head):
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
        cutoff = BaseModel.utcnow() - timedelta(days=days) if days is not None else None
        position = Position(
            provider=state.identity, baseline=state.head, cutoff=cutoff, skip_history=days == 0, initializing=days is not None, scope=scope
        )
        if days is None:
            return FeedPage(version=1, records=[], position=position, caught_up=False)
    elif position.scope != scope:
        position = position.model_copy(update={"after": 0, "scope": scope})

    checked_backlog = position.initializing or position.after == state.head
    more = False
    if checked_backlog:
        db.session.execute(db.delete(PendingEnrichment).where(PendingEnrichment.marked_at <= BaseModel.utcnow() - PendingEnrichment.MAX_AGE))
        more = _publish_new(state, member_ids, limit)
        db.session.flush()
    if position.initializing:
        # Keep the first request’s collection cutoff even as indexing advances the publication baseline.
        position = position.model_copy(update={"baseline": state.head, "initializing": more})
        return FeedPage(version=1, records=[], position=position, caught_up=False)
    query = db.select(FeedRecord).where(FeedRecord.delivery_seq > position.after)
    if position.cutoff is not None:
        # Enrichment can delay publication past the baseline. Only initial matches
        # bring older publications of the same story into the collection window.
        recent_stories = (
            db.select(NewsItem.story_id)
            .join(PublishedArticle, PublishedArticle.id == NewsItem.id)
            .where(PublishedArticle.publication_seq <= position.baseline, NewsItem.collected >= position.cutoff)
        )
        related = (
            db.select(PublishedArticle.publication_seq)
            .join(NewsItem, NewsItem.id == PublishedArticle.id)
            .where(PublishedArticle.publication_seq <= position.baseline, NewsItem.story_id.in_(recent_stories))
        )
        query = query.where(or_(FeedRecord.kind != "story", FeedRecord.collected >= position.cutoff, FeedRecord.seq.in_(related)))
    elif position.skip_history:
        query = query.where(or_(FeedRecord.kind != "story", FeedRecord.seq > position.baseline))
    rows = list(db.session.scalars(query.order_by(FeedRecord.delivery_seq).limit(limit)))
    end = len(rows) < limit or rows[-1].delivery_seq == state.head
    position = position.model_copy(update={"after": state.head if end else rows[-1].delivery_seq})
    return FeedPage(
        version=1,
        records=list(_records(rows, group_id, member_ids, members)),
        position=position,
        caught_up=end and checked_backlog and not more,
    )
