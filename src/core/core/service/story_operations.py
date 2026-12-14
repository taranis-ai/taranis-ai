from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from models.assess import NewsItem as AssessNewsItem
from sqlalchemy import ColumnElement, select, tuple_
from sqlalchemy.orm.exc import StaleDataError

from core.managers.db_manager import db
from core.model.osint_source import OSINTSource
from core.model.revision import advance_revisions
from core.model.role_based_access import ItemType
from core.service.role_based_access import RBACQuery, RoleBasedAccessService


if TYPE_CHECKING:
    from core.model.news_item import NewsItem
    from core.model.story import Story
    from core.model.user import User


class NewsItemOwnershipChanged(StaleDataError):
    """An article or its expected owner changed before the transfer completed."""


class StoryWriteAccessDenied(Exception):
    """The analyst lacks write access to a story or parentless article in a transfer."""


class StoryOperationsService:
    IMPORTANT_RELEVANCE_BONUS = 3
    IN_REPORT_RELEVANCE_BONUS = 3

    @staticmethod
    def get_initial_relevance_for_source(osint_source_id: str | None) -> int:
        if not osint_source_id:
            return 0
        if osint_source := OSINTSource.get(osint_source_id):
            return osint_source.rank
        return 0

    @classmethod
    def get_initial_relevance_for_news_item(cls, news_item: NewsItem | AssessNewsItem | dict[str, Any]) -> int:
        if isinstance(news_item, dict):
            return cls.get_initial_relevance_for_source(news_item.get("osint_source_id"))
        return cls.get_initial_relevance_for_source(getattr(news_item, "osint_source_id", None))

    @classmethod
    def calculate_source_relevance(cls, story: Story) -> int:
        return max((cls.get_initial_relevance_for_news_item(news_item) for news_item in story.news_items), default=0)

    @staticmethod
    def calculate_vote_score(story: Story) -> int:
        return (story.likes or 0) - (story.dislikes or 0)

    @classmethod
    def calculate_important_bonus(cls, story: Story) -> int:
        return cls.IMPORTANT_RELEVANCE_BONUS if story.important else 0

    @classmethod
    def calculate_in_report_bonus(cls, story: Story, in_reports_count: int | None = None) -> int:
        from core.model.story import ReportItemStory

        report_count = in_reports_count if in_reports_count is not None else ReportItemStory.count(story.id)
        return cls.IN_REPORT_RELEVANCE_BONUS if report_count > 0 else 0

    @classmethod
    def calculate_relevance_feedback(cls, story: Story, in_reports_count: int | None = None) -> int:
        return cls.calculate_vote_score(story) + cls.calculate_important_bonus(story) + cls.calculate_in_report_bonus(story, in_reports_count)

    @classmethod
    def recompute_relevance(cls, story: Story, in_reports_count: int | None = None) -> int:
        story.relevance = (
            cls.calculate_source_relevance(story)
            + cls.calculate_relevance_feedback(story, in_reports_count)
            + (story.relevance_override or 0)
        )
        return story.relevance

    @staticmethod
    def sync_vote_counts(story: Story) -> None:
        from core.model.story import NewsItemVote

        votes = list(db.session.execute(db.select(NewsItemVote).filter(NewsItemVote.item_id == story.id)).scalars())
        story.likes = sum(1 for vote in votes if vote.like)
        story.dislikes = sum(1 for vote in votes if vote.dislike)

    @staticmethod
    def _vote_merge_key(vote: Any) -> tuple[bool, int | None]:
        return (vote.user_id is None, vote.user_id if vote.user_id is not None else vote.id)

    @classmethod
    def merge_votes_into_story(cls, target_story: Story, absorbed_story_ids: list[str]) -> None:
        if not absorbed_story_ids:
            return

        from core.model.story import NewsItemVote

        merged_story_ids = [target_story.id, *absorbed_story_ids]
        votes = list(db.session.execute(db.select(NewsItemVote).filter(NewsItemVote.item_id.in_(merged_story_ids))).scalars())
        votes_by_user: dict[tuple[bool, int | None], list[Any]] = defaultdict(list)
        for vote in votes:
            votes_by_user[cls._vote_merge_key(vote)].append(vote)

        for user_votes in votes_by_user.values():
            active_votes = [vote for vote in user_votes if vote.user_vote]
            directions = {vote.user_vote for vote in active_votes}
            keeper = next((vote for vote in user_votes if vote.item_id == target_story.id), user_votes[0])

            if len(directions) == 1:
                direction = directions.pop()
                keeper.item_id = target_story.id
                keeper.like = direction == "like"
                keeper.dislike = direction == "dislike"
                for vote in user_votes:
                    if vote is not keeper:
                        db.session.delete(vote)
            else:
                for vote in user_votes:
                    db.session.delete(vote)

        cls.sync_vote_counts(target_story)

    @staticmethod
    def delete_votes_for_story_ids(story_ids: list[str]) -> None:
        if not story_ids:
            return

        from core.model.story import NewsItemVote

        db.session.execute(db.delete(NewsItemVote).where(NewsItemVote.item_id.in_(story_ids)))

    @staticmethod
    def cleanup_orphan_votes() -> int:
        from core.model.story import NewsItemVote, Story

        result = db.session.execute(
            db.delete(NewsItemVote).where(~db.exists().where(Story.id == NewsItemVote.item_id)).returning(NewsItemVote.id)
        )
        return len(result.scalars().all())

    @staticmethod
    def _expected_owners(owners: Mapping[str, str | None]) -> ColumnElement[bool]:
        from core.model.news_item import NewsItem

        condition = tuple_(NewsItem.id, NewsItem.story_id).in_([(item_id, owner) for item_id, owner in owners.items() if owner is not None])
        if unowned := [item_id for item_id, owner in owners.items() if owner is None]:
            condition |= NewsItem.story_id.is_(None) & NewsItem.id.in_(unowned)
        return condition

    @classmethod
    def selected_news_items(cls, expected_owners: Mapping[str, str | None]) -> list[NewsItem]:
        from core.model.news_item import NewsItem

        if not expected_owners:
            return []
        query = select(NewsItem).where(cls._expected_owners(expected_owners)).order_by(NewsItem.id)
        items = list(db.session.scalars(query.execution_options(populate_existing=True)))
        if len(items) != len(expected_owners):
            raise NewsItemOwnershipChanged("News item ownership changed")
        return items

    @classmethod
    def transfer_news_items_to_story(
        cls,
        target_story: Story,
        news_items: Iterable[NewsItem],
        stories: Mapping[str, Story],
        user: User | None = None,
        reserved_revisions: dict[str, int] | None = None,
    ) -> list[Story]:
        from core.model.news_item import NewsItem
        from core.model.news_item_attribute import NewsItemAttribute
        from core.model.role import TLPLevel

        moved = {item.id: item for item in news_items if item.story_id != target_story.id}
        expected_owners = {item_id: item.story_id for item_id, item in moved.items()}
        source_ids = list(dict.fromkeys(owner for owner in expected_owners.values() if owner is not None))
        if target_story.id not in stories or any(source_id not in stories for source_id in source_ids):
            raise NewsItemOwnershipChanged("A story disappeared during transfer")
        sources = [stories[source_id] for source_id in source_ids]
        if user is not None:
            unowned_items = [item for item in moved.values() if item.story_id is None]
            osint_source_ids = {item.osint_source_id for story in stories.values() for item in story.news_items}
            osint_source_ids.update(item.osint_source_id for item in unowned_items)
            access = RBACQuery(user, ItemType.OSINT_SOURCE, require_write_access=True)
            query = select(OSINTSource.id).where(OSINTSource.id.in_(osint_source_ids))
            writable: set[str | None] = set(db.session.scalars(RoleBasedAccessService.filter_query_with_acl(query, access)))
            if None in osint_source_ids and RoleBasedAccessService.user_has_access_to_resource(access):
                writable.add(None)
            if any(not story.allowed_to_update(user, writable) for story in stories.values()):
                raise StoryWriteAccessDenied
            accessible_tlps = user.get_highest_tlp().get_accessible_levels()
            if any(item.osint_source_id not in writable or item.tlp_level.value not in accessible_tlps for item in unowned_items):
                raise StoryWriteAccessDenied
        # Versioned UPDATEs must succeed before the bulk article write and its search triggers.
        # A pipeline may already have advanced the first revision for this stage.
        if reserved_revisions:
            advance_revisions(story for story in stories.values() if story.id not in reserved_revisions)
            for story_id in stories:
                reserved_revisions.pop(story_id, None)
        else:
            advance_revisions(stories.values())
        if not moved:
            return []

        overrides = [story.find_attribute_by_key("tlp_override") for story in [target_story, *sources]]
        if levels := [attribute.tlp_level for attribute in overrides if attribute and attribute.value]:
            target_story.upsert_attribute(NewsItemAttribute("tlp_override", TLPLevel.get_most_restrictive_tlp(levels).value))

        target_story.news_item_order = [*(item.id for item in target_story.ordered_news_items), *moved]
        update = db.update(NewsItem).where(cls._expected_owners(expected_owners)).values(story_id=target_story.id).returning(NewsItem.id)
        updated = db.session.scalars(update)
        if len(updated.all()) != len(moved):
            raise NewsItemOwnershipChanged("News item ownership changed during transfer")
        # Bulk DML synchronizes columns, but loaded relationships still describe the old graph.
        for story in [target_story, *sources]:
            db.session.expire(story, ["news_items"])
        for item in moved.values():
            db.session.expire(item, ["story"])
        return sources

    @classmethod
    def finalize_story_merge(
        cls,
        target_story: Story,
        source_stories: list[Story],
        revision_note: str,
        actor: str | None = None,
        user: User | None = None,
    ) -> None:
        # Local import: report_story_sync imports core.model.story, which imports this module.
        from core.service.report_story_sync import ReportStorySyncService

        processed_stories = {target_story, *source_stories}
        absorbed_story_ids: list[str] = []
        absorbed_overrides = [target_story.relevance_override or 0]

        for source_story in source_stories:
            if len(source_story.news_items) == 0:
                absorbed_story_ids.append(source_story.id)
                absorbed_overrides.append(source_story.relevance_override or 0)

        target_story.relevance_override = max(absorbed_overrides)
        if absorbed_story_ids:
            from core.model.comment import Comment

            db.session.execute(db.update(Comment).where(Comment.story_id.in_(absorbed_story_ids)).values(story_id=target_story.id))
        cls.merge_votes_into_story(target_story, absorbed_story_ids)
        # Absorbed stories are deleted below; ON DELETE CASCADE would otherwise drop their report links.
        affected_reports = ReportStorySyncService.keep_memberships_after_merge(target_story, source_stories, absorbed_story_ids)
        type(target_story).update_stories(processed_stories, actor=actor)
        # Snapshot reports only after update_stories recomputed TLP and other status fields.
        ReportStorySyncService.record_report_revisions(affected_reports, user, revision_note)
        for story in processed_stories:
            story.record_revision(user, note=revision_note, number=story.revision)
        type(target_story).refresh_tag_summaries_for_stories(processed_stories)
