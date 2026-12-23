from datetime import UTC, datetime

from flask.typing import ResponseReturnValue
from models.admin import ExportStoriesQuery
from pydantic import ValidationError
from werkzeug.datastructures import MultiDict

from core.log import logger
from core.service.story import StoryService


class AdminService:
    @staticmethod
    def export_filename(completed_at: float | None = None, metadata: bool = False) -> str:
        timestamp = datetime.fromtimestamp(completed_at, UTC) if completed_at is not None else datetime.now(UTC)
        prefix = "story_export_metadata" if metadata else "story_export"
        return f"{prefix}_{timestamp:%Y%m%dT%H%M%SZ}.json"

    @classmethod
    def export_stories(cls, request_args: MultiDict[str, str]) -> ResponseReturnValue:
        try:
            query = ExportStoriesQuery.model_validate(request_args.to_dict())
        except ValidationError as exc:
            logger.warning("Invalid export stories query")
            return {"error": ExportStoriesQuery.format_validation_errors(exc)}, 400

        return StoryService.export_file(query, cls.export_filename(metadata=query.metadata))
