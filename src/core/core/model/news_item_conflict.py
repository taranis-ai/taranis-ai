import json
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import batched, chain, islice
from typing import TYPE_CHECKING

from models.assess import NewsItem as IncomingNewsItem
from sqlalchemy import func, select
from sqlalchemy.orm import Mapped, joinedload, selectinload

from core.managers.db_manager import db
from core.model.news_item import ImportIdentityIndex, NewsItem, NewsItemNewsItemAttribute
from core.model.news_item_attribute import NewsItemAttribute
from core.model.news_item_tag import NewsItemTag
from core.model.pending_conflict import ConflictAccess, PendingConflict
from core.model.settings import Settings


if TYPE_CHECKING:
    from core.model.story import Story


AMBIGUOUS_ARTICLE_IDENTITY = "An incoming article matches multiple local articles. Correct its identity before replacing local articles."


@dataclass
class LiveArticleMatches:
    owned: list[dict] = field(default_factory=list)
    unowned: list[tuple[int, NewsItem]] = field(default_factory=list)
    fresh: list[tuple[int, IncomingNewsItem]] = field(default_factory=list)
    matched_incoming_ids: set[str] = field(default_factory=set)
    ambiguous: bool = False

    @classmethod
    def from_identities(cls, items: list[IncomingNewsItem], identities) -> "LiveArticleMatches":
        matches = cls()
        for index, (incoming, (by_id, by_content, multiple)) in enumerate(zip(items, identities, strict=True)):
            matches.ambiguous |= multiple
            if by_id is None and by_content is None:
                matches.fresh.append((index, incoming))
                continue
            if item_id := incoming.import_id:
                matches.matched_incoming_ids.add(item_id)
            matched_rows = [by_id or by_content]
            if by_id and by_content and by_id.id != by_content.id:
                matches.ambiguous = True
                matched_rows.append(by_content)
            for item in matched_rows:
                if item.story_id is None:
                    matches.unowned.append((index, item))
                else:
                    matches.owned.append(
                        {
                            "incoming_index": index,
                            "incoming_news_item_id": incoming.id,
                            "news_item_id": item.id,
                            "existing_story_id": item.story_id,
                        }
                    )
        return matches

    @staticmethod
    def unowned_review_state(unowned: Iterable[tuple[int, NewsItem]], for_update: bool = False) -> dict[str, tuple]:
        """Capture parentless articles and their editable child rows for the review token."""
        articles = {item.id: item for _, item in unowned}
        batches = list(batched(sorted(articles), 500))
        if for_update:
            # Holding the referenced parent keys blocks new tags and attribute associations until adoption commits.
            for ids in batches:
                db.session.execute(select(NewsItem.id).where(NewsItem.id.in_(ids)).order_by(NewsItem.id).with_for_update()).all()

        state = {}
        for ids in batches:
            tag_query = select(NewsItemTag.news_item_id, NewsItemTag.name, NewsItemTag.tag_type).where(NewsItemTag.news_item_id.in_(ids))
            if for_update:
                # An existing tag, attribute or association can change without writing its parent.
                links = NewsItemNewsItemAttribute
                db.session.execute(
                    select(links.news_item_id)
                    .join(NewsItemAttribute, NewsItemAttribute.id == links.news_item_attribute_id)
                    .where(links.news_item_id.in_(ids))
                    .order_by(links.news_item_id, links.news_item_attribute_id)
                    .with_for_update()
                ).all()
                tag_query = tag_query.order_by(NewsItemTag.id).with_for_update()

            tags = defaultdict(list)
            for article_id, name, tag_type in db.session.execute(tag_query):
                tags[article_id].append((name, tag_type))

            if for_update:
                # Use the state after any wait for both the token and the subsequent clearance check.
                query = (
                    select(NewsItem)
                    .where(NewsItem.id.in_(ids))
                    .options(joinedload(NewsItem.osint_source), selectinload(NewsItem.attributes))
                    .execution_options(populate_existing=True)
                )
                rows = db.session.scalars(query)
            else:
                rows = (articles[article_id] for article_id in ids)

            for item in rows:
                attrs = sorted((attr.id, attr.key, attr.value, attr.binary_mime_type) for attr in item.attributes)
                state[item.id] = (
                    item.story_id,
                    item.updated.isoformat() if item.updated else None,
                    attrs,
                    sorted(tags[item.id], key=json.dumps),
                )
        return state

    def unique_indices(self) -> list[int]:
        # Mirror sequential inserts, including the broader match for an incoming article with only a URL.
        offered = ImportIdentityIndex[IncomingNewsItem]()
        indices = []
        for index, item in self.fresh:
            item_id = item.import_id
            by_content, _ = offered.content_match(item)
            if item_id in self.matched_incoming_ids or item_id in offered.ids or by_content:
                continue
            offered.add(item)
            indices.append(index)
        return indices


class NewsItemConflict(PendingConflict):
    __tablename__ = "news_item_conflict"

    matches: Mapped[list[dict]] = db.Column(db.JSON, nullable=False)
    destination_revision: Mapped[int | None] = db.Column(db.Integer)
    requires_analyst_decision: Mapped[bool] = db.Column(db.Boolean, nullable=False)

    @staticmethod
    def matching_documents(conflicts: Sequence["NewsItemConflict"]) -> Iterator[tuple["NewsItemConflict", LiveArticleMatches]]:
        articles = [[IncomingNewsItem.from_input(raw) for raw in conflict.incoming_story["news_items"]] for conflict in conflicts]
        identities = iter(NewsItem.import_identity_matches_bulk(list(chain.from_iterable(articles)), load_clearance=True))
        for conflict, items in zip(conflicts, articles, strict=True):
            yield conflict, LiveArticleMatches.from_identities(items, islice(identities, len(items)))

    def current_matches(self) -> LiveArticleMatches:
        return next(self.matching_documents([self]))[1]

    def local_story_ids(self, matches: LiveArticleMatches) -> set[str]:
        return {self.id, *(match["existing_story_id"] for match in matches.owned)}

    def hold_for_analyst(self, destination: "Story | None") -> bool:
        if destination is None and self.destination_revision is not None and not self.requires_analyst_decision:
            # Reusing a deleted destination's ID must not release its pending review.
            self.requires_analyst_decision = True
            self.version = self.uuid7_str()
        return self.requires_analyst_decision

    def destination_deleted(self, stories: dict[str, "Story"]) -> bool:
        return self.destination_revision is not None and self.id not in stories

    def form_version(self, stories: dict[str, "Story"], matches: LiveArticleMatches, unowned_state: dict[str, tuple]) -> str:
        revisions = sorted((sid, story.revision) for sid, story in stories.items())
        ownership = [(m["incoming_index"], m["news_item_id"], m["existing_story_id"]) for m in matches.owned]
        unowned = [(position, row.id, unowned_state.get(row.id)) for position, row in matches.unowned]
        digest = sha256(json.dumps([revisions, ownership, unowned, matches.ambiguous]).encode()).hexdigest()
        return f"{self.version}:{digest}"

    @classmethod
    def visible_reviews(cls, access: ConflictAccess, conflicts: Sequence["NewsItemConflict"]):
        from core.model.story import Story

        reviews = list(cls.matching_documents([row for row in conflicts if access.permits(row.incoming_story)]))
        local_ids = {story_id for row, matches in reviews for story_id in row.local_story_ids(matches)}
        visible = {}
        hidden_destinations = set()
        for ids in batched(sorted(local_ids), 500):
            query = Story.visible_query(access.user, select(Story).where(Story.id.in_(ids))).options(
                selectinload(Story.news_items).selectinload(NewsItem.attributes),
                selectinload(Story.news_items).joinedload(NewsItem.osint_source),
            )
            for story in db.session.scalars(query):
                if access.permits_articles(story):
                    visible[story.id] = story
            missing = set(ids) - visible.keys()
            if missing:
                hidden_destinations.update(db.session.scalars(select(Story.id).where(Story.id.in_(missing))))
        for row, matches in reviews:
            if row.id in hidden_destinations or any(m["existing_story_id"] not in visible for m in matches.owned):
                continue
            if all(access.permits_unowned(item) for _, item in matches.unowned):
                yield row, matches, {sid: visible[sid] for sid in sorted(row.local_story_ids(matches)) if sid in visible}

    @classmethod
    def visible_forms(cls, access: ConflictAccess, conflicts: Sequence["NewsItemConflict"] | None = None) -> Iterator[dict]:
        reviews = list(cls.visible_reviews(access, cls.pending() if conflicts is None else conflicts))
        unowned_state = LiveArticleMatches.unowned_review_state(chain.from_iterable(matches.unowned for _, matches, _ in reviews))
        for row, matches, stories in reviews:
            yield {
                "incoming_story_id": row.id,
                "version": row.form_version(stories, matches, unowned_state),
                "incoming_story": row.incoming_story,
                "matches": matches.owned,
                "local_story_ids": list(stories),
                "destination_deleted": row.destination_deleted(stories),
                "unique_news_item_indices": matches.unique_indices(),
            }

    @classmethod
    def review_count(cls, access: ConflictAccess | None = None) -> int:
        if access is None:
            return cls.get_count()
        return sum(1 for _ in cls.visible_reviews(access, cls.pending()))

    @classmethod
    def enforce_quota(cls) -> None:
        limit = int(Settings.get_settings()["default_news_item_conflict_retention"])
        rows = db.session.execute(select(cls.id, func.json_array_length(cls.matches)).order_by(cls.created.desc(), cls.id.desc()))
        retained = 0
        expired = []
        for story_id, count in rows:
            # Keep a conflict together so every offered replacement includes all expected owners.
            if (retained and retained + count > limit) or limit <= 0:
                expired.append(story_id)
            retained += count
        if expired:
            db.session.execute(db.delete(cls).where(cls.id.in_(expired)))
