"""An import starts as a private preview and becomes an asset's inventory on confirmation."""

from datetime import datetime
from typing import Any

from models.sbom import SBOM_BATCH_SIZE
from sqlalchemy.orm import Mapped, deferred

from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


class AssetSbomImport(BaseModel):
    __tablename__ = "asset_sbom_import"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    asset_id: Mapped[str | None] = db.Column(
        db.String(UUID_STR_LENGTH), db.ForeignKey("asset.id", ondelete="CASCADE"), nullable=True, unique=True
    )
    user_id: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("user.id", ondelete="SET NULL"))
    organization_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("organization.id", ondelete="CASCADE"), nullable=False)
    filename: Mapped[str] = db.Column(db.String(255), nullable=False)
    sha256: Mapped[str] = db.Column(db.String(64), nullable=False, index=True)
    created: Mapped[datetime] = db.Column(db.DateTime, nullable=False, default=BaseModel.utcnow)
    confirmed: Mapped[datetime | None] = db.Column(db.DateTime)
    summary: Mapped[dict[str, Any]] = db.Column(db.JSON, nullable=False)
    # A value alone cannot distinguish a pre-existing manual CPE from one we added.
    projected_cpe_ids: Mapped[list[str]] = deferred(db.Column(db.JSON, nullable=False, default=list))

    def __init__(self, filename: str, sha256: str, user_id: str, organization_id: str, summary: dict[str, Any]):
        self.filename = filename
        self.sha256 = sha256
        self.user_id = user_id
        self.organization_id = organization_id
        self.summary = summary

    def inventory_rows(self):
        """Read a snapshot without retaining all its occurrence data in Core."""
        query = db.select(AssetSbomComponent.inventory).where(AssetSbomComponent.import_id == self.id)
        return db.session.scalars(query.execution_options(yield_per=SBOM_BATCH_SIZE))


class AssetSbomComponent(BaseModel):
    __tablename__ = "asset_sbom_component"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    import_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("asset_sbom_import.id", ondelete="CASCADE"), nullable=False)
    position: Mapped[int] = db.Column(db.Integer, nullable=False)
    inventory: Mapped[dict[str, Any]] = db.Column(db.JSON, nullable=False)
    __table_args__ = (db.UniqueConstraint("import_id", "position"),)


class AssetSbomUpload(BaseModel):
    """Private preparation state. Only the temporary Redis transfer holds the source."""

    __tablename__ = "asset_sbom_upload"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    user_id: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("user.id", ondelete="SET NULL"))
    organization_id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), db.ForeignKey("organization.id", ondelete="CASCADE"), nullable=False)
    target_asset_id: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH))
    import_id: Mapped[str | None] = db.Column(
        db.String(UUID_STR_LENGTH), db.ForeignKey("asset_sbom_import.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = db.Column(db.String(255), nullable=False)
    file_id: Mapped[str] = db.Column(db.String, nullable=False, unique=True)
    parts_digest: Mapped[str] = db.Column(db.String(64), nullable=False, index=True)
    partial_payload: Mapped[bytes | None] = deferred(db.Column(db.LargeBinary))
    status: Mapped[str] = db.Column(db.String(20), nullable=False, default="QUEUED")
    error: Mapped[str] = db.Column(db.Text, nullable=False, default="")
    components_received: Mapped[int] = db.Column(db.Integer, nullable=False, default=0)
    created: Mapped[datetime] = db.Column(db.DateTime, nullable=False, default=BaseModel.utcnow)
    updated: Mapped[datetime] = db.Column(db.DateTime, nullable=False, default=BaseModel.utcnow)

    def __init__(
        self,
        user_id: str,
        organization_id: str,
        target_asset_id: str | None,
        filename: str,
        file_id: str,
        parts_digest: str,
    ):
        self.user_id = user_id
        self.organization_id = organization_id
        self.target_asset_id = target_asset_id
        self.filename = filename
        self.file_id = file_id
        self.parts_digest = parts_digest
