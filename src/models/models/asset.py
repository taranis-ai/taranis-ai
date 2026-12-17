from pydantic import BaseModel, Field, field_validator

from models.base import TaranisBaseModel
from models.cti import CanonicalIOCType


def normalize_asset_tags(values: list[str]) -> list[str]:
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError("Asset tags must be a list of strings")
    return sorted({value.strip().lower() for value in values if value.strip()})


class AssetObservable(TaranisBaseModel):
    id: str | None = None
    ioc_type: CanonicalIOCType
    value: str


class Asset(TaranisBaseModel):
    _core_endpoint = "/assets"
    _model_name = "asset"
    _pretty_name = "Assets"

    id: str | None = None
    name: str | None = ""
    description: str | None = ""
    serial: str | None = ""
    asset_group_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    asset_cpes: list[str] = Field(default_factory=list)
    asset_observables: list[AssetObservable] = Field(default_factory=list)
    vulnerabilities: list[str] = Field(default_factory=list)
    vulnerabilities_count: int | None = None


class AssetGroup(TaranisBaseModel):
    _core_endpoint = "/asset-groups"
    _model_name = "asset_group"
    _pretty_name = "Asset groups"

    id: str
    name: str


class AssetPagination(BaseModel):
    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)

    def current_page(self, total: int) -> int:
        return min(self.page, max(1, (total + self.limit - 1) // self.limit))


class AssetFilters(AssetPagination):
    search: str = Field(default="", max_length=200)
    group: str = ""
    tag: str = Field(default="", max_length=200)

    @field_validator("search", "tag")
    @classmethod
    def trim_filter(cls, value: str) -> str:
        return value.strip()


class ServiceSummary(TaranisBaseModel):
    services: list[str] = Field(default_factory=list)
    service_count: int = 0


class TacticalAsset(ServiceSummary):
    id: str
    name: str
    host: str | None
    scope: str | None
    source: str | None
    cve_counts: dict[str, int] = Field(default_factory=dict)
    has_sbom: bool


class TacticalOverview(BaseModel):
    items: list[TacticalAsset]
    total_count: int
    page: int
    limit: int
