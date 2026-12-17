"""Asset placement, classification and assessment in the Tactical views."""

from typing import Literal

from pydantic import BaseModel, Field, StrictBool

from models.asset import AssetFilters, AssetGroup, ServiceSummary
from models.asset_cve import CveSeverity
from models.base import TaranisBaseModel
from models.discovery import NetworkFacts


KEY_TERRAIN_TAG = "cyber-key-terrain"


class TerrainFilters(AssetFilters):
    key_terrain: bool = False
    subnet: str = Field(default="", max_length=400)
    bridges: bool = False
    band: Literal["", "critical-high", "medium", "low-none", "unknown"] = ""
    selected: str = Field(default="", max_length=36)


class Coordinates(BaseModel):
    latitude: float = Field(ge=-90, le=90, strict=True)
    longitude: float = Field(ge=-180, le=180, strict=True)


class NetworkCapture(NetworkFacts):
    source: str
    host: str
    observed_at: str


class ServingLinkInput(BaseModel):
    public_entry: StrictBool = False


class TerrainLink(BaseModel):
    asset_id: str
    upstream_id: str
    kind: Literal["Hosting machine", "Default gateway", "Confirmed serving hop", "Confirmed public entry"]
    segment: str = ""


class TerrainAsset(TaranisBaseModel):
    id: str
    name: str
    key_terrain: bool
    selected_key_terrain: bool = False
    has_sbom: bool
    assessed: bool
    severity: CveSeverity | None = None
    cve_count: int = 0
    host: bool = False
    workload: bool = False
    parent_ids: list[str] = Field(default_factory=list)
    location: Coordinates | None = None
    synthetic_location: Coordinates | None = None
    inherited_from: str | None = None
    network_captures: list[NetworkCapture] = Field(default_factory=list)

    @property
    def shared_subnet_count(self) -> int:
        return len(
            {
                (capture.source, iface.address.network)
                for capture in self.network_captures
                for iface in capture.interfaces
                if not iface.host_local
            }
        )

    @property
    def map_location(self) -> Coordinates | None:
        return self.location or self.synthetic_location

    @property
    def location_label(self) -> str:
        if self.synthetic_location:
            return "Synthetic · Vienna"
        if self.inherited_from:
            return f"Inherited from {self.inherited_from}"
        return "Explicit location" if self.location else "Unplaced"

    @property
    def assessment_label(self) -> str:
        if self.severity:
            return f"{self.cve_count:,} {'CVE' if self.cve_count == 1 else 'CVEs'} · {self.severity.title()}"
        if self.assessed:
            return "Zero reported CVEs"
        return "SBOM has no vulnerability data" if self.has_sbom else "No assessment imported"


class TerrainOverview(BaseModel):
    assets: dict[str, TerrainAsset]
    page_ids: list[str]
    page: int
    limit: int
    total_count: int
    groups: list[AssetGroup]
    tags: list[str]
    subnets: dict[str, str] = Field(default_factory=dict)
    service_summary: ServiceSummary | None = None
    terrain_links: list[TerrainLink] = Field(default_factory=list)
    selected_path: list[TerrainLink] = Field(default_factory=list)
    path_names: dict[str, str] = Field(default_factory=dict)
    serving_choices: dict[str, str] = Field(default_factory=dict)
    published_bindings: list[str] = Field(default_factory=list)
