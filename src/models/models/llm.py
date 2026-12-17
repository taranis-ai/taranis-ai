from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


type LLMAPIFormat = Literal["responses", "chat_completions", "systemone", "openai_decisions", "embeddings"]
type LLMProcessingMode = Literal["realtime", "openrouter_batch"]

OPENROUTER_DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"

type EmbeddingDimensions = Annotated[int, Field(ge=1, le=16000)]


class EmbeddingDimensionMismatch(ValueError):
    public_message = "Embedding output dimensions do not match the index or configured override. Check the model and rebuild the index."


class EndpointCheckResult(BaseModel):
    check_id: str
    healthy: bool = Field(strict=True)
    embedding_dimensions: EmbeddingDimensions | None = None
    failure_reason: Literal["embedding_dimensions_mismatch", "embedding_dimensions_unsupported"] | None = None
    # The endpoint works, but rejected the HRAG extraction reasoning effort.
    extraction_rejected: bool = Field(default=False, strict=True)


LLM_FEATURES = {
    "chat": "Chat",
    "embedding": "HRAG embeddings",
    "graph_planning": "HRAG graph planning",
    "extraction": "HRAG entity and relationship extraction",
    "extraction_verification": "HRAG relationship verification",
    "clustering": "Story clustering",
    "summarization": "Summarization and titles",
    "ner": "Named-entity recognition",
    "image2text": "Image descriptions",
    "sentiment": "Sentiment analysis",
    "classification": "Topic classification",
}


LLM_BOT_FEATURES = {
    "story_bot": "clustering",
    "summary_bot": "summarization",
    "nlp_bot": "ner",
    "image2text_bot": "image2text",
    "sentiment_analysis_bot": "sentiment",
    "cybersec_classifier_bot": "classification",
}


class LLMEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=1)
    enabled: bool = True
    model: str = ""
    dimensions: EmbeddingDimensions | None = Field(default=None, exclude_if=lambda value: value is None)
    api_format: LLMAPIFormat = "responses"
    processing_mode: LLMProcessingMode = "realtime"
    api_key: str = Field(default="", repr=False)
    timeout: int = Field(default=120, gt=0)

    @property
    def is_decisions(self) -> bool:
        return self.api_format in {"systemone", "openai_decisions"}

    @model_validator(mode="after")
    def validate_transport(self):
        if self.dimensions is not None and self.api_format != "embeddings":
            raise ValueError("Dimensions apply only to embeddings")
        if (self.is_decisions or self.api_format == "embeddings") and self.processing_mode != "realtime":
            raise ValueError("Decisions endpoints require realtime processing")
        if not self.is_decisions and urlparse(self.base_url).path.endswith(("/decisions", "/systemone")):
            raise ValueError("Select a Decisions API format for this endpoint")
        return self

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Enter an HTTP or HTTPS provider base URL without credentials")
        if (
            parsed.port == 0
            or parsed.query
            or parsed.fragment
            or parsed.path.rstrip("/").endswith(("/responses", "/chat/completions", "/batches", "/embeddings"))
        ):
            raise ValueError("Enter the provider base URL without an API endpoint, query, or fragment")
        return value.rstrip("/")


LLM_API_FORMATS: dict[LLMAPIFormat, str] = {
    "embeddings": "Embeddings",
    "responses": "Responses",
    "chat_completions": "Chat Completions",
    "systemone": "Decisions (System One / OpenRouter)",
    "openai_decisions": "Decisions (OpenAI)",
}
DECISIONS_FORMATS = {"systemone", "openai_decisions"}
DECISIONS_FEATURES = ("classification", "sentiment")


def resolve_format_base_url(base_url: str, api_format: str, override: str) -> str:
    if override:
        return override
    if base_url and api_format in DECISIONS_FORMATS and not urlparse(base_url).path.endswith(("/systemone", "/decisions")):
        return base_url + ("/systemone" if api_format == "systemone" else "/decisions")
    return base_url


class LLMAPIConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    model: str = ""
    base_url: str = ""
    dimensions: EmbeddingDimensions | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("dimensions", mode="before")
    @classmethod
    def normalize_dimensions(cls, value):
        return None if value == "" else value

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return LLMEndpoint.validate_base_url(value) if value else ""


class LLMProvider(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=1)
    enabled: bool = True
    api_formats: dict[LLMAPIFormat, LLMAPIConfig] = Field(min_length=1)
    processing_mode: LLMProcessingMode = "realtime"
    api_key: str = Field(default="", repr=False)
    timeout: int = Field(default=120, gt=0)

    @model_validator(mode="before")
    @classmethod
    def normalize_single_format(cls, data):
        if isinstance(data, dict):
            data = dict(data)
            api_format = data.pop("api_format", "responses")
            model = data.pop("model", "")
            data.setdefault("api_formats", {api_format: {"model": model}})
        return data

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        return LLMEndpoint.validate_base_url(value)

    @model_validator(mode="after")
    def validate_formats(self):
        for api_format in self.api_formats:
            self.for_format(api_format)
        if self.processing_mode == "openrouter_batch" and not self.supports("chat"):
            raise ValueError("Decisions endpoints require realtime processing")
        return self

    @staticmethod
    def feature_formats(feature: str) -> tuple[LLMAPIFormat, ...]:
        if feature == "embedding":
            return ("embeddings",)
        if feature in DECISIONS_FEATURES or feature == "extraction_verification":
            return ("systemone", "openai_decisions")
        return ("responses", "chat_completions")

    def supports(self, feature: str) -> bool:
        return bool(set(self.api_formats) & set(self.feature_formats(feature)))

    def for_feature(self, feature: str) -> dict | None:
        for api_format in self.feature_formats(feature):
            if api_format in self.api_formats:
                return self.for_format(api_format)
        return None

    def for_format(self, api_format: LLMAPIFormat) -> dict:
        config = self.api_formats[api_format]
        return LLMEndpoint(
            name=self.name,
            base_url=resolve_format_base_url(self.base_url, api_format, config.base_url),
            enabled=self.enabled,
            api_format=api_format,
            model=config.model,
            dimensions=config.dimensions,
            processing_mode="realtime" if api_format in DECISIONS_FORMATS or api_format == "embeddings" else self.processing_mode,
            api_key=self.api_key,
            timeout=self.timeout,
        ).model_dump()
