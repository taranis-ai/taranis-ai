from datetime import UTC, datetime

from flask.typing import ResponseReturnValue
from models.admin import ExportStoriesQuery
from pydantic import ValidationError
from werkzeug.datastructures import MultiDict

from core.log import logger
from core.service.story import StoryService


class AdminService:
    @staticmethod
    def export_stories(request_args: MultiDict[str, str]) -> ResponseReturnValue:
        try:
            query = ExportStoriesQuery.model_validate(request_args.to_dict())
        except ValidationError as exc:
            logger.warning("Invalid export stories query")
            return {"error": ExportStoriesQuery.format_validation_errors(exc)}, 400

        prefix = "story_export_metadata" if query.metadata else "story_export"
        return StoryService.export_file(query, f"{prefix}_{datetime.now(UTC):%Y%m%dT%H%M%SZ}.json")
