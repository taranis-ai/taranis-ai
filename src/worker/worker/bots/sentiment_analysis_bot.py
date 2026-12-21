from llm_bot.schemas import SentimentRequest
from llm_bot.tasks.sentiment import prepare_sentiment

from worker.llm import get_decisions_client, run_decisions_tasks

from .base_bot import BaseBot


class SentimentAnalysisBot(BaseBot):
    def __init__(self):
        super().__init__()
        self.type = "SENTIMENT_ANALYSIS_BOT"
        self.name = "Sentiment Analysis Bot"
        self.description = "Bot to analyze the sentiment of news items' content"

    def execute(self, parameters: dict | None = None) -> dict:
        parameters = parameters or {}
        if not (stories := self.get_stories(parameters)):
            return {"message": "No stories found for sentiment analysis"}

        client = get_decisions_client(parameters)
        items = [item for story in stories for item in story.get("news_items", []) if item.get("content", "").strip()]
        tasks = [prepare_sentiment(SentimentRequest(text=item["content"])) for item in items]
        results = run_decisions_tasks(tasks, client, parameters)
        attributes = {
            item["id"]: [
                {"key": "sentiment_score", "value": str(result.sentiment.score)},
                {"key": "sentiment_category", "value": result.sentiment.label.value},
            ]
            for item, result in zip(items, results, strict=True)
        }
        if not attributes:
            return {"message": "No sentiment analysis results"}
        return {"message": "Sentiment analysis complete", "changes": {"item_attributes": attributes}}
