import base64
import json
import re
from collections.abc import Iterable
from typing import Any

from models.assess import NewsItem
from models.image_match import inspect_capture, possible_article_colors, same_picture
from PIL import Image

from worker.core_api import CoreApi
from worker.log import logger


class NoChangeError(Exception):
    """Custom exception for when a source didn't change."""

    def __init__(self, message: str = "Not modified"):
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


class CollectionPublishError(RuntimeError):
    def __init__(self, story_ids: set[str], news_item_ids: list[str]):
        super().__init__("Cannot add news items")
        self.story_ids = sorted(story_ids)
        self.news_item_ids = news_item_ids


class BaseCollector:
    def __init__(self):
        self.type = "BASE_COLLECTOR"
        self.name = "Base Collector"
        self.description = "Base abstract type for all collectors"

        self.core_api = CoreApi()
        self.skipped_images = 0
        self.affected_story_ids: set[str] = set()

    def filter_by_word_list(self, news_items: Iterable[NewsItem], word_lists: list) -> Iterable[NewsItem]:
        if not word_lists:
            return news_items

        include_patterns: set[re.Pattern] = {
            re.compile(r"\b" + re.escape(entry["value"]) + r"\b", re.IGNORECASE)
            for word_list in word_lists
            if "COLLECTOR_INCLUDELIST" in word_list["usage"]
            for entry in word_list["entries"]
        }

        exclude_patterns: set[re.Pattern] = {
            re.compile(r"\b" + re.escape(entry["value"]) + r"\b", re.IGNORECASE)
            for word_list in word_lists
            if "COLLECTOR_EXCLUDELIST" in word_list["usage"]
            for entry in word_list["entries"]
        }
        if include_patterns or exclude_patterns:

            def matches_filters(item: NewsItem) -> bool:
                searchable_text = f"{item.title or ''} {item.content or ''}"
                return (not include_patterns or any(pattern.search(searchable_text) for pattern in include_patterns)) and (
                    not exclude_patterns or all(not pattern.search(searchable_text) for pattern in exclude_patterns)
                )

            return filter(matches_filters, news_items)

        return news_items

    def collect(self, source: dict, manual: bool = False) -> Any:
        raise NotImplementedError

    def preview_collector(self, source: dict) -> list[dict]:
        raise NotImplementedError

    def preview(self, news_items: Iterable[NewsItem], source: dict) -> list[dict]:
        items = [item.model_dump(mode="json") for item in self.filter_by_word_list(news_items, source.get("word_lists") or [])]
        logger.info(f"Previewing {len(items)} news items")
        return items

    def process_news_items_in_stories(self, stories: list[dict], source: dict, story_attribute_key: str | None = None) -> list[dict]:
        processed_stories = []
        for story in stories:
            new_story = story.copy()
            if news_items := new_story.get("news_items"):
                processed_news_items = self.filter_by_word_list(news_items, source.get("word_lists") or [])
                new_story["news_items"] = [item.model_dump(mode="json") for item in processed_news_items]
            processed_stories.append(new_story)
        return processed_stories

    def fetch_image(self, url: str) -> bytes | None:
        raise NotImplementedError

    def _capture_images(self, candidates: dict[str, str | None], remaining: int) -> list[dict]:
        distinct: list[tuple[bytes, bytes, dict]] = []
        for url, alt in candidates.items():
            try:
                data = self.fetch_image(url)
                if data is None:
                    self.skipped_images += 1
                    continue
                _, colors = inspect_capture(data)
            except (ValueError, OSError, EOFError, SyntaxError, IndexError, Image.DecompressionBombError):
                self.skipped_images += 1
                continue
            for stored, stored_colors, image in distinct:
                if data == stored or (possible_article_colors(colors, stored_colors) and same_picture(data, stored, stored_colors)):
                    image["aliases"].append(url)
                    image["alt_text"] = image["alt_text"] or alt
                    break
            else:
                distinct.append((data, colors, {"source_url": url, "alt_text": alt, "aliases": []}))

        captures = []
        for data, _, image in distinct:
            size = 4 * ((len(data) + 2) // 3) + len(json.dumps(image)) + 64
            if size > remaining:
                self.skipped_images += 1
                continue
            remaining -= size
            image["data"] = base64.b64encode(data).decode("ascii")
            captures.append(image)
        return captures

    def publish_articles(self, items: Iterable[NewsItem], source: dict, tlp: str | None = None) -> dict:
        news_item_ids = []
        skipped_items = 0
        images_at_capacity = 0
        images_on_duplicates = 0
        try:
            for item in self.filter_by_word_list(items, source.get("word_lists") or []):
                if tlp:
                    item.attributes = [*(item.attributes or []), {"key": "TLP", "value": tlp}]
                payload = item.model_dump(mode="json")
                candidates = item.image_candidates
                if candidates:
                    identity = {"osint_source_id": item.osint_source_id, "link": item.link, "title": item.title}
                    if not item.link or not item.title:
                        identity["content"] = item.content
                    known, at_capacity = self.core_api.get_known_news_item_images(identity)
                    if at_capacity:
                        images_at_capacity += len(candidates.keys() - known.keys())
                    candidates = {
                        url: alt for url, alt in candidates.items() if (bool(alt) and not known[url] if url in known else not at_capacity)
                    }
                    # Leave room for the JSON envelope within Core's 50 MiB request limit.
                    remaining = 49 * 1024 * 1024 - len(json.dumps(payload).encode())
                    payload["captured_images"] = self._capture_images(candidates, remaining)
                result = self.core_api.add_news_items([payload])
                if result:
                    self.affected_story_ids.update(result.get("story_ids", []))
                    news_item_ids.extend(result.get("news_item_ids", []))
                if not result or result.get("error"):
                    raise RuntimeError("Cannot add news items")
                skipped_items += result.get("counts", {}).get("unchanged", 0) + result.get("counts", {}).get("stale", 0)
                self.skipped_images += result.get("skipped_images", 0)
                images_at_capacity += result.get("images_at_capacity", 0)
                images_on_duplicates += result.get("images_on_duplicates", 0)
        except Exception:
            if source.get("parameters", {}).get("COLLECT_IMAGES") and self.affected_story_ids:
                self.core_api.run_post_collection_bots(source["id"], sorted(self.affected_story_ids))
            logger.exception("Could not publish collected article")
            raise CollectionPublishError(self.affected_story_ids, news_item_ids) from None
        message = f"Collected {len(self.affected_story_ids)} stories" if self.affected_story_ids else "All news items were skipped"
        if self.skipped_images:
            message += f". Skipped {self.skipped_images} images"
        if images_at_capacity:
            message += f". Skipped {images_at_capacity} at the per-item image limit"
        if images_on_duplicates:
            message += f". Skipped {images_on_duplicates} images from duplicate articles"
        result = {"message": message, "story_ids": sorted(self.affected_story_ids), "news_item_ids": news_item_ids}
        if skipped_items and news_item_ids:
            result["warning"] = f"{skipped_items} items were skipped"
            result["message"] += f". {result['warning']}"
        return result

    def publish(self, news_items: Iterable[NewsItem], source: dict):
        if source.get("parameters", {}).get("COLLECT_IMAGES"):
            result = self.publish_articles(news_items, source)
            if not self.affected_story_ids:
                raise NoChangeError(result["message"])
            return result["message"]
        filtered = self.filter_by_word_list(news_items, source.get("word_lists") or [])
        news_items_dicts = [item.model_dump(mode="json") for item in filtered]
        logger.info(f"Publishing {len(news_items_dicts)} news items to core api")
        if not news_items_dicts:
            return None
        if core_response := self.core_api.add_news_items(news_items_dicts):
            self.affected_story_ids.update(core_response.get("story_ids", []))
            if core_response.get("error"):
                if self.affected_story_ids:
                    self.core_api.run_post_collection_bots(source["id"], story_ids=sorted(self.affected_story_ids))
                raise CollectionPublishError(self.affected_story_ids, core_response.get("news_item_ids", []))
            core_message = core_response.get("message")
            if core_message == "All news items were skipped":
                raise NoChangeError("All news items were skipped")
            return core_message
        return None

    def publish_or_update_stories(self, story_lists: list[dict], source: dict, story_attribute_key: str | None = None):
        """
        story_lists example: [{title: str, news_items: list[NewsItem]}]
        """
        if not story_lists:
            logger.info(f"No stories to publish from source '{source.get('name')}' with id ({source.get('id')})")
            return None

        if not story_attribute_key:
            news_items = [item for story_list in story_lists for item in story_list["news_items"]]
            return self.publish(news_items, source)

        processed_stories = self.process_news_items_in_stories(story_lists, source, story_attribute_key)

        if story_attribute_key == "misp_event_uuid":
            logger.debug(f"Trying to publish {len(processed_stories)} stories from source {source.get('name'), source.get('id')}")
            if response := self.core_api.add_or_update_for_misp(processed_stories):
                self.affected_story_ids.update(response.get("details", {}).get("story_ids", []))
        else:
            processed_stories = self.set_attr_key_to_existing_stories(processed_stories, story_attribute_key, source)
            for story in processed_stories:
                if (response := self.core_api.add_or_update_story(story)) and (story_id := response.get("story_id") or response.get("id")):
                    self.affected_story_ids.add(story_id)
        return None

    def set_attr_key_to_existing_stories(self, new_stories: list[dict], story_attribute_key: str, source: dict) -> list[dict]:
        # sourcery skip: use-next
        existing_stories = self.core_api.get_stories({"source": source["id"]})
        if not existing_stories:
            return new_stories

        for story in new_stories:
            story_attributes = story.get("attributes", [])
            story_attr_value = None
            for attr in story_attributes:
                if attr.get("key") == story_attribute_key:
                    story_attr_value = attr.get("value")
                    break

            if story_attr_value is None:
                continue

            for existing_story in existing_stories:
                existing_attributes = existing_story.get("attributes", [])
                for existing_attr in existing_attributes:
                    if existing_attr.get("key") == story_attribute_key and story_attr_value == existing_attr.get("value"):
                        story["id"] = existing_story.get("id")
                        break
                if "id" in story:
                    break

        return new_stories
