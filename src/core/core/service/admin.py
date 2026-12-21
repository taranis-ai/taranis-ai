import io
import json
from datetime import UTC, datetime
from typing import Any

from flask import Response, send_file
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
    def export_stories(cls, request_args: MultiDict[str, str]) -> Response | tuple[dict[str, Any], int]:
        try:
            query = ExportStoriesQuery.model_validate(request_args.to_dict())
        except ValidationError as exc:
            logger.warning("Invalid export stories query")
            return {"error": ExportStoriesQuery.format_validation_errors(exc)}, 400

        try:
            data = json.dumps(StoryService.export_page(query)).encode()
        except Exception:
            logger.exception("Failed to export stories")
            return {"error": "Failed to export stories"}, 500

        return send_file(
            io.BytesIO(data),
            download_name=cls.export_filename(metadata=query.metadata),
            mimetype="application/json",
            as_attachment=True,
        )
