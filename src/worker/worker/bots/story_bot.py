from datetime import UTC, datetime
from urllib.parse import urlsplit

from llm_bot.schemas import ClusterRequest
from llm_bot.tasks.cluster import prepare_cluster
from rq import Retry
from rq.timeouts import JobTimeoutException

from worker.llm import get_llm_client, run_llm_tasks
from worker.log import logger

from .base_bot import BaseBot


CLUSTER_LEAD_CHARS = 100
# Keeps the summary under llm-bot's per-story limit (800 chars) so date, source, and lead survive long titles.
CLUSTER_TITLE_CHARS = 300
HOSTLESS_SCHEMES = ("mailto:", "tel:", "urn:", "data:")


def _host(url: str | None, *, bare_host: bool = True) -> str:
    # hostname drops credentials and port; malformed URLs yield no host instead of failing the batch.
    url = url or ""
    if url and "://" not in url and not url.startswith("//"):
        if not bare_host or url.lower().startswith(HOSTLESS_SCHEMES):
            # Relative links ("articles/story") and hostless schemes have no host of their own.
            return ""
        # Bare hosts like "example.org:8080" would otherwise parse as a scheme or path.
        url = f"//{url}"
    try:
        hostname = urlsplit(url).hostname
    except ValueError:
        return ""
    return (hostname or "").removeprefix("www.")


def _published(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        published = datetime.fromisoformat(value)
    except ValueError:
        return None
    if published.tzinfo is None:
        published = published.replace(tzinfo=UTC)
    return published.astimezone(UTC)


def _earliest_first(news_item: dict) -> tuple[bool, datetime]:
    published = _published(news_item.get("published"))
    # Items without a valid publication date sort last.
    return published is None, published or datetime.max.replace(tzinfo=UTC)


def cluster_summary(story: dict) -> str:
    """Describe a story by its earliest news item: title, publication time, source host, and text lead."""
    items = [item for item in story.get("news_items") or [] if isinstance(item, dict)]
    item = min(items, key=_earliest_first, default={})
    title = (item.get("title") or story.get("title") or "")[:CLUSTER_TITLE_CHARS]
    published = _published(item.get("published"))
    host = _host(item.get("link"), bare_host=False) or _host(item.get("source"))
    lead = (item.get("content") or "")[:CLUSTER_LEAD_CHARS]
    return f"Title: {title}\nPublished: {published.strftime('%Y-%m-%d %H:%M') if published else ''}\nSource: {host}\nLead: {lead}"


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
            request = ClusterRequest.model_validate(
                {"stories": [{"id": story["id"], "tags": story.get("tags", {}), "summary": cluster_summary(story)} for story in data]}
            )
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
