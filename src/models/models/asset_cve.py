"""Asset-owned CVEs and severity summaries, independent of article matching."""

from typing import Literal, get_args

from pydantic import BaseModel, Field

from models.asset import AssetFilters, AssetGroup
from models.base import TaranisBaseModel


CveSeverity = Literal["critical", "high", "medium", "low", "none", "unknown"]
COMPONENT_CVE_PREVIEW_SIZE = 3
CVE_SEVERITIES = get_args(CveSeverity)


class AssetCveFilters(AssetFilters):
    component_id: str = Field(default="", max_length=36)
    severity: Literal["", "critical", "high", "medium", "low", "none", "unknown"] = ""


class AssetCve(TaranisBaseModel):
    cve_id: str
    severity: CveSeverity = "unknown"
    score: float | None = None
    imported: bool = False
    manual: bool = False
    sources: list[str] = Field(default_factory=list)


class AssetCveSummary(TaranisBaseModel):
    id: str
    name: str
    group_name: str
    tags: list[str]
    counts: dict[CveSeverity, int] = Field(default_factory=lambda: dict.fromkeys(CVE_SEVERITIES, 0))
    total: int = 0


class AssetCveOverview(BaseModel):
    items: list[AssetCveSummary]
    total_count: int
    page: int
    limit: int
    groups: list[AssetGroup]
    tags: list[str]


class AssetCveList(BaseModel):
    component_name: str | None = None
    asset_id: str
    asset_name: str
    items: list[AssetCve]
    total_count: int
    page: int
    limit: int
