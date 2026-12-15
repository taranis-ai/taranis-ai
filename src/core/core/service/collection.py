"""Source-scoped URL identity and non-destructive collection updates."""

import base64
from datetime import datetime
from typing import Literal

from models.assess import CollectedNewsItem
from models.assess import NewsItem as AssessNewsItem
from models.image_capture import capture_mime_type, capture_url_for_log
from models.news_image import MAX_RETAINED_IMAGES, CapturedImage
from psycopg.errors import SerializationFailure
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import joinedload
from sqlalchemy.orm.exc import StaleDataError

from core.log import logger
from core.managers.db_manager import TRANSACTION_ERRORS, db, handle_database_error
from core.model.bot import Bot
from core.model.news_item import NewsItem
from core.model.news_item_attachment import NewsItemAttachment
from core.model.osint_source import OSINTSource
from core.model.revision import advance_revision
from core.model.settings import Settings
from core.model.story import Story
from core.model.taranis_connector import PendingEnrichment
from core.service.misp_auto_update import refresh_misp_auto_update_jobs


class CollectionService:
    @staticmethod
    def ingest(data: list[dict], defer_images: bool = False) -> tuple[dict, int]:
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
        needs_images = []
        pending_enrichment = bool(payloads and Bot.get_collector_run_graph()[0])
        try:
            for index, payload in enumerate(payloads):
                result, status = CollectionService.ingest_item(payload, defer_images, pending_enrichment)
                skipped_images += result.get("skipped_images", 0)
                if status >= 300:
                    db.session.rollback()
                    error = result
                    break
                action = result["action"]
                if action == "needs_images":
                    needs_images.append(index)
                    continue
                counts[action] += 1
                images_at_capacity += result.get("images_at_capacity", 0)
                images_on_duplicates += result.get("images_on_duplicates", 0)
                if action in ("created", "updated", "grouped"):
                    story_ids.append(result["story_id"])
                    item_ids.extend(result["news_item_ids"])
                    refresh_misp_auto_update_jobs([result["story_id"]])
        except TRANSACTION_ERRORS as exc:
            error, status = handle_database_error(exc)
        except Exception:
            db.session.rollback()
            logger.exception("Failed to ingest collected news items")
            error = {"error": "Failed to ingest collected news items"}
            status = 500

        message = (
            f"{counts['created']} created, {counts['updated']} updated, {counts['grouped']} grouped, "
            f"{counts['unchanged']} unchanged, {counts['stale']} stale"
            if item_ids
            else "Image capture requested"
            if needs_images
            else "All news items were skipped"
        )
        return {
            **(error or {"message": message}),
            **({"needs_images": needs_images} if needs_images else {}),
            **({"skipped_images": skipped_images} if skipped_images else {}),
            **({"images_at_capacity": images_at_capacity} if images_at_capacity else {}),
            **({"images_on_duplicates": images_on_duplicates} if images_on_duplicates else {}),
            "counts": counts,
            "story_ids": list(dict.fromkeys(story_ids)),
            "news_item_ids": list(dict.fromkeys(item_ids)),
        }, status

    @classmethod
    def ingest_item(cls, payload: CollectedNewsItem, defer_images: bool, pending_enrichment: bool) -> tuple[dict, int]:
        retried = False
        while True:
            try:
                result, status = cls._collect_item(payload, defer_images)
                if status < 300:
                    if pending_enrichment and result.get("news_item_ids"):
                        PendingEnrichment.mark(result["news_item_ids"])
                    db.session.commit()
                return result, status
            except OperationalError as exc:
                if retried or not isinstance(exc.orig, SerializationFailure):
                    raise
                # Repeat the fuzzy search once with the concurrent insert visible.
                db.session.rollback()
                retried = True

    @classmethod
    def _collect_item(cls, payload: CollectedNewsItem, defer_images: bool) -> tuple[dict, int]:
        source = db.session.get(OSINTSource, payload.osint_source_id)
        if source is None:
            return {"error": "OSINT source not found"}, 400
        collection_hash = NewsItem.collection_hash(source.id, payload.link, payload.title, payload.content)
        now = NewsItem.utcnow()
        if source.key != "manual":
            payload.published = payload.published or now
            if item := cls._find_existing_item(payload, collection_hash):
                return cls._update_item(item, payload, now, defer_images)

        if defer_images:
            if source.key == "manual" and NewsItem.get_by_payload_identity(payload):
                return {"action": "unchanged"}, 200
            return {"action": "needs_images"}, 200

        images, skipped, at_capacity = cls._collect_images(payload)
        if source.key == "manual":
            result, status = Story.add_from_news_item(payload, captured_images=images)
            if status == 409 or (status == 400 and NewsItem.get_by_payload_identity(payload)):
                return {"action": "unchanged", "images_on_duplicates": len(images) + at_capacity, "skipped_images": skipped}, 200
            result["action"] = "created"
        else:
            try:
                result, status = cls._create_item(payload, collection_hash, images)
            except IntegrityError:
                # The unique collection hash decides concurrent first inserts.
                db.session.rollback()
                if item := cls._find_existing_item(payload, collection_hash):
                    return cls._update_item(item, payload, now, defer_images=False)
                if db.session.get(OSINTSource, payload.osint_source_id) is None:
                    return {"error": "Source changed during collection. Retry the collection."}, 409
                raise
        return {**result, "images_at_capacity": at_capacity, "skipped_images": skipped}, status

    @staticmethod
    def _collect_images(payload: CollectedNewsItem, item: NewsItem | None = None) -> tuple[list[NewsItemAttachment], int, int]:
        """Fill missing captions in place and return new images, invalid captures and overflow counts."""
        if not payload.captured_images:
            return [], 0, 0
        limit = Settings.get_settings().get("news_item_image_limit", MAX_RETAINED_IMAGES)
        by_digest = {attachment.digest: attachment for attachment in item.attachments} if item else {}
        image_count = sum(file.is_image for file in by_digest.values())
        new_images = []
        skipped = 0
        at_capacity = 0
        for capture in payload.captured_images:
            try:
                captured = CapturedImage.model_validate(capture)
                data = base64.b64decode(captured.data, validate=True)
                image = NewsItemAttachment(data, capture_mime_type(data), source_url=str(captured.source_url), description=captured.alt_text)
            except Exception as exc:
                url = capture.get("source_url") if isinstance(capture, dict) else None
                logger.warning(f"Skipping invalid image capture {capture_url_for_log(url)} ({type(exc).__name__})")
                skipped += 1
                continue
            match = by_digest.get(image.digest)
            if match is not None:
                if match.is_image and not match.description and image.description:
                    match.description = image.description
            elif image_count >= limit:
                at_capacity += 1
            else:
                image_count += 1
                new_images.append(image)
                by_digest[image.digest] = image
        return new_images, skipped, at_capacity

    @staticmethod
    def _find_existing_item(payload: AssessNewsItem, collection_hash: str) -> NewsItem | None:
        # Read the article and its expected story revision in the same snapshot.
        query = db.select(NewsItem).options(joinedload(NewsItem.story)).execution_options(populate_existing=True)
        item = db.session.scalar(query.where(NewsItem.hash == collection_hash))
        if item is not None or not payload.link:
            return item
        return db.session.execute(
            query.where(NewsItem.osint_source_id == payload.osint_source_id, NewsItem.link == payload.link)
            .order_by(NewsItem.collected.desc(), NewsItem.id.desc())
            .limit(1)
        ).scalar_one_or_none()

    @classmethod
    def _update_item(cls, item: NewsItem, payload: CollectedNewsItem, now: datetime, defer_images: bool) -> tuple[dict, int]:
        published = payload.published or now
        if item.published and published < item.published:
            return {"action": "stale"}, 200
        incoming = {
            "content": payload.content or item.content,
            "title": payload.title or (item.title if item.title.strip() else cls.fallback_title(payload.content or "")),
            "author": payload.author or item.author,
            "language": payload.language or item.language,
        }
        changed = any(
            NewsItem.normalized_content(getattr(item, field)) != NewsItem.normalized_content(value) for field, value in incoming.items()
        )
        # Publication-only updates do not advance the story revision.
        update = (
            db.update(NewsItem)
            .where(
                NewsItem.id == item.id,
                NewsItem.story_id == item.story_id,
                NewsItem.published == item.published,
                NewsItem.updated == item.updated,
            )
            .returning(NewsItem.id)
        )
        if not changed:
            if published != item.published and db.session.scalar(update.values(published=published, updated=item.updated)) is None:
                raise StaleDataError
            return {"action": "unchanged"}, 200
        story = item.story
        if story is None or story.find_attribute_by_key("rt_id"):
            return {"error": "Collected article belongs to a story that cannot be updated"}, 409
        if defer_images:
            return {"action": "needs_images"}, 200

        # Preserve the actual pre-change state, including items moved into this story.
        story.record_revision(note="before_collection_update")
        # A concurrent move can hold the item while its search trigger waits for our story revision.
        db.session.execute(db.select(NewsItem.id).where(NewsItem.id == item.id).with_for_update(nowait=True))
        update = update.values(**incoming, fuzzy_hash=NewsItem.get_fuzzy_hash(incoming["content"]), published=published, updated=now)
        if db.session.scalar(update) is None:
            raise StaleDataError
        new_images, skipped, at_capacity = cls._collect_images(payload, item)
        item.attachments.extend(new_images)
        result, status = cls._record_change(item, story, "updated")
        return {**result, "images_at_capacity": at_capacity, "skipped_images": skipped}, status

    @classmethod
    def _create_item(cls, payload: AssessNewsItem, collection_hash: str, images: list[NewsItemAttachment]) -> tuple[dict, int]:
        story = None
        number = None
        fingerprint = NewsItem.get_fuzzy_hash(payload.content)
        if fingerprint and db.engine.dialect.name == "postgresql":
            # A first match has no story revision yet. End the read-only identity
            # lookup so concurrent candidate scans and inserts are serializable.
            db.session.rollback()
            db.session.connection(execution_options={"isolation_level": "SERIALIZABLE"})
            if db.session.get(OSINTSource, payload.osint_source_id) is None:
                raise StaleDataError
        if fingerprint and (match := NewsItem.find_collection_match(payload.osint_source_id, fingerprint)):
            story_id, revision = match
            story = Story.get(story_id)
            if story is None or story.revision != revision:
                raise StaleDataError
            if story.find_attribute_by_key("rt_id"):
                story = None
            else:
                number = advance_revision(story)
        order = [entry.id for entry in story.ordered_news_items] if story else []
        item = NewsItem.from_payload(payload)
        item.attachments.extend(images)
        item.hash = collection_hash
        if not item.title:
            item.title = cls.fallback_title(item.content)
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
        return cls._record_change(item, story, action, number)

    @staticmethod
    def fallback_title(content: str) -> str:
        return " ".join(content.split())[:20].rstrip()

    @staticmethod
    def _record_change(
        item: NewsItem, story: Story, action: Literal["created", "updated", "grouped"], number: int | None = None
    ) -> tuple[dict, int]:
        actor = Story.last_change_for_source(item.osint_source)
        item.last_change = actor or "external"
        story.read = False
        story.clear_bot_execution_attributes()
        db.session.flush()
        Story.refresh_tag_summaries_for_news_items([item])
        story.update_status(change=actor)
        story.record_revision(note=f"collection_{action}", number=number)
        return {"action": action, "story_id": story.id, "news_item_ids": [item.id]}, 200
