from llm_bot.schemas import ClusterRequest
from llm_bot.tasks.cluster import prepare_cluster
from rq import Retry
from rq.timeouts import JobTimeoutException

from worker.llm import get_llm_client, run_llm_tasks
from worker.log import logger

from .base_bot import BaseBot


# llm-bot builds the clustering text from these fields of the earliest news item; nothing else is handed over.
CLUSTER_ITEM_FIELDS = ("title", "content", "published", "link", "source")


def _cluster_story(story: dict) -> dict:
    """Story as sent to llm-bot; its title is the fallback when the earliest item has none."""
    return {
        "id": story["id"],
        "title": story.get("title"),
        "tags": story.get("tags", {}),
        "news_items": [
            {field: item.get(field) for field in CLUSTER_ITEM_FIELDS} for item in story.get("news_items") or [] if isinstance(item, dict)
        ],
    }


class StoryBot(BaseBot):
    def __init__(self, language="en"):
        super().__init__()

        self.type = "STORY_BOT"
        self.name = "Story Clustering Bot"
        self.description = "Bot for clustering NewsItems to stories via natural language processing"
        self.language = language

    def execute(self, parameters: dict | None = None) -> dict | Retry:
        if not parameters:
            parameters = {}
        if not (data := self.get_stories(parameters)):
            return {"message": "No new stories found"}
        logger.info(f"Clustering {len(data)} stories")
        client = get_llm_client(parameters)
        try:
            request = ClusterRequest.model_validate({"stories": [_cluster_story(story) for story in data]})
        except JobTimeoutException:
            raise
        except Exception:
            logger.exception("Invalid story clustering input")
            raise RuntimeError("Story clustering failed") from None
        results = run_llm_tasks([prepare_cluster(request)], client, parameters)
        if isinstance(results, Retry):
            return results
        response = results[0]

        clusters = [cluster for cluster in response.cluster_ids.event_clusters if len(cluster) > 1]
        if not clusters:
            return {"message": f"{response.message}. No clusters found."}

        return {"message": response.message, "changes": {"groups": clusters}}
