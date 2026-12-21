import re

from worker.log import logger

from .base_bot import BaseBot
from .tagging_content import _news_item_content_for_tagging


class TaggingBot(BaseBot):
    def __init__(self):
        super().__init__()
        self.type = "TAGGING_BOT"
        self.name = "Tagging Bot"
        self.description = "Bot for tagging news items based on regular expressions"

    def execute(self, parameters: dict | None = None) -> dict[str, list[str]] | dict[str, str]:
        if not parameters:
            parameters = {}
        regexp = parameters.get("REGULAR_EXPRESSION")
        if not regexp:
            raise ValueError("TaggingBot requires REGULAR_EXPRESSION parameter")

        if not (data := self.get_stories(parameters)):
            return {"message": "No new stories found"}

        found_tags: dict[str, list[str]] = {}
        for story in data:
            for news_item in story["news_items"]:
                findings: set[str] = set()
                existing_tags = self._tag_names(news_item.get("tags") or {})

                analyzed_content = set(_news_item_content_for_tagging(news_item).split())

                for element in analyzed_content:
                    if (finding := re.search(f"({regexp})", element.strip(".,"))) and finding[1] not in existing_tags:
                        findings.add(finding[1])
                found_tags[news_item["id"]] = sorted(findings)
                self.save_tags(news_item["id"], news_item.get("story_id", story["id"]), found_tags[news_item["id"]])

        logger.info({"message": f"Extracted {len(found_tags)} tags"})
        return found_tags

    @staticmethod
    def _tag_names(tags) -> set[str]:
        if isinstance(tags, dict):
            return set(tags)
        if isinstance(tags, list):
            return {tag["name"] for tag in tags if isinstance(tag, dict) and isinstance(tag.get("name"), str)}
        return set()
