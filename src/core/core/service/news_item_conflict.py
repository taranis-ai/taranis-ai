import json
from hashlib import sha256

from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.news_item_conflict import NewsItemConflict
from core.model.osint_source import OSINTSource
from core.model.revision import StoryRevision
from core.model.role_based_access import ItemType
from core.model.story import Story
from core.model.user import User
from core.service.misp_auto_update import cancel_misp_auto_update_jobs
from core.service.role_based_access import RBACQuery, RoleBasedAccessService


def can_access_incoming(incoming: dict, user: User, write: bool = False) -> bool:
    levels = user.get_highest_tlp().get_accessible_levels()

    def permitted(document: dict) -> bool:
        if document.get("tlp_level") and document["tlp_level"] not in levels:
            return False
        attributes = document.get("attributes") or []
        if isinstance(attributes, dict):
            attributes = [{"key": k, **v} if isinstance(v, dict) else {"key": k, "value": v} for k, v in attributes.items()]
        return isinstance(attributes, list) and all(
            attr.get("value") in levels
            for attr in attributes
            if isinstance(attr, dict) and attr.get("key") in ("TLP", "tlp_override") and attr.get("value")
        )

    if not permitted(incoming) or not isinstance(incoming.get("news_items", []), list):
        return False
    for item in incoming.get("news_items", []):
        if not isinstance(item, dict) or not permitted(item):
            return False
        source = OSINTSource.get(item.get("osint_source_id")) or OSINTSource.get_by_key("manual")
        if not source or source.tlp_level.value not in levels:
            return False
        if not RoleBasedAccessService.user_has_access_to_resource(RBACQuery(user, ItemType.OSINT_SOURCE, source.id, write)):
            return False
    return True


def review_version(incoming: dict, stories: list[Story], user: User, write: bool = False) -> str | None:
    """Bind the form to both sides of an accessible comparison."""
    levels = user.get_highest_tlp().get_accessible_levels()
    revisions = {}
    for story in stories:
        if not (story.allowed_to_update(user) if write else story.allowed_to_read(user)):
            return None
        if any(item.tlp_level.value not in levels for item in story.news_items):
            return None
        # A recreated story can reuse both the external ID and the revision number.
        snapshot = db.select(StoryRevision.id).where(StoryRevision.story_id == story.id, StoryRevision.revision == story.revision)
        revisions[story.id] = (story.revision, db.session.scalar(snapshot))
    if not can_access_incoming(incoming, user, write):
        return None
    return sha256(json.dumps([incoming, revisions], sort_keys=True).encode()).hexdigest()


class NewsItemConflictService:
    @staticmethod
    def matches(incoming: dict) -> tuple[list[NewsItem], list[Story]]:
        ids = [item["id"] for item in incoming["news_items"] if item.get("id")]
        items = NewsItem.get_bulk(ids)
        owners = {item.story_id for item in items if item.story_id}
        return items, Story.get_bulk([*owners, incoming["id"]])

    @classmethod
    def visible(cls, user: User) -> list[dict]:
        result = []
        for incoming in list(NewsItemConflict.story_index.values()):
            items, stories = cls.matches(incoming)
            if any(not item.story_id for item in items) or not (version := review_version(incoming, stories, user)):
                continue
            for item in items:
                conflict = NewsItemConflict(incoming["id"], item.id, item.story_id, incoming)
                result.append({**conflict.to_dict(), "version": version})
        return result

    @classmethod
    def resolve(cls, data: dict, user: User, replace: bool) -> tuple[dict, int]:
        story_id = data.get("incoming_story_id")
        stale = {"error": "Conflict changed. Reload before resolving."}
        if not isinstance(story_id, str) or not (incoming := NewsItemConflict.story_index.get(story_id)):
            return stale, 409
        items, stories = cls.matches(incoming)
        version = review_version(incoming, stories, user, write=True)
        if not version:
            return {"error": "User is not allowed to resolve this conflict"}, 403
        if data.get("version") != version or not items or any(not item.story_id for item in items):
            return stale, 409

        matched = {item.id for item in items}
        unique = [item for item in incoming["news_items"] if item.get("id") not in matched]
        if unique and "ASSESS_CREATE" not in user.get_permissions():
            return {"error": "Creating articles is not allowed"}, 403
        if replace:
            owners = {item.story_id for item in items}
            if any(story.id not in owners for story in stories):
                return {"error": "Destination story already exists"}, 409
            for item in items:
                db.session.delete(item)
            db.session.flush()
            for story in stories:
                db.session.expire(story, ["news_items"])
                response, code = Story.ungroup_story(story.id, user, commit=False)
                if code != 200:
                    db.session.rollback()
                    return response, code
            db.session.flush()
            response, code = Story.add(dict(incoming), user=user)
            if code != 200:
                return response, code
            cancel_misp_auto_update_jobs(sid for sid in owners if sid != story_id)
        else:
            if not unique:
                return {"error": "No unique articles to add"}, 400
            added = []
            for item in unique:
                payload, error = Story.check_news_item_data(item)
                if payload is None:
                    db.session.rollback()
                    return error or {"error": "Invalid article"}, 400
                result, code = Story.add_from_news_item(payload, user=user, commit=False)
                if code != 200:
                    db.session.rollback()
                    return {"error": "Could not add the selected articles"}, code
                added.extend(result["news_item_ids"])
            db.session.commit()
            response = {"message": "News items added successfully", "added_ids": added}

        if NewsItemConflict.story_index.get(story_id) is incoming:
            NewsItemConflict.remove_story(story_id)
        return response, 200
