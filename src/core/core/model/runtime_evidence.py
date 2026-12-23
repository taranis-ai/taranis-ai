from datetime import datetime

from sqlalchemy import UniqueConstraint
from sqlalchemy.orm import Mapped, relationship

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


class DiscoveryAsset(BaseModel):
    """Confirmed inventory identities survive both runtime reports and inventory replacement."""

    __tablename__ = "discovery_asset"
    __table_args__ = (UniqueConstraint("organization_id", "source", "asset_id"),)

    organization_id: Mapped[str] = db.Column(db.ForeignKey("organization.id", ondelete="CASCADE"), primary_key=True)
    source: Mapped[str] = db.Column(db.String(100), primary_key=True)
    key: Mapped[str] = db.Column(db.String(255), primary_key=True)
    asset_id: Mapped[str] = db.Column(db.ForeignKey("asset.id", ondelete="CASCADE"), nullable=False, index=True)


class RuntimeReport(BaseModel):
    __tablename__ = "runtime_report"
    __table_args__ = (UniqueConstraint("organization_id", "source", "digest"),)

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    organization_id: Mapped[str] = db.Column(db.ForeignKey("organization.id", ondelete="CASCADE"), nullable=False)
    source: Mapped[str] = db.Column(db.String(100), nullable=False)
    inventory_id: Mapped[str] = db.Column(db.String(255), nullable=False)
    digest: Mapped[str] = db.Column(db.String(64), nullable=False)
    status: Mapped[str] = db.Column(db.String(16), nullable=False)
    collected_at: Mapped[datetime] = db.Column(db.DateTime, nullable=False)
    imported_at: Mapped[datetime] = db.Column(db.DateTime, default=BaseModel.utcnow, nullable=False)


class RuntimeObservation(BaseModel):
    __tablename__ = "runtime_observation"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    report_id: Mapped[str] = db.Column(db.ForeignKey("runtime_report.id", ondelete="CASCADE"), nullable=False, index=True)
    report: Mapped[RuntimeReport] = relationship("RuntimeReport")
    asset_id: Mapped[str] = db.Column(db.ForeignKey("asset.id", ondelete="CASCADE"), nullable=False, index=True)
    peer_asset_id: Mapped[str | None] = db.Column(db.ForeignKey("asset.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = db.Column(db.String(32), nullable=False)
    identity: Mapped[str] = db.Column(db.String(64), nullable=False)
    observed_at: Mapped[datetime] = db.Column(db.DateTime, nullable=False)
    evidence: Mapped[dict] = db.Column(db.JSON, nullable=False)
