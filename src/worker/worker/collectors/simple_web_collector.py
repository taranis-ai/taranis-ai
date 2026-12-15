import datetime
import logging
from collections.abc import Iterable

from models.assess import NewsItem

from worker.collectors.base_web_collector import BaseWebCollector
from worker.log import logger


class SimpleWebCollector(BaseWebCollector):
    def __init__(self):
        super().__init__()
        self.type: str = "SIMPLE_WEB_COLLECTOR"
        self.name: str = "Simple Web Collector"
        self.description: str = "Collector for gathering news with Trafilatura"

        self.web_url: str
        self.xpath: str
        self.last_attempted: datetime.datetime | None = None
        self.digest_splitting_limit: int
        logger_trafilatura: logging.Logger = logging.getLogger("trafilatura")
        logger_trafilatura.setLevel(logging.WARNING)

    def parse_source(self, source: dict):
        super().parse_source(source)
        self.web_url = source["parameters"].get("WEB_URL", None)
        if not self.web_url:
            raise ValueError("No WEB_URL set")

    def collect(self, source: dict, manual: bool = False):
        with self.open_source(source):
            self.last_attempted = self.get_last_attempted(source)
            self.configure_primary_http_resource(source, self.web_url, manual=manual)
            if not self.last_attempted and not source.get("http_validators"):
                self.update_favicon(self.web_url, self.osint_source_id)
            return self.publish(self.collect_news(), source)

    def preview_collector(self, source: dict) -> list[dict]:
        with self.open_source(source):
            self.configure_primary_http_resource(source, self.web_url, manual=True)
            return self.preview(self.collect_news(), source)

    def handle_digests(self) -> Iterable[NewsItem]:
        if not self.xpath:
            raise ValueError("No XPATH set for digest splitting")

        web_content, _ = self.fetch_article_content(self.web_url, self.xpath)

        if content := self.xpath_extraction(web_content, self.xpath, False):
            self.split_digest_urls = self.get_urls(self.web_url, content)
            logger.info(f"Digest splitting {self.osint_source_id} returned {len(self.split_digest_urls)} available URLs")

            return self.parse_digests()

        return []

    def collect_news(self) -> Iterable[NewsItem]:
        if self.digest_splitting:
            return self.handle_digests()

        return [self.news_item_from_article(self.web_url, self.xpath)]
