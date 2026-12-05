"""Source-scoped URL identity and non-destructive collection updates."""

import hashlib
import json
from datetime import datetime
from typing import Literal

from models.assess import CollectedNewsItem
from models.assess import NewsItem as AssessNewsItem
from models.news_image import MAX_IMAGE_ALIASES, MAX_RETAINED_IMAGES, CapturedImage
from PIL import Image
from pydantic import ValidationError

from core.log import logger
from core.managers.db_manager import db
from core.model.news_item import NewsItem
from core.model.news_item_image import NewsItemImage
from core.model.osint_source import OSINTSource
from core.model.settings import Settings
from core.model.story import Story
from core.service.misp_auto_update import refresh_misp_auto_update_jobs


class CollectionService:
    @staticmethod
    def ingest(data: list[dict]) -> tuple[dict, int]:
        # Validate the batch before committing any items. Invalid input is not "unchanged".
        try:
            payloads = [CollectedNewsItem.from_input(item) for item in data]
        except ValidationError as exc:
            return AssessNewsItem.validation_error_response(exc, prefix="Invalid news item data"), 400

        counts = dict.fromkeys(("created", "updated", "grouped", "unchanged", "stale"), 0)
        story_ids: list[str] = []
        item_ids: list[str] = []
        error = {}
        status = 200
        skipped_images = 0
        images_at_capacity = 0
        images_on_duplicates = 0
        try:
            for payload in payloads:
                images = []
                for capture in payload.captured_images:
                    try:
                        images.append(NewsItemImage.from_capture(CapturedImage.model_validate(capture)))
                    except (ValueError, OSError, EOFError, SyntaxError, IndexError, Image.DecompressionBombError):
                        skipped_images += 1
                result, status = CollectionService.ingest_item(payload, images)
                if status >= 300:
                    db.session.rollback()
                    error = result
                    break
                db.session.commit()
                action = result["action"]
                counts[action] += 1
                images_at_capacity += result.get("images_at_capacity", 0)
                images_on_duplicates += result.get("images_on_duplicates", 0)
                if action in ("created", "updated", "grouped"):
                    story_ids.append(result["story_id"])
                    item_ids.extend(result["news_item_ids"])
                    refresh_misp_auto_update_jobs([result["story_id"]])
        except Exception:
            db.session.rollback()
            logger.exception("Failed to ingest collected news items")
            error = {"error": "Failed to ingest collected news items"}
            status = 500

        message = (
            f"{counts['created']} created, {counts['updated']} updated, {counts['grouped']} grouped, "
            f"{counts['unchanged']} unchanged, {counts['stale']} stale"
            if item_ids
            else "All news items were skipped"
        )
        return {
            **(error or {"message": message}),
            **({"skipped_images": skipped_images} if skipped_images else {}),
            **({"images_at_capacity": images_at_capacity} if images_at_capacity else {}),
            **({"images_on_duplicates": images_on_duplicates} if images_on_duplicates else {}),
            "counts": counts,
            "story_ids": list(dict.fromkeys(story_ids)),
            "news_item_ids": list(dict.fromkeys(item_ids)),
        }, status

    @classmethod
    def ingest_item(cls, payload: CollectedNewsItem, images: list[NewsItemImage]) -> tuple[dict, int]:
        """Resolve collection identity while holding the source lock until the caller commits."""
        source = db.session.execute(
            db.select(OSINTSource).where(OSINTSource.id == payload.osint_source_id).with_for_update()
        ).scalar_one_or_none()
        if source is None:
            return {"error": "OSINT source not found"}, 400
        collection_hash = cls._collection_hash(payload)
        if source.key != "manual":
            now = NewsItem.utcnow()
            payload.published = payload.published or now
            if item := cls._find_existing_item(payload, collection_hash):
                return cls._update_item(item, payload, now, images)

        images, captions, aliases, at_capacity = cls._distinct_images(images, [])
        for image, urls in aliases.items():
            image.aliases = urls
        for image, caption in captions.items():
            image.description = caption
        if source.key == "manual":
            result, status = Story.add_from_news_item(payload, captured_images=images)
            if status == 409:
                return {"action": "unchanged", "images_on_duplicates": len(images) + at_capacity}, 200
            result["action"] = "created"
        else:
            result, status = cls._create_item(payload, collection_hash, images)
        return {**result, "images_at_capacity": at_capacity}, status

    @staticmethod
    def _distinct_images(
        captures: list[NewsItemImage], existing: list[NewsItemImage]
    ) -> tuple[list[NewsItemImage], dict[NewsItemImage, str], dict[NewsItemImage, list[str]], int]:
        if not captures:
            return [], {}, {}, 0
        limit = Settings.get_settings().get("news_item_image_limit", MAX_RETAINED_IMAGES)
        retained = existing.copy()
        at_capacity = 0
        by_digest = {image.digest: image for image in retained}
        captions = {}
        aliases = {}
        for image in captures:
            match = by_digest.get(image.digest) or next((stored for stored in retained if stored.matches(image)), None)
            if match is None:
                if len(retained) >= limit:
                    at_capacity += 1
                    continue
                retained.append(image)
                by_digest[image.digest] = image
            else:
                by_digest[image.digest] = match
                urls = [*aliases.get(match, match.aliases), image.source_url, *image.aliases]
                aliases[match] = list(dict.fromkeys(url for url in urls if url != match.source_url))[-MAX_IMAGE_ALIASES:]
                if not match.description and image.description:
                    captions.setdefault(match, image.description)
        changed_aliases = {image: urls for image, urls in aliases.items() if image.aliases != urls}
        return retained[len(existing) :], captions, changed_aliases, at_capacity

    @staticmethod
    def _collection_hash(payload: AssessNewsItem) -> str:
        identity = [payload.osint_source_id, payload.link] if payload.link else [payload.osint_source_id, payload.title, payload.content]
        return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()

    @classmethod
    def known_images(cls, payload: AssessNewsItem) -> dict:
        source = db.session.get(OSINTSource, payload.osint_source_id)
        if source is None:
            return {"urls": {}, "at_capacity": False}
        if source.key == "manual":
            item = NewsItem.get_by_payload_identity(payload)
        else:
            item = cls._find_existing_item(payload, cls._collection_hash(payload))
        if item is None or item.osint_source_id != source.id:
            return {"urls": {}, "at_capacity": False}
        known = {url: bool(image.description) for image in item.images for url in (*image.aliases, image.source_url)}
        limit = Settings.get_settings().get("news_item_image_limit", MAX_RETAINED_IMAGES)
        return {"urls": known, "at_capacity": len(item.images) >= limit}

    @staticmethod
    def _find_existing_item(payload: AssessNewsItem, collection_hash: str) -> NewsItem | None:
        item = NewsItem.get_by_hash(collection_hash)
        if item is not None or not payload.link:
            return item
        return db.session.execute(
            db.select(NewsItem)
            .where(NewsItem.osint_source_id == payload.osint_source_id, NewsItem.link == payload.link)
            .order_by(NewsItem.collected.desc(), NewsItem.id.desc())
            .limit(1)
        ).scalar_one_or_none()

    @classmethod
    def _update_item(cls, item: NewsItem, payload: CollectedNewsItem, now: datetime, images: list[NewsItemImage]) -> tuple[dict, int]:
        story_id = item.story_id
        # Match bot saves' lock order. A move already holding the item may need the story next.
        story = db.session.scalar(db.select(Story).where(Story.id == story_id).with_for_update()) if story_id is not None else None
        current_item = db.session.scalar(
            db.select(NewsItem)
            .where(NewsItem.id == item.id, NewsItem.story_id == story_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if current_item is None:
            return {"error": "Collected article is being edited or has moved. Retry the collection."}, 409
        item = current_item
        published = payload.published or now
        if item.published and published < item.published:
            return {"action": "stale"}, 200
        incoming = {
            "content": payload.content or item.content,
            "title": payload.title or (item.title if item.title.strip() else cls._fallback_title(payload.content or "")),
            "author": payload.author or item.author,
            "language": payload.language or item.language,
        }
        changed = any(
            NewsItem.normalized_content(getattr(item, field)) != NewsItem.normalized_content(value) for field, value in incoming.items()
        )
        existing = item.images if images else []
        new_images, descriptions, aliases, at_capacity = cls._distinct_images(images, existing)

        article_changed = changed or new_images or descriptions
        if article_changed or aliases:
            if story is None or story.find_attribute_by_key("rt_id"):
                return {"error": "Collected article belongs to a story that cannot be updated"}, 409
            for image, urls in aliases.items():
                image.aliases = urls

        if not article_changed:
            if published != item.published:
                db.session.execute(db.update(NewsItem).where(NewsItem.id == item.id).values(published=published, updated=item.updated))
            return {"action": "unchanged", "images_at_capacity": at_capacity}, 200

        assert story is not None
        # Preserve the actual pre-change state, including items moved into this story.
        story.record_revision(note="before_collection_update")
        if new_images:
            NewsItemImage.share_blobs(new_images)
            item.images.extend(new_images)
        for stored, description in descriptions.items():
            stored.description = description
        if changed:
            for field, value in incoming.items():
                setattr(item, field, value)
            item.fuzzy_hash = NewsItem.get_fuzzy_hash(item.content)
        item.published = published
        item.updated = now
        result, status = cls._record_change(item, story, "updated", images_only=not changed)
        return {**result, "images_at_capacity": at_capacity}, status

    @classmethod
    def _create_item(cls, payload: AssessNewsItem, collection_hash: str, images: list[NewsItemImage]) -> tuple[dict, int]:
        match = NewsItem.find_collection_match(payload)
        story = None
        if match:
            story = db.session.execute(db.select(Story).where(Story.id == match[1]).with_for_update()).scalar_one_or_none()
            if story and any(attribute.key == "rt_id" for attribute in story.attributes):
                story = None

        order = [entry.id for entry in story.ordered_news_items] if story else []
        NewsItemImage.share_blobs(images)
        item = NewsItem.from_payload(payload)
        item.images.extend(images)
        item.hash = collection_hash
        if not item.title:
            item.title = cls._fallback_title(item.content)
        if story:
            story.news_items.append(item)
            db.session.flush()
            story.news_item_order = [*order, item.id]
            action = "grouped"
        else:
            story = Story(title=item.title, news_items=[])
            story.news_items.append(item)
            db.session.add(story)
            action = "created"
        return cls._record_change(item, story, action)

    @staticmethod
    def _fallback_title(content: str) -> str:
        return " ".join(content.split())[:20].rstrip()

    @staticmethod
    def _record_change(
        item: NewsItem, story: Story, action: Literal["created", "updated", "grouped"], *, images_only: bool = False
    ) -> tuple[dict, int]:
        actor = Story.last_change_for_source(item.osint_source)
        item.last_change = actor or "external"
        if images_only:
            story.remove_attributes(["IMAGE2TEXT_BOT"])
            story.updated = item.updated
        else:
            story.read = False
            story.clear_bot_execution_attributes()
        db.session.flush()
        Story.refresh_tag_summaries_for_news_items([item])
        story.update_status(change=actor, refresh_timestamps=not images_only)
        story.record_revision(note=f"collection_{action}")
        return {"action": action, "story_id": story.id, "news_item_ids": [item.id]}, 200
