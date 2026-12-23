from itertools import batched

from sqlalchemy.orm import load_only

from core.log import logger
from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.report_item import ReportItem
from core.model.revision import advance_revision
from core.model.story import Story
from core.model.user import User
from core.service.asset_intelligence import match_news_items
from core.service.misp_auto_update import refresh_misp_auto_update_jobs
from core.service.report_story_sync import ReportStorySyncService


class NewsItemService:
    @classmethod
    def update(cls, news_item_id: str, data, user: User):
        news_item = NewsItem.get(news_item_id)
        if not news_item:
            return {"error": "NewsItem not found"}, 404
        if not news_item.allowed_with_acl(user, require_write_access=True) or (
            news_item.story and not news_item.story.allowed_to_update(user)
        ):
            return {"error": "User does not have write access to this news item"}, 403
        response, status = news_item.update_item(data, actor=Story.last_change_for_user(user))
        if status != 200:
            db.session.rollback()
            return response, status

        if story := Story.get(news_item.story_id):
            match_news_items([news_item.id])
            story.record_revision(user, note="update_news_item")
            db.session.commit()
            refresh_misp_auto_update_jobs([story.id])
            return {"message": "Successfully updated News Item", "story_id": story.id, "news_item_id": news_item.id}, 200

        db.session.rollback()
        return {"error": "Unable to update News Itemm"}, 500

    @classmethod
    def delete(cls, news_item_id: str, user: User):
        news_item = NewsItem.get(news_item_id)
        if not news_item:
            logger.debug(f"NewsItem with id: {news_item_id} not found")
            return {"error": "NewsItem not found"}, 404
        if not news_item.allowed_with_acl(user, require_write_access=True):
            logger.debug("User does not have write access to this news item")
            return {"error": "User does not have write access to this news item"}, 403
        story_id = news_item.story_id
        story = Story.get(story_id)
        if not story:
            logger.debug(f"Story with id: {story_id} not found")
            return {"error": "Story not found"}, 404

        if Story.is_assigned_to_report([story_id]):
            logger.debug(f"Story with: {story_id} assigned to a report")
            return {"error": "Story is assigned to a report"}, 400

        story_actor = Story.last_change_for_user(user) or "internal"
        story.last_change = story_actor
        deleted_title = news_item.title
        story.news_items.remove(news_item)
        news_item.delete_item()
        if story.news_items and story.title == deleted_title:
            story.title = story.ordered_news_items[0].title
        story.update_status(change=story_actor)
        story.record_revision(user, note="delete_news_item")
        db.session.commit()
        refresh_misp_auto_update_jobs([story.id])
        logger.debug(f"NewsItem with id: {news_item_id} deleted")
        return {"message": "News Item deleted", "id": news_item.id, "story_id": story.id}, 200

    @staticmethod
    def update_language(news_item_id: str, language, actor: str | None = None) -> tuple[dict, int]:
        item = NewsItem.get(news_item_id)
        response, status = NewsItem.update_news_item_lang(news_item_id, language, actor=actor)
        if status == 200 and item:
            refresh_misp_auto_update_jobs([item.story_id])
        return response, status

    @staticmethod
    def update_attributes(news_item_id: str, attributes, actor: str | None = None, user: User | None = None) -> tuple[dict, int]:
        item = NewsItem.get(news_item_id)
        if (
            user is not None
            and item
            and (not item.allowed_with_acl(user, require_write_access=True) or (item.story and not item.story.allowed_to_update(user)))
        ):
            return {"error": "User does not have write access to this news item"}, 403
        response, status = NewsItem.update_attributes(news_item_id, attributes, actor=actor)
        if status == 200 and item:
            refresh_misp_auto_update_jobs([item.story_id])
        return response, status

    @staticmethod
    def update_tags(
        news_item: NewsItem,
        tags: list | dict,
        user: User | None = None,
        actor: str | None = None,
        replace: bool = True,
    ) -> tuple[dict, int]:
        response, status = news_item.set_tags(tags, user=user, actor=actor, replace=replace)
        if status == 200:
            refresh_misp_auto_update_jobs([news_item.story_id])
        return response, status

    @staticmethod
    def delete_for_sources(source_ids: list[str]) -> tuple[set[str], set[str]]:
        """Delete source items in the caller's transaction and return surviving and emptied story IDs."""
        source_items = NewsItem.osint_source_id.in_(source_ids)
        affected = db.select(NewsItem.story_id).where(source_items)
        stories = db.select(Story).options(load_only(Story.revision)).where(Story.id.in_(affected)).order_by(Story.id)
        # Report edits also update stories before products. A product can span multiple batches.
        story_ids: list[str] = []
        for story in db.session.scalars(stories.execution_options(yield_per=500)):
            advance_revision(story)
            story_ids.append(story.id)

        surviving: set[str] = set()
        deleted: set[str] = set()
        for ids in batched(story_ids, 500):
            # Deleting an empty story also removes its report links.
            ReportStorySyncService.clear_product_renders(ReportItem.get_for_stories(list(ids)))
            db.session.execute(db.delete(NewsItem).where(source_items, NewsItem.story_id.in_(ids)))
            emptied = db.delete(Story).where(Story.id.in_(ids), ~Story.news_items.any()).returning(Story.id)
            deleted.update(db.session.scalars(emptied))
            for story in db.session.scalars(db.select(Story).where(Story.id.in_(ids))):
                db.session.expire(story, ["news_items"])
                story.update_status(change="internal")
                story.record_revision(note="delete_osint_source", number=story.revision)
                surviving.add(story.id)

        db.session.execute(db.delete(NewsItem).where(source_items, NewsItem.story_id.is_(None)))
        return surviving, deleted

    @classmethod
    def has_related_news_items(cls, osint_source_ids: list[str]) -> bool:
        return db.session.execute(db.select(db.exists().where(NewsItem.osint_source_id.in_(osint_source_ids)))).scalar_one()
