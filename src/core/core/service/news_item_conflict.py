import json
from hashlib import sha256

from sqlalchemy import literal, select
from sqlalchemy.orm import joinedload, load_only, selectinload

from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.news_item_conflict import NewsItemConflict
from core.model.news_item_tag import NewsItemTagCluster
from core.model.osint_source import OSINTSource
from core.model.pending_conflict import PendingConflict
from core.model.revision import StoryRevision
from core.model.role_based_access import ItemType
from core.model.story import Story
from core.model.story_conflict import EDITABLE_STORY_FIELDS, StoryConflict
from core.model.user import User
from core.service.misp_auto_update import cancel_misp_auto_update_jobs
from core.service.role_based_access import RBACQuery, RoleBasedAccessService
from core.service.story_import import ImportArticles, apply_import, check_import_version, create_imported_story


def can_access_incoming(incoming: dict, user: User, write: bool = False, source_access: dict[str, bool] | None = None) -> bool:
    if source_access is None:
        source_access = {}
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
        key = item.get("osint_source_id") or "manual"
        if not isinstance(key, str):
            return False
        if key not in source_access:
            source = OSINTSource.get(key) or OSINTSource.get_by_key("manual")
            source_access[key] = bool(
                source
                and source.tlp_level.value in levels
                and RoleBasedAccessService.user_has_access_to_resource(RBACQuery(user, ItemType.OSINT_SOURCE, source.id, write))
            )
        if not source_access[key]:
            return False
    return True


def visible_conflict_counts(user: User | None) -> tuple[int, int]:
    """Count readable drafts without creating editor documents or review versions."""
    if user is None:
        return StoryConflict.get_count(), NewsItemConflict.get_count()
    drafts = select(StoryConflict.id, StoryConflict.incoming_story, literal(False), StoryConflict.replace_membership).union_all(
        select(NewsItemConflict.id, NewsItemConflict.incoming_story, literal(True), NewsItemConflict.replace_membership)
    )
    source_access = {}
    story_ids = set()
    article_drafts = {}
    for story_id, incoming, is_article, replace_membership in db.session.execute(drafts):
        if not can_access_incoming(incoming, user, source_access=source_access):
            continue
        if is_article:
            article_drafts[story_id] = (incoming["news_items"], replace_membership)
        else:
            story_ids.add(story_id)
    if not story_ids and not article_drafts:
        return 0, 0

    # Article drafts survive destination deletion. A hidden destination still requires access.
    owners = ImportArticles.owners_by_draft(article_drafts)
    if owners:
        for story_id in db.session.scalars(select(Story.id).where(Story.id.in_(owners.keys()))):
            owners[story_id].add(story_id)

    required = story_ids.union(*owners.values())
    visible = set()
    if required:
        levels = user.get_highest_tlp().get_accessible_levels()
        query = (
            Story.visible_query(user)
            .where(Story.id.in_(required))
            .options(
                load_only(Story.id),
                selectinload(Story.news_items)
                .load_only(NewsItem.id, NewsItem.osint_source_id)
                .options(joinedload(NewsItem.osint_source), selectinload(NewsItem.attributes)),
            )
        )
        visible = {story.id for story in db.session.scalars(query) if all(item.tlp_level.value in levels for item in story.news_items)}
    return len(story_ids & visible), sum(ids <= visible for ids in owners.values())


def review_version(draft: PendingConflict, stories: list[Story], user: User, write: bool = False) -> str | None:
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
        dates = {item.id: item.published.isoformat() if item.published else None for item in story.news_items}
        revisions[story.id] = (story.revision, db.session.scalar(snapshot), dates)
    if not can_access_incoming(draft.incoming_story, user, write):
        return None
    return sha256(json.dumps([draft.version, revisions], sort_keys=True).encode()).hexdigest()


def visible_story_conflicts(user: User, story_id: str | None = None):
    for draft in StoryConflict.pending(story_id):
        story = Story.get(draft.id)
        if story and (version := review_version(draft, [story], user)):
            yield draft, story, version


def resolve_story_conflict(story_id: str, resolution: dict, expected_version: str | None, user: User) -> tuple[dict, int]:
    conflict = StoryConflict.get(story_id)
    story = Story.get(story_id)
    if not story or not conflict:
        return {"error": "No conflict found"}, 404
    version = review_version(conflict, [story], user, write=True)
    if not version:
        return {"error": "User is not allowed to resolve this conflict"}, 403
    if expected_version != version:
        return {"error": "Conflict changed. Reload before resolving."}, 409

    data = {k: v for k, v in (conflict.incoming_story | resolution).items() if k in EDITABLE_STORY_FIELDS}
    if not can_access_incoming(data, user, write=True):
        return {"error": "User is not allowed to import this content"}, 403
    try:
        articles = ImportArticles.lookup(data.get("news_items", []), misp=conflict.replace_membership)
    except ValueError:
        return {"error": "Invalid or ambiguous article data"}, 400
    if articles.fresh and "ASSESS_CREATE" not in user.get_permissions():
        return {"error": "Creating articles is not allowed"}, 403
    data["id"] = story.id
    db.session.delete(conflict)
    if any(item.story_id != story.id for item in articles.matches.values()):
        if not NewsItemConflict.save(story.id, incoming_story=data, replace_membership=conflict.replace_membership, reviewed=True):
            return {"error": "Conflict retention is disabled"}, 409
        return {"message": "Review the matching articles.", "incoming_story_id": story.id}, 202
    response, code = apply_import(story, data, articles, user=user, replace=conflict.replace_membership)
    if code != 200:
        db.session.rollback()
    return response, code


class NewsItemConflictService:
    @staticmethod
    def review(draft: NewsItemConflict, user: User, write: bool = False):
        articles = ImportArticles.lookup(draft.incoming_story["news_items"], misp=draft.replace_membership)
        owners = {item.story_id for item in articles.matches.values() if item.story_id}
        stories = Story.get_bulk([*owners, draft.id])
        if not owners.issubset({story.id for story in stories}):
            return None
        version = review_version(draft, stories, user, write)
        if not version:
            return None
        return version, articles, stories

    @classmethod
    def visible(cls, user: User) -> list[dict]:
        result = []
        for draft in NewsItemConflict.pending():
            try:
                review = cls.review(draft, user)
            except ValueError:
                continue
            if not review:
                continue
            version, articles, stories = review
            result.append(
                {
                    "incoming_story_id": draft.id,
                    "incoming_story": draft.incoming_story,
                    "version": version,
                    "matches": [
                        {"incoming_index": index, "news_item_id": item.id, "existing_story_id": item.story_id}
                        for index, item in articles.matches.items()
                    ],
                    "local_story_ids": sorted(story.id for story in stories),
                    "unique_count": len(articles.fresh),
                }
            )
        return result

    @classmethod
    def resolve(cls, data: dict, user: User, replace: bool) -> tuple[dict, int]:
        story_id = data.get("incoming_story_id")
        stale = {"error": "Conflict changed. Reload before resolving."}
        if not isinstance(story_id, str) or not (draft := NewsItemConflict.get(story_id)):
            return stale, 409
        try:
            review = cls.review(draft, user, write=True)
        except ValueError:
            return stale, 409
        if not review:
            return {"error": "User is not allowed to resolve this conflict"}, 403
        version, articles, stories = review
        if data.get("version") != version:
            return stale, 409
        if not replace and data.get("action", "add_unique") not in ("add_unique", "discard"):
            return {"error": "Invalid conflict action"}, 400
        discard = not replace and data.get("action") == "discard"
        if not discard and articles.fresh and "ASSESS_CREATE" not in user.get_permissions():
            return {"error": "Creating articles is not allowed"}, 403

        db.session.delete(draft)
        db.session.flush()
        if replace:
            response, code = cls.take_incoming(draft, articles, stories, user)
            if code != 200:
                db.session.rollback()
                return response, code
            cancel_misp_auto_update_jobs(story.id for story in stories if story.id != story_id)
            return response, 200

        added = []
        if not discard:
            for item in articles.fresh:
                payload = {"title": item.title, "created": item.published, "news_items": [item.to_core_dict()]}
                result, code = create_imported_story(payload, [item], user, commit=False)
                if code != 200:
                    db.session.rollback()
                    return {"error": "Could not add the selected articles"}, code
                added.extend(result["news_item_ids"])
        db.session.commit()
        return {"message": "Conflict resolved", "added_ids": added}, 200

    @staticmethod
    def take_incoming(draft: NewsItemConflict, articles: ImportArticles, stories: list[Story], user: User) -> tuple[dict, int]:
        destination = next((story for story in stories if story.id == draft.id), None)
        # Ungrouping moves the unmatched siblings into separate stories too.
        tag_keys = {key for story in stories if story is not destination for item in story.news_items for key in item.get_tag_summary_keys()}
        replaced = [item for item in articles.matches.values() if item.story_id != draft.id]
        for item in replaced:
            check_import_version(item)
            db.session.delete(item)
        db.session.flush()
        for story in stories:
            if story is destination:
                continue
            db.session.expire(story, ["news_items"])
            response, code = Story.ungroup_story(story.id, user, commit=False)
            if code != 200:
                return response, code
        db.session.flush()
        NewsItemTagCluster.refresh_for_keys(tag_keys)

        payload = {
            key: value for key, value in draft.incoming_story.items() if key not in {"vote", "misp_auto_update", "revision", "conflict"}
        }
        if destination:
            retained = {i: item for i, item in articles.matches.items() if item.story_id == destination.id}
            return apply_import(destination, payload, ImportArticles(articles.items, retained), user, draft.replace_membership)
        return create_imported_story(payload, articles.items, user)
