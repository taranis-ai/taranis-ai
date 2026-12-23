"""Asset SBOM preview and inventory contracts shared by Core and the frontend."""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StrictBool, StringConstraints, field_validator

from models.asset import AssetGroup, normalize_asset_tags
from models.asset_intelligence import TriggerSuggestion
from models.base import TaranisBaseModel
from models.file_transfer import UploadSize


MAX_COMPONENTS = 100_000
SBOM_BATCH_SIZE = 100
SBOM_PAGE_SIZE = 50
SBOM_MAX_BYTES = 250 * 1024 * 1024


class SbomUploadRequest(UploadSize):
    filename: str = Field(min_length=1, max_length=255)


class SbomOccurrence(BaseModel):
    reference: str
    occurrence_reference: str = ""
    locations: list[str] = Field(default_factory=list)


class SbomComponent(BaseModel):
    id: str = ""
    name: str
    version: str = ""
    type: str
    group: str = ""
    purl: str = ""
    suppliers: list[str] = Field(default_factory=list)
    cpes: list[str] = Field(default_factory=list)
    invalid_cpes: list[str] = Field(default_factory=list)
    occurrences: list[SbomOccurrence] = Field(default_factory=list)


class SbomSummary(BaseModel):
    spec_version: str
    serial_number: str = ""
    document_version: int
    generated_at: str = ""
    suggested_name: str = ""
    source_name: str = ""
    software_records: int
    excluded_files: int
    component_count: int = Field(ge=1, le=MAX_COMPONENTS)
    components_with_cpes: int = Field(ge=1)
    invalid_cpe_count: int
    description: str = ""
    tools: dict | list = Field(default_factory=dict)
    external_references: list[dict[str, Any]] = Field(default_factory=list)


class ParsedSbom(BaseModel):
    summary: SbomSummary
    components: list[SbomComponent]


class SbomPreparation(BaseModel):
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    summary: SbomSummary


class SbomComponentBatch(BaseModel):
    offset: int = Field(ge=0)
    items: list[SbomComponent] = Field(min_length=1, max_length=SBOM_BATCH_SIZE)


class SbomUploadStatus(TaranisBaseModel):
    _core_endpoint = "/assets/sbom-uploads"

    id: str
    filename: str
    status: Literal["QUEUED", "PROCESSING", "READY", "FAILED"]
    error: str = ""
    import_id: str | None = None
    target_asset_id: str | None = None
    components_received: int = 0


class SbomComparison(BaseModel):
    asset_id: str
    asset_name: str
    expected_sha256: str | None
    components_added: int
    components_removed: int


class InventoryComponent(SbomComponent):
    suggestions: list[TriggerSuggestion] = Field(default_factory=list)


class SbomInventory(TaranisBaseModel):
    _core_endpoint = "/assets"

    id: str
    asset_id: str | None = None
    filename: str
    sha256: str
    imported_at: str
    summary: SbomSummary
    components: list[InventoryComponent]
    page: int
    pages: int
    comparison: SbomComparison | None = None
    groups: list[AssetGroup] = Field(default_factory=list)


class SbomCreateAsset(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    asset_group_id: str = Field(min_length=1)
    description: str = Field(default="", max_length=10000)
    tags: list[str] = Field(default_factory=list)
    enable_software_matching: StrictBool = True

    _normalize_tags = field_validator("tags")(normalize_asset_tags)


class SbomReplaceAsset(BaseModel):
    import_id: str = Field(min_length=1)
    expected_sha256: str | None
    enable_software_matching: StrictBool = True


def component_identity(inventory: dict) -> tuple:
    """Identify an installed version consistently during parsing and replacement."""
    if inventory.get("purl"):
        return inventory["type"], inventory["purl"], inventory["version"]
    return (
        inventory["type"],
        inventory.get("group", ""),
        inventory["name"],
        inventory["version"],
        tuple(inventory.get("suppliers", [])),
        tuple(inventory["cpes"]),
        tuple(inventory.get("invalid_cpes", [])),
    )
