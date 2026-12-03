"""Asset placement, classification and assessment in the Tactical views."""

from pydantic import BaseModel, Field

from models.asset import AssetFilters, AssetGroup, ServiceSummary
from models.asset_cve import CveSeverity
from models.base import TaranisBaseModel


KEY_TERRAIN_TAG = "cyber-key-terrain"


class TerrainFilters(AssetFilters):
    key_terrain: bool = False
    selected: str = Field(default="", max_length=36)


class Coordinates(BaseModel):
    latitude: float = Field(ge=-90, le=90, strict=True)
    longitude: float = Field(ge=-180, le=180, strict=True)


class TerrainAsset(TaranisBaseModel):
    id: str
    name: str
    key_terrain: bool
    has_sbom: bool
    assessed: bool
    severity: CveSeverity | None = None
    host: bool = False
    workload: bool = False
    parent_ids: list[str] = Field(default_factory=list)
    location: Coordinates | None = None
    inherited_from: str | None = None

    @property
    def assessment_label(self) -> str:
        if self.severity:
            return f"CVE severity: {self.severity.title()}"
        return "Zero reported CVEs" if self.assessed else "Assessment unavailable"


class TerrainOverview(BaseModel):
    assets: dict[str, TerrainAsset]
    page_ids: list[str]
    page: int
    limit: int
    total_count: int
    groups: list[AssetGroup]
    tags: list[str]
    service_summary: ServiceSummary | None = None
