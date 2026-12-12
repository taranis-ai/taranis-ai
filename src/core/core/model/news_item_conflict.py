import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import batched, chain, islice
from typing import TYPE_CHECKING

from models.assess import NewsItem as IncomingNewsItem
from sqlalchemy import func, select
from sqlalchemy.orm import Mapped, load_only, selectinload

from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.pending_conflict import ConflictAccess, PendingConflict
from core.model.revision import StoryRevision
from core.model.settings import Settings


if TYPE_CHECKING:
    from core.model.story import Story


AMBIGUOUS_ARTICLE_IDENTITY = "An incoming article matches multiple local articles. Correct its identity before replacing local articles."


@dataclass
class LiveArticleMatches:
    items: list[IncomingNewsItem]
    owned: list[dict] = field(default_factory=list)
    unowned: list[tuple[int, NewsItem]] = field(default_factory=list)
    local: dict[int, NewsItem] = field(default_factory=dict)
    fresh: list[int] = field(default_factory=list)
    changed_owners: set[str | None] = field(default_factory=set)
    conflicting_ids: list[str | None] = field(default_factory=list)
    ambiguous: bool = False

    @classmethod
    def from_identities(cls, items: list[IncomingNewsItem], identities) -> "LiveArticleMatches":
        matches = cls(items)
        seen = set()
        for index, (incoming, (by_id, by_content, multiple)) in enumerate(zip(items, identities, strict=True)):
            matches.ambiguous |= multiple
            local = by_id or by_content
            if local is None:
                keys = NewsItem.text_keys(incoming)
                if keys[0] not in seen:
                    matches.fresh.append(index)
                    seen.update(keys)
                continue
            matches.local[index] = local
            if by_id and not by_content:
                matches.changed_owners.add(by_id.story_id)
            matched_rows = [local]
            if by_id and by_content and by_id.id != by_content.id:
                matches.ambiguous = True
                matches.conflicting_ids = [by_id.story_id, by_content.story_id]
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

    def unique_indices(self) -> list[int]:
        ids = {self.items[i].import_id for i in self.local if self.items[i].id}
        indices = []
        for index in self.fresh:
            if item_id := self.items[index].import_id:
                if item_id in ids:
                    continue
                ids.add(item_id)
            indices.append(index)
        return indices


class NewsItemConflict(PendingConflict):
    __tablename__ = "news_item_conflict"

    matches: Mapped[list[dict]] = db.Column(db.JSON, nullable=False)
    destination_revision: Mapped[str | None] = db.Column(db.String(64))
    requires_analyst_decision: Mapped[bool] = db.Column(db.Boolean, nullable=False)

    @staticmethod
    def matching_documents(conflicts: Sequence["NewsItemConflict"]) -> Iterator[tuple["NewsItemConflict", LiveArticleMatches]]:
        articles = [[IncomingNewsItem.from_input(raw) for raw in conflict.incoming_story["news_items"]] for conflict in conflicts]
        identities = NewsItem.match_imports(list(chain.from_iterable(articles)), load_clearance=True)
        for conflict, items in zip(conflicts, articles, strict=True):
            yield conflict, LiveArticleMatches.from_identities(items, islice(identities, len(items)))

    def local_story_ids(self, matches: LiveArticleMatches) -> set[str]:
        return {self.id, *(match["existing_story_id"] for match in matches.owned)}

    def hold_for_analyst(self, destination: "Story | None") -> bool:
        if destination is None and self.destination_revision is not None and not self.requires_analyst_decision:
            # Reusing a deleted destination's ID must not release its pending review.
            self.requires_analyst_decision = True
        return self.requires_analyst_decision

    def destination_deleted(self, stories: dict[str, "Story"]) -> bool:
        return self.destination_revision is not None and self.id not in stories

    def form_version(self, versions: dict[str, str], matches: LiveArticleMatches) -> str:
        # Parentless articles have no story history. Include their editable child rows in the review.
        unowned = [
            (
                position,
                item.id,
                item.published,
                item.updated,
                sorted((a.id, a.key, a.value, a.binary_mime_type) for a in item.attributes),
                sorted((t.name, t.tag_type) for t in item.tags),
            )
            for position, item in matches.unowned
        ]
        state = (versions, matches.owned, unowned, matches.ambiguous)
        digest = sha256(json.dumps(state, sort_keys=True, default=str).encode()).hexdigest()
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
        local = {sid: story for _, _, stories in reviews for sid, story in stories.items()}
        versions = StoryRevision.review_versions(local.values())
        for row, matches, stories in reviews:
            yield {
                "incoming_story_id": row.id,
                "version": row.form_version({sid: versions[sid] for sid in stories}, matches),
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
        rows = db.session.execute(
            select(cls, func.json_array_length(cls.matches))
            .options(load_only(cls.id, cls.version))
            .order_by(cls.created.desc(), cls.id.desc())
        )
        retained = 0
        for conflict, count in rows:
            # Keep a conflict together so every offered replacement includes all expected owners.
            if (retained and retained + count > limit) or limit <= 0:
                db.session.delete(conflict)
            retained += count
