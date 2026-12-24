from datetime import UTC, datetime
from typing import Any

from models.cti import CTIEnrichment, normalize_ioc_type, normalize_ioc_value
from sqlalchemy import UniqueConstraint
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Mapped

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


class IOC(BaseModel):
    __tablename__ = "ioc"
    __table_args__ = (UniqueConstraint("value", name="uq_ioc_value"),)

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    ioc_type: Mapped[str] = db.Column(db.String(32), nullable=False)
    value: Mapped[str] = db.Column(db.String(2048), nullable=False)
    status: Mapped[str | None] = db.Column(db.String(64), nullable=True)
    analyzers: Mapped[list[dict[str, Any]]] = db.Column(db.JSON, nullable=False, default=list)
    errors: Mapped[list[dict[str, Any]]] = db.Column(db.JSON, nullable=False, default=list)
    submitted_at: Mapped[datetime | None] = db.Column(db.DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = db.Column(db.DateTime, nullable=True)
    updated_at: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow, onupdate=BaseModel.utcnow, nullable=False)

    @classmethod
    def get_by_value(cls, value: str) -> "IOC | None":
        normalized = str(value or "").strip()
        if not normalized:
            return None
        return cls.get_first(db.select(cls).where(cls.value == normalized))

    @classmethod
    def get_by_ioc(cls, raw_type: str, raw_value: str) -> "IOC | None":
        if not (ioc_type := normalize_ioc_type(raw_type)):
            return None
        value = normalize_ioc_value(raw_value, ioc_type)
        if not value:
            return None
        return cls.get_by_value(value)

    @classmethod
    def get_for_iocs(cls, iocs: set[tuple[str, str]]) -> dict[str, "IOC"]:
        if not iocs:
            return {}
        values = {normalize_ioc_value(value, ioc_type) for raw_type, value in iocs if (ioc_type := normalize_ioc_type(raw_type)) and value}
        if not values:
            return {}
        rows = db.session.execute(db.select(cls).where(cls.value.in_(sorted(values)))).scalars()
        return {row.value: row for row in rows}

    @classmethod
    def upsert_many(cls, enrichments: list[dict[str, Any]], commit: bool = True) -> None:
        normalized: dict[str, tuple[str, dict[str, Any]]] = {}
        for payload in enrichments:
            if not (ioc_type := normalize_ioc_type(payload.get("ioc_type"))):
                continue
            value = normalize_ioc_value(str(payload.get("value") or ""), ioc_type)
            if value:
                normalized[value] = (ioc_type, payload)
        if not normalized:
            return

        for value, (ioc_type, payload) in sorted(normalized.items()):
            fields = {
                "ioc_type": ioc_type,
                "status": str(payload.get("status") or ""),
                "analyzers": cls._dict_list(payload.get("analyzers")) or [],
                "errors": cls._dict_list(payload.get("errors")) or [],
                "submitted_at": cls._parse_datetime(payload.get("submitted_at")),
                "completed_at": cls._parse_datetime(payload.get("completed_at")),
                "updated_at": cls.utcnow(),
            }
            stmt = cls.insert_statement().values(value=value, **fields)
            updates = {
                **fields,
                "status": fields["status"] or cls.status,
                "submitted_at": fields["submitted_at"] or cls.submitted_at,
                "completed_at": fields["completed_at"] or cls.completed_at,
            }
            db.session.execute(stmt.on_conflict_do_update(index_elements=[cls.value], set_=updates))
        if commit:
            db.session.commit()

    @classmethod
    def insert_statement(cls):
        return pg_insert(cls) if db.engine.dialect.name == "postgresql" else sqlite_insert(cls)

    def to_cti_model(self) -> CTIEnrichment:
        if not (ioc_type := normalize_ioc_type(self.ioc_type)):
            raise ValueError(f"Invalid IOC type: {self.ioc_type}")
        return CTIEnrichment(
            ioc_type=ioc_type,
            value=self.value,
            status=self.status,
            analyzers=self.analyzers or [],
            errors=self.errors or [],
            submitted_at=self.submitted_at,
            completed_at=self.completed_at,
            updated_at=self.updated_at,
        )

    @staticmethod
    def _dict_list(value: Any) -> list[dict[str, Any]] | None:
        if not isinstance(value, list):
            return None
        return [item for item in value if isinstance(item, dict)]

    @staticmethod
    def _parse_datetime(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value.replace(tzinfo=None) if value.tzinfo else value
        if isinstance(value, str) and value:
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError:
                return None
            return parsed.astimezone(UTC).replace(tzinfo=None) if parsed.tzinfo else parsed
        return None
