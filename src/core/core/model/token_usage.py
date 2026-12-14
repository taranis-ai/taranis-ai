from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.orm import Mapped

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


class TokenUsage(BaseModel):
    """One row per LLM provider call. Endpoint and model are copies so history survives endpoint deletion."""

    __tablename__ = "token_usage"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    created: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow, nullable=False, index=True)
    feature: Mapped[str] = db.Column(db.String(32), nullable=False)
    llm_endpoint_id: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH), nullable=True)
    endpoint_name: Mapped[str] = db.Column(db.String(100), nullable=False)
    model: Mapped[str] = db.Column(db.String(255), nullable=False)
    # Cached input is part of input, and reasoning is part of output. NULL means the provider did not report it.
    input_tokens: Mapped[int | None] = db.Column(db.Integer, nullable=True)
    cached_input_tokens: Mapped[int | None] = db.Column(db.Integer, nullable=True)
    output_tokens: Mapped[int | None] = db.Column(db.Integer, nullable=True)
    reasoning_tokens: Mapped[int | None] = db.Column(db.Integer, nullable=True)
    provider_cost: Mapped[Decimal | None] = db.Column(db.Numeric(18, 10), nullable=True)

    @classmethod
    def record(cls, feature: str, endpoint_id: str | None, endpoint_name: str, model: str, api_format: str, usage: Any) -> None:
        """Add a row for one provider call without committing, so callers choose the transaction.

        Calls without a usage report are still recorded, with NULL token values.
        """
        from core.service.token_usage import normalize_usage

        db.session.add(
            cls.from_dict(
                {
                    "feature": feature,
                    "llm_endpoint_id": endpoint_id,
                    "endpoint_name": endpoint_name[:100],
                    "model": model[:255],
                    **normalize_usage(usage, api_format),
                }
            )
        )
