"""Authoritative worker parameter contracts and boundary serialization."""

import json
from dataclasses import dataclass
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlparse
from uuid import UUID

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from models.types import WORKER_CATEGORY, WORKER_TYPES, TLPLevel


def _empty_to_none(value: Any) -> Any:
    return None if value == "" else value


def _validate_publisher_network_timeout(value: int, info: ValidationInfo) -> int:
    job_timeout = (info.context or {}).get("rq_job_timeout")
    if job_timeout is not None and job_timeout > 0:
        maximum = job_timeout / 2
        if value > maximum:
            raise ValueError(
                f"Network timeout must not exceed {maximum:g} seconds with the current RQ job timeout of {job_timeout:g} seconds. "
                f"To use {value} seconds, set RQ_DEFAULT_JOB_TIMEOUT to at least {value * 2} seconds."
            )
    return value


def _json_object(value: Any) -> Any:
    if isinstance(value, str):
        if not value.strip():
            return {}
        return json.loads(value)
    return value


def _string_list(value: Any) -> Any:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


InheritedTLP = Annotated[TLPLevel | None, BeforeValidator(_empty_to_none)]
PublisherNetworkTimeoutSeconds = Annotated[int, AfterValidator(_validate_publisher_network_timeout)]
OptionalPositiveInt = Annotated[Annotated[int, Field(gt=0)] | None, BeforeValidator(_empty_to_none)]
JsonObject = Annotated[dict[str, Any], BeforeValidator(_json_object)]
StringList = Annotated[list[str], BeforeValidator(_string_list)]
Cron = Annotated[
    str,
    Field(
        pattern=r"^(?:\s*$|\s*(\S+\s+){4}\S+\s*)$",
        json_schema_extra={"widget": "cron"},
    ),
]


class WorkerParameters(BaseModel):
    """Base for configured worker parameters.

    Validated native values are preserved across persistence, APIs, and worker execution.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class WebCollectorParameters(WorkerParameters):
    COLLECT_IMAGES: bool = Field(
        False, title="Collect images (experimental)", description="Download and retain images attached to collected news items."
    )
    USER_AGENT: str = Field("", title="User agent", description="HTTP User-Agent header sent by the collector.")
    PROXY_SERVER: str = Field("", title="Proxy server", description="Optional proxy URL used for requests.")
    USE_GLOBAL_PROXY: bool = Field(False, title="Use global proxy", description="Use the globally configured proxy.")
    ADDITIONAL_HEADERS: JsonObject = Field(
        default_factory=dict,
        title="Additional headers",
        description="Additional HTTP headers as a JSON object.",
        json_schema_extra={"widget": "textarea"},
    )
    TLP_LEVEL: InheritedTLP = Field(None, title="TLP level", description="Source classification. Leave unset to inherit the global TLP.")
    REFRESH_INTERVAL: Cron = Field("", title="Refresh interval", description="Five-field cron schedule for collection.")
    DIGEST_SPLITTING: bool = Field(False, title="Digest splitting", description="Split digest-style pages into individual items.")
    DIGEST_SPLITTING_LIMIT: int = Field(30, gt=0, title="Digest splitting limit", description="Maximum number of digest entries to split.")
    BROWSER_MODE: bool = Field(False, title="Browser mode", description="Render the page in a browser before extraction.")


class RSSCollectorParameters(WebCollectorParameters):
    FEED_URL: str = Field(min_length=1, title="Feed URL", description="URL of the RSS or Atom feed.")
    CONTENT_LOCATION: str = Field("", title="Content location", description="Optional selector identifying the content location.")
    USE_FEED_CONTENT: bool = Field(
        False, title="Use feed content", description="Use content embedded in the feed instead of fetching the linked page."
    )
    XPATH: str = Field("", title="XPath", description="Optional XPath expression selecting article content.")


class MastodonCollectorParameters(WorkerParameters):
    COLLECT_IMAGES: bool = Field(
        False, title="Collect images (experimental)", description="Download and retain images attached to collected news items."
    )
    INSTANCE_URL: str = Field(
        min_length=1,
        pattern=r"^https?://[^\s/@?#]+/?$",
        title="Instance URL",
        description="Base URL of the Mastodon instance used for API requests.",
    )
    TIMELINE: Literal["hashtag", "home", "account"] = Field(
        title="Timeline",
        description="Mastodon timeline to collect: hashtag, the token owner's home timeline, or a public account.",
    )
    COLLECTION_MODE: Literal["complete", "latest"] = Field(
        "complete",
        title="Collection mode",
        description="Complete collects every status since the cursor; latest keeps only the newest page and warns when older statuses are skipped.",
    )
    HASHTAG: str = Field("", title="Hashtag", description="Hashtag to collect in hashtag mode, with or without a leading #.")
    ACCOUNT: str = Field("", title="Account", description="Account handle to collect in account mode, such as user@example.social.")
    ACCESS_TOKEN: SecretStr = Field(
        SecretStr(""),
        title="Access token",
        description="Read-only Mastodon token; required for home and account timelines and optional for hashtags.",
    )
    USER_AGENT: str = Field("TaranisAI/1.0", title="User agent", description="HTTP User-Agent header sent to Mastodon.")
    PROXY_SERVER: str = Field("", title="Proxy server", description="Optional proxy URL used for Mastodon API requests.")
    USE_GLOBAL_PROXY: bool = Field(False, title="Use global proxy", description="Use the globally configured collector proxy.")
    TLP_LEVEL: InheritedTLP = Field(None, title="TLP level", description="Source classification. Leave unset to inherit the global TLP.")
    REFRESH_INTERVAL: Cron = Field("", title="Refresh interval", description="Five-field cron schedule for collection.")

    @field_validator("INSTANCE_URL")
    @classmethod
    def validate_instance_url(cls, value: str) -> str:
        parsed = urlparse(value)
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("INSTANCE_URL must contain a valid port") from exc
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("INSTANCE_URL must be an HTTP(S) instance origin without credentials, a path, query, or fragment")
        return value.rstrip("/")

    @field_validator("HASHTAG")
    @classmethod
    def validate_hashtag(cls, value: str) -> str:
        hashtag = value.removeprefix("#")
        if value and (not hashtag or not all(character.isalnum() or character == "_" for character in hashtag)):
            raise ValueError("HASHTAG may contain only letters, numbers, and underscores, with an optional leading #")
        return value

    @field_validator("ACCOUNT")
    @classmethod
    def validate_account(cls, value: str) -> str:
        if any(character.isspace() for character in value) or "/" in value:
            raise ValueError("ACCOUNT cannot contain whitespace or slashes")
        return value

    @model_validator(mode="after")
    def validate_timeline_configuration(self) -> "MastodonCollectorParameters":
        access_token = self.ACCESS_TOKEN.get_secret_value().strip()
        if access_token and urlparse(self.INSTANCE_URL).scheme != "https":
            raise ValueError("INSTANCE_URL must use HTTPS when ACCESS_TOKEN is configured")
        if self.TIMELINE == "hashtag" and not self.HASHTAG.lstrip("#").strip():
            raise ValueError("HASHTAG is required for hashtag timelines")
        if self.TIMELINE == "account" and not self.ACCOUNT.lstrip("@").strip():
            raise ValueError("ACCOUNT is required for account timelines")
        if self.TIMELINE in {"home", "account"} and not access_token:
            raise ValueError("ACCESS_TOKEN is required for home and account timelines")
        return self


class SimpleWebCollectorParameters(WebCollectorParameters):
    WEB_URL: str = Field(min_length=1, title="Web URL", description="URL of the web page to collect.")
    XPATH: str = Field("", title="XPath", description="Optional XPath expression selecting article content.")


class PPNCollectorParameters(WorkerParameters):
    PATH: str = Field(min_length=1, title="Path", description="Path to the PPN dataset.")
    TLP_LEVEL: InheritedTLP = Field(None, title="TLP level", description="Source classification. Leave unset to inherit the global TLP.")
    REFRESH_INTERVAL: Cron = Field("", title="Refresh interval", description="Five-field cron schedule for collection.")
    DIGEST_SPLITTING: bool = Field(False, title="Digest splitting", description="Split digest-style records into individual items.")


class ManualCollectorParameters(WorkerParameters):
    TLP_LEVEL: InheritedTLP = Field(None, title="TLP level", description="Source classification. Leave unset to inherit the global TLP.")


class RTCollectorParameters(WorkerParameters):
    BASE_URL: str = Field(min_length=1, title="Base URL", description="Request Tracker base URL.")
    USER_AGENT: str = Field("", title="User agent", description="HTTP User-Agent header sent by the collector.")
    PROXY_SERVER: str = Field("", title="Proxy server", description="Optional proxy URL used for requests.")
    USE_GLOBAL_PROXY: bool = Field(False, title="Use global proxy", description="Use the globally configured proxy.")
    ADDITIONAL_HEADERS: JsonObject = Field(
        default_factory=dict,
        title="Additional headers",
        description="Additional HTTP headers as a JSON object.",
        json_schema_extra={"widget": "textarea"},
    )
    RT_TOKEN: SecretStr = Field(min_length=1, title="RT token", description="Authentication token for Request Tracker.")
    SEARCH_QUERY: str = Field("", title="Search query", description="Request Tracker search query.")
    FIELDS_TO_INCLUDE: StringList = Field(
        default_factory=list, title="Fields to include", description="Comma-separated Request Tracker fields to include."
    )
    TLP_LEVEL: InheritedTLP = Field(None, title="TLP level", description="Source classification. Leave unset to inherit the global TLP.")
    REFRESH_INTERVAL: Cron = Field("", title="Refresh interval", description="Five-field cron schedule for collection.")


class MISPBaseParameters(WorkerParameters):
    URL: str = Field(min_length=1, title="URL", description="MISP server URL.")
    API_KEY: SecretStr = Field(min_length=1, title="API key", description="MISP API key.")
    ORGANISATION_ID: str = Field(min_length=1, title="Organisation ID", description="MISP organisation identifier.")
    SSL_CHECK: bool = Field(False, title="SSL check", description="Verify the MISP server TLS certificate.")
    REQUEST_TIMEOUT: OptionalPositiveInt = Field(None, title="Request timeout", description="Request timeout in seconds.")
    USER_AGENT: str = Field("", title="User agent", description="HTTP User-Agent header sent to MISP.")
    PROXY_SERVER: str = Field("", title="Proxy server", description="Optional proxy URL used for requests.")
    USE_GLOBAL_PROXY: bool = Field(False, title="Use global proxy", description="Use the globally configured proxy.")
    ADDITIONAL_HEADERS: JsonObject = Field(
        default_factory=dict,
        title="Additional headers",
        description="Additional HTTP headers as a JSON object.",
        json_schema_extra={"widget": "textarea"},
    )
    REFRESH_INTERVAL: Cron = Field("", title="Refresh interval", description="Five-field cron schedule.")
    SHARING_GROUP_ID: OptionalPositiveInt = Field(None, title="Sharing group ID", description="Optional MISP sharing-group identifier.")


class MISPCollectorParameters(MISPBaseParameters):
    DAYS_WITHOUT_CHANGE: OptionalPositiveInt = Field(
        None, title="Days without change", description="Ignore events unchanged for more than this many days."
    )


class MISPConnectorParameters(MISPBaseParameters):
    REQUEST_TIMEOUT: OptionalPositiveInt = Field(5, title="Request timeout", description="Request timeout in seconds.")
    DISTRIBUTION: Annotated[Literal["0", "1", "2", "3", "4"] | None, BeforeValidator(_empty_to_none)] = Field(
        None, title="Distribution", description="MISP distribution level."
    )


class TaranisConnectorParameters(WorkerParameters):
    MODE: Literal["off", "provider", "subscriber"] = Field(title="Mode", description="Publish a group, subscribe to a provider, or pause.")
    GENERATION: UUID | None = Field(None, title="Generation", description="Current settings revision, required for edits.")
    SOURCE_GROUP_ID: Annotated[UUID | None, BeforeValidator(_empty_to_none)] = Field(
        None, title="Publishing OSINT source group", description="Only stories from this group are shared."
    )
    PROVIDER_URL: str = Field("", title="Provider base URL", description="HTTP or HTTPS base URL including any deployment path.")
    TOKEN: SecretStr | None = Field(None, title="Subscriber credential", description="Leave blank to keep the stored credential.")
    LOOKBACK_DAYS: Annotated[int | None, BeforeValidator(_empty_to_none)] = Field(
        None, ge=0, le=365000, title="Initial history in days", description="Leave blank for all eligible history."
    )
    INTERVAL_MINUTES: int = Field(5, ge=1, le=525600, title="Sync interval in minutes", description="Time between scheduled pulls.")

    @model_validator(mode="after")
    def validate_destination(self) -> Self:
        if not self.PROVIDER_URL and self.MODE != "subscriber":
            return self
        url = AnyHttpUrl(self.PROVIDER_URL)
        if url.username or url.password or url.query is not None or url.fragment is not None:
            raise ValueError("Enter an HTTP or HTTPS base URL without credentials, query or fragment")
        self.PROVIDER_URL = str(url).rstrip("/")
        return self


class BotParameters(WorkerParameters):
    ITEM_FILTER: str = Field("", title="Item filter", description="Filter selecting items processed by the bot.")
    EXECUTION_TIMEOUT: OptionalPositiveInt = Field(
        None,
        title="Execution timeout",
        description="Execution budget in seconds. Blank uses the global job timeout. Pipelines combine their bots' budgets with 20% headroom.",
    )
    RUN_AFTER_COLLECTOR: bool = Field(False, title="Run after collector", description="Run automatically after collection.")
    RUN_AFTER_BOTS: StringList = Field(default_factory=list, title="Run after bots", description="Bot identifiers that must finish first.")
    REFRESH_INTERVAL: Cron = Field("", title="Refresh interval", description="Five-field cron schedule for periodic execution.")


class AnalystBotParameters(BotParameters):
    REGULAR_EXPRESSION: str = Field("", title="Regular expression", description="Regular expression used to extract an attribute.")
    ATTRIBUTE_NAME: str = Field("", title="Attribute name", description="Name assigned to the extracted attribute.")


class GroupingBotParameters(BotParameters):
    REGULAR_EXPRESSION: str = Field("", title="Regular expression", description="Regular expression used to group related items.")


class IOCBotParameters(BotParameters):
    pass


class IntelOwlBotParameters(BotParameters):
    INTEL_OWL_URL: str = Field(min_length=1, title="IntelOwl URL", description="IntelOwl service URL.")
    INTEL_OWL_API_KEY: SecretStr = Field(min_length=1, title="IntelOwl API key", description="IntelOwl API key.")
    INTEL_OWL_TLS_VERIFY: bool = Field(True, title="Verify TLS", description="Verify the IntelOwl TLS certificate.")
    MAX_TLP: TLPLevel = Field(
        TLPLevel.CLEAR, title="Maximum indicator TLP", description="Highest source classification this bot may send to IntelOwl."
    )
    INTEL_OWL_TLP: Literal["CLEAR", "GREEN", "AMBER", "RED"] = Field(
        "CLEAR", title="IntelOwl TLP", description="Minimum TLP level submitted to IntelOwl."
    )
    INTEL_OWL_POLL_TIMEOUT_SECONDS: int = Field(1800, gt=0, title="Poll timeout", description="Maximum IntelOwl polling duration in seconds.")


class TaggingBotParameters(BotParameters):
    REGULAR_EXPRESSION: str = Field(
        min_length=1,
        title="Regular expression",
        description="Regular expression used to extract tags from news-item content.",
    )


class SharedLLMBotParameters(BotParameters):
    LLM_ENDPOINT: str = Field("", title="LLM endpoint", description="Use a configured endpoint or inherit the shared assignment.")
    REQUESTS_TIMEOUT: OptionalPositiveInt = Field(
        None,
        title="Requests timeout",
        description="Network timeout in seconds for each LLM request. Blank uses the endpoint timeout. Execution timeout controls the job budget separately.",
    )


def _media_miner_base_url(value: str) -> str:
    if not value:
        return ""
    if not value.lower().startswith(("https://", "http://")) or "\\" in value:
        raise ValueError("Enter an absolute HTTP or HTTPS Media Miner base URL")
    url = AnyHttpUrl(value)
    if url.username is not None or url.password is not None or url.query is not None or url.fragment is not None:
        raise ValueError("Enter the Media Miner base URL without credentials, a query, or a fragment")
    return str(url).rstrip("/")


class Image2TextBotParameters(SharedLLMBotParameters):
    MAX_TLP: TLPLevel = Field(
        TLPLevel.GREEN, title="Maximum image TLP", description="Highest story classification this bot may send to its captioning provider."
    )
    CAPTIONING_API: Literal["llm_bot", "media_miner"] = Field(
        "llm_bot", title="Captioning API", description="Service that receives stored images and generates their descriptions."
    )
    MEDIA_MINER_URL: Annotated[str, AfterValidator(_media_miner_base_url)] = Field(
        "", title="Media Miner base URL", description="Base URL of the Media Miner service. Use HTTPS across untrusted networks."
    )
    USERNAME: str = Field("", title="Media Miner username", description="Media Miner account used to submit images.")
    PASSWORD: SecretStr = Field(SecretStr(""), title="Media Miner password", description="Password for the Media Miner account.")

    @model_validator(mode="after")
    def validate_media_configuration(self):
        if self.CAPTIONING_API == "media_miner" and not (self.MEDIA_MINER_URL and self.USERNAME.strip() and self.PASSWORD.get_secret_value()):
            raise ValueError("Enter a Media Miner base URL, username, and password")
        return self


class NLPBotParameters(SharedLLMBotParameters):
    pass


class StoryBotParameters(SharedLLMBotParameters):
    ITEM_FILTER: str = Field("range=week", title="Item filter", description="Filter selecting items processed by the bot.")


class SummaryBotParameters(SharedLLMBotParameters):
    pass


class WordlistBotParameters(BotParameters):
    TAGGING_WORDLISTS: StringList = Field(
        default_factory=list,
        title="Tagging word lists",
        description="Word-list identifiers used for tagging.",
        json_schema_extra={"widget": "word-list-table"},
    )
    IGNORECASE: bool = Field(True, title="Ignore case", description="Match word-list entries without case sensitivity.")
    OVERRIDE_EXISTING_TAGS: bool = Field(
        True,
        title="Override existing tags",
        description="Replace the category of tags that already exist on an item.",
    )


class SentimentAnalysisBotParameters(SharedLLMBotParameters):
    RUN_AFTER_COLLECTOR: bool = Field(True, title="Run after collector", description="Run automatically after collection.")


class CybersecClassifierBotParameters(SharedLLMBotParameters):
    # Accept saved binary-classifier settings; topic classification always selects the highest score.
    CLASSIFICATION_THRESHOLD: SkipJsonSchema[float] = Field(0.65, ge=0, le=1)


class TemplatePresenterParameters(WorkerParameters):
    TEMPLATE_PATH: str = Field(
        min_length=1, title="Template", description="Template used to render the product.", json_schema_extra={"widget": "template-selector"}
    )


class PandocPresenterParameters(TemplatePresenterParameters):
    CONVERT_FROM: Literal["html", "md"] = Field(title="Convert from", description="Input format passed to Pandoc.")
    CONVERT_TO: Literal["docx", "odt"] = Field(title="Convert to", description="Output format produced by Pandoc.")


class PDFPresenterParameters(TemplatePresenterParameters):
    pass


class HTMLPresenterParameters(TemplatePresenterParameters):
    pass


class TextPresenterParameters(TemplatePresenterParameters):
    pass


class JSONPresenterParameters(TemplatePresenterParameters):
    pass


class STIXPresenterParameters(WorkerParameters):
    pass


class TaranisPublisherParameters(WorkerParameters):
    pass


class FTPPublisherParameters(WorkerParameters):
    FTP_URL: str = Field(min_length=1, title="FTP URL", description="Destination FTP URL.")
    NETWORK_TIMEOUT: PublisherNetworkTimeoutSeconds = Field(
        30,
        gt=0,
        validate_default=True,
        title="Network timeout",
        description="Network inactivity timeout in seconds. Defaults to 30 seconds.",
    )


class SFTPPublisherParameters(WorkerParameters):
    SFTP_URL: str = Field(min_length=1, title="SFTP URL", description="Destination SFTP URL.")
    NETWORK_TIMEOUT: PublisherNetworkTimeoutSeconds = Field(
        30,
        gt=0,
        validate_default=True,
        title="Network timeout",
        description="Network inactivity timeout in seconds. Defaults to 30 seconds.",
    )
    HOST_KEY: str = Field(
        "",
        max_length=16384,
        title="Server host public key",
        description="Upload or paste the server's OpenSSH public key (key-type base64-key), verified with its administrator.",
        json_schema_extra={"widget": "public-key"},
    )
    ACCEPT_ANY_HOST_KEY: bool = Field(
        False,
        title="Accept any server host key (insecure)",
        description="Disable server identity verification, ignoring the supplied host key. Allows man-in-the-middle attacks.",
    )
    PRIVATE_KEY: SecretStr = Field(
        SecretStr(""), title="Private key", description="Optional SSH private key.", json_schema_extra={"widget": "textarea"}
    )

    @model_validator(mode="after")
    def require_host_trust(self):
        if not self.HOST_KEY.strip() and not self.ACCEPT_ANY_HOST_KEY:
            raise ValueError("Provide a server host public key or explicitly enable accepting any server host key.")
        return self


class S3PublisherParameters(WorkerParameters):
    S3_ENDPOINT: str = Field(min_length=1, title="S3 endpoint", description="S3-compatible service endpoint.")
    S3_ACCESS_KEY: SecretStr = Field(min_length=1, title="S3 access key", description="S3 access key.")
    S3_SECRET_KEY: SecretStr = Field(min_length=1, title="S3 secret key", description="S3 secret key.")
    S3_BUCKET_NAME: str = Field(min_length=1, title="S3 bucket name", description="Destination bucket name.")
    S3_SESSION_TOKEN: SecretStr = Field(SecretStr(""), title="S3 session token", description="Optional temporary session token.")
    S3_REGION: str = Field("", title="S3 region", description="Optional S3 region.")
    S3_SECURE: bool = Field(True, title="Secure connection", description="Use TLS for the S3 connection.")
    S3_CERT_CHECK: bool = Field(True, title="Certificate check", description="Verify the S3 TLS certificate.")


class EmailPublisherParameters(WorkerParameters):
    SMTP_SERVER_ADDRESS: str = Field(min_length=1, title="SMTP server address", description="SMTP server hostname or address.")
    SMTP_SERVER_PORT: int = Field(25, gt=0, le=65535, title="SMTP server port", description="SMTP server port.")
    NETWORK_TIMEOUT: PublisherNetworkTimeoutSeconds = Field(
        30,
        gt=0,
        validate_default=True,
        title="Network timeout",
        description="Network inactivity timeout in seconds. Defaults to 30 seconds.",
    )
    SERVER_TLS: bool = Field(False, title="Server TLS", description="Use TLS for SMTP.")
    EMAIL_USERNAME: str = Field("", title="Email username", description="Optional SMTP username.")
    EMAIL_PASSWORD: SecretStr = Field(SecretStr(""), title="Email password", description="Optional SMTP password.")
    EMAIL_SENDER: str = Field(min_length=1, title="Email sender", description="Sender email address.")
    EMAIL_RECIPIENT: str = Field(min_length=1, title="Email recipient", description="Recipient email address.")
    EMAIL_SUBJECT: str = Field("", title="Email subject", description="Optional subject of the published email.")


class WebhookPublisherParameters(WorkerParameters):
    model_config = ConfigDict(hide_input_in_errors=True)

    WEBHOOK_URL: SecretStr = Field(title="Webhook URL", description="Final destination URL. Its path and query may contain secrets.")
    PAYLOAD_FORMAT: Literal["json", "raw"] = Field(
        "json", title="Payload format", description="Send product metadata and Base64 data as JSON, or send the raw rendered file."
    )
    BEARER_TOKEN: SecretStr = Field(SecretStr(""), title="Bearer token", description="Optional token sent in the Authorization header.")
    ALLOW_INSECURE_HTTP: bool = Field(
        False, title="Allow plain HTTP", description="For trusted internal endpoints. HTTP sends the product and any token in cleartext."
    )
    NETWORK_TIMEOUT: PublisherNetworkTimeoutSeconds = Field(
        30, gt=0, validate_default=True, title="Network timeout", description="Network inactivity timeout in seconds. Defaults to 30 seconds."
    )

    @model_validator(mode="after")
    def validate_destination(self):
        url = self.WEBHOOK_URL.get_secret_value()
        if not url.lower().startswith(("https://", "http://")) or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
            raise ValueError("Enter an absolute HTTP or HTTPS URL.")
        try:
            parsed = AnyHttpUrl(url)
            authority = urlparse(url).netloc
        except ValueError:
            raise ValueError("Enter a valid webhook URL.") from None
        if not authority or "@" in authority or "\\" in url or "#" in url:
            raise ValueError("Enter a webhook URL with a host and without embedded credentials, backslashes, or a fragment.")
        if parsed.scheme == "http" and not self.ALLOW_INSECURE_HTTP:
            raise ValueError("Use HTTPS or enable plain HTTP for a trusted internal endpoint.")
        self.WEBHOOK_URL = SecretStr(str(parsed))
        return self


class WordpressPublisherParameters(WorkerParameters):
    WP_URL: str = Field(min_length=1, title="WordPress URL", description="WordPress site URL.")
    WP_USER: str = Field(min_length=1, title="WordPress user", description="WordPress username.")
    WP_PYTHON_APP_SECRET: SecretStr = Field(min_length=1, title="WordPress application secret", description="WordPress application password.")


class MISPPublisherParameters(WorkerParameters):
    MISP_URL: str = Field(min_length=1, title="MISP URL", description="MISP server URL.")
    MISP_API_KEY: SecretStr = Field(min_length=1, title="MISP API key", description="MISP API key.")


class TaxiiPublisherParameters(WorkerParameters):
    TAXII_DISCOVERY_URL: str = Field("", title="Discovery URL", description="TAXII discovery endpoint; required when API root URL is absent.")
    TAXII_API_ROOT_URL: str = Field("", title="API root URL", description="TAXII API root URL; discovered when omitted.")
    TAXII_COLLECTION_ID: str = Field(min_length=1, title="Collection ID", description="Target TAXII collection identifier.")
    AUTH_TYPE: Literal["basic", "bearer"] = Field(
        "basic", title="Authentication type", description="Authentication method used by the TAXII server."
    )
    USERNAME: str = Field("", title="Username", description="Username for basic authentication.")
    PASSWORD: SecretStr = Field(SecretStr(""), title="Password", description="Password for basic authentication.")
    API_TOKEN: SecretStr = Field(SecretStr(""), title="API token", description="Bearer token for bearer authentication.")
    SSL_VERIFY: bool = Field(True, title="Verify SSL", description="Verify the TAXII TLS certificate.")
    PROXY_SERVER: str = Field("", title="Proxy server", description="Optional proxy URL used for requests.")

    @model_validator(mode="after")
    def validate_endpoint_and_auth(self) -> "TaxiiPublisherParameters":
        if not self.TAXII_DISCOVERY_URL and not self.TAXII_API_ROOT_URL:
            raise ValueError("TAXII_DISCOVERY_URL or TAXII_API_ROOT_URL is required")
        if self.AUTH_TYPE == "basic" and (not self.USERNAME or not self.PASSWORD.get_secret_value()):
            raise ValueError("USERNAME and PASSWORD are required for basic authentication")
        if self.AUTH_TYPE == "bearer" and not self.API_TOKEN.get_secret_value():
            raise ValueError("API_TOKEN is required for bearer authentication")
        return self


class KafkaPublisherParameters(WorkerParameters):
    KAFKA_TOPIC: str = Field(min_length=1, title="Kafka topic", description="Destination Kafka topic.")
    KAFKA_BOOTSTRAP_SERVERS: str = Field(min_length=1, title="Bootstrap servers", description="Comma-separated Kafka bootstrap servers.")
    KAFKA_SECURITY_PROTOCOL: Literal["PLAINTEXT", "SSL", "SASL_PLAINTEXT", "SASL_SSL"] = Field(
        "PLAINTEXT", title="Security protocol", description="Kafka transport security protocol."
    )
    KAFKA_SASL_MECHANISM: str = Field("", title="SASL mechanism", description="SASL mechanism when SASL is enabled.")
    KAFKA_SASL_USERNAME: str = Field("", title="SASL username", description="SASL username.")
    KAFKA_SASL_PASSWORD: SecretStr = Field(SecretStr(""), title="SASL password", description="SASL password.")
    KAFKA_ACKS: Literal["0", "1", "all"] = Field("all", title="Acknowledgements", description="Kafka producer acknowledgement policy.")
    KAFKA_RETRIES: int = Field(3, ge=0, title="Retries", description="Number of producer retries.")
    KAFKA_SEND_TIMEOUT: int = Field(30, gt=0, title="Send timeout", description="Producer flush timeout in seconds.")

    @model_validator(mode="after")
    def validate_sasl(self) -> "KafkaPublisherParameters":
        if self.KAFKA_SECURITY_PROTOCOL.startswith("SASL") and (
            missing := [
                name
                for name, value in (
                    ("KAFKA_SASL_MECHANISM", self.KAFKA_SASL_MECHANISM),
                    ("KAFKA_SASL_USERNAME", self.KAFKA_SASL_USERNAME),
                    (
                        "KAFKA_SASL_PASSWORD",
                        self.KAFKA_SASL_PASSWORD.get_secret_value(),
                    ),
                )
                if not value
            ]
        ):
            raise ValueError(f"SASL parameters are required: {', '.join(missing)}")
        return self


@dataclass(frozen=True)
class WorkerDefinition:
    type: WORKER_TYPES
    category: WORKER_CATEGORY
    name: str
    description: str
    parameter_model: type[WorkerParameters]


def _definition(
    worker_type: WORKER_TYPES,
    name: str,
    description: str,
    parameter_model: type[WorkerParameters],
) -> WorkerDefinition:
    category = WORKER_CATEGORY(worker_type.value.rsplit("_", 1)[1])
    return WorkerDefinition(worker_type, category, name, description, parameter_model)


_DEFINITIONS = (
    _definition(WORKER_TYPES.RSS_COLLECTOR, "RSS Collector", "Collector for gathering data from RSS feeds", RSSCollectorParameters),
    _definition(
        WORKER_TYPES.MASTODON_COLLECTOR,
        "Mastodon Collector",
        "Collector for gathering statuses from Mastodon timelines",
        MastodonCollectorParameters,
    ),
    _definition(
        WORKER_TYPES.SIMPLE_WEB_COLLECTOR, "Simple Web Collector", "Collector for gathering data from a website", SimpleWebCollectorParameters
    ),
    _definition(WORKER_TYPES.PPN_COLLECTOR, "PPN Collector", "Collector for gathering news from the PPN dataset", PPNCollectorParameters),
    _definition(WORKER_TYPES.MANUAL_COLLECTOR, "Manual", "Manual source for creating news items via UI", ManualCollectorParameters),
    _definition(WORKER_TYPES.RT_COLLECTOR, "RT Collector", "Collector for gathering data from Request Tracker", RTCollectorParameters),
    _definition(WORKER_TYPES.MISP_COLLECTOR, "MISP Collector", "Collector for MISP", MISPCollectorParameters),
    _definition(WORKER_TYPES.ANALYST_BOT, "Analyst Bot", "Bot for news item analysis", AnalystBotParameters),
    _definition(WORKER_TYPES.GROUPING_BOT, "Grouping Bot", "Bot for grouping news items into stories", GroupingBotParameters),
    _definition(WORKER_TYPES.NLP_BOT, "NLP Bot", "Bot for natural-language processing", NLPBotParameters),
    _definition(WORKER_TYPES.IOC_BOT, "IOC Bot", "Bot for extracting indicators of compromise", IOCBotParameters),
    _definition(
        WORKER_TYPES.IMAGE2TEXT_BOT,
        "Image2Text",
        "Describe images attached to news items using Media Miner or an LLM endpoint",
        Image2TextBotParameters,
    ),
    _definition(WORKER_TYPES.INTEL_OWL_BOT, "IntelOwl Bot", "Bot for submitting observables to IntelOwl", IntelOwlBotParameters),
    _definition(WORKER_TYPES.TAGGING_BOT, "Tagging Bot", "Bot for tagging news items", TaggingBotParameters),
    _definition(WORKER_TYPES.STORY_BOT, "Story Clustering Bot", "Bot for story clustering", StoryBotParameters),
    _definition(
        WORKER_TYPES.SUMMARY_BOT, "Summary generation Bot", "Bot for summarizing stories and generating titles", SummaryBotParameters
    ),
    _definition(WORKER_TYPES.WORDLIST_BOT, "Wordlist Bot", "Bot for tagging news items by word list", WordlistBotParameters),
    _definition(WORKER_TYPES.SENTIMENT_ANALYSIS_BOT, "Sentiment Analysis Bot", "Bot for analyzing sentiment", SentimentAnalysisBotParameters),
    _definition(
        WORKER_TYPES.CYBERSEC_CLASSIFIER_BOT,
        "Topic Classifier",
        "Bot for classifying news items into general and security topics",
        CybersecClassifierBotParameters,
    ),
    _definition(
        WORKER_TYPES.PANDOC_PRESENTER, "PANDOC Presenter", "Presenter for generating ODT and DOCX documents", PandocPresenterParameters
    ),
    _definition(WORKER_TYPES.PDF_PRESENTER, "PDF Presenter", "Presenter for generating PDF documents", PDFPresenterParameters),
    _definition(WORKER_TYPES.HTML_PRESENTER, "HTML Presenter", "Presenter for generating HTML documents", HTMLPresenterParameters),
    _definition(WORKER_TYPES.TEXT_PRESENTER, "TEXT Presenter", "Presenter for generating text documents", TextPresenterParameters),
    _definition(WORKER_TYPES.JSON_PRESENTER, "JSON Presenter", "Presenter for generating JSON documents", JSONPresenterParameters),
    _definition(WORKER_TYPES.STIX_PRESENTER, "STIXv2.1 Presenter", "Presenter for generating STIX reports", STIXPresenterParameters),
    _definition(
        WORKER_TYPES.TARANIS_PUBLISHER, "Taranis Publisher", "Publisher for making products available in Taranis", TaranisPublisherParameters
    ),
    _definition(WORKER_TYPES.FTP_PUBLISHER, "FTP Publisher", "Publisher for an FTP server", FTPPublisherParameters),
    _definition(WORKER_TYPES.SFTP_PUBLISHER, "SFTP Publisher", "Publisher for an SFTP server", SFTPPublisherParameters),
    _definition(WORKER_TYPES.S3_PUBLISHER, "S3 Publisher", "Publisher for S3-compatible storage", S3PublisherParameters),
    _definition(WORKER_TYPES.EMAIL_PUBLISHER, "EMAIL Publisher", "Publisher for email", EmailPublisherParameters),
    _definition(
        WORKER_TYPES.WEBHOOK_PUBLISHER, "Webhook Publisher", "Send a rendered product to a webhook endpoint", WebhookPublisherParameters
    ),
    _definition(WORKER_TYPES.WORDPRESS_PUBLISHER, "WordPress Publisher", "Publisher for WordPress", WordpressPublisherParameters),
    _definition(WORKER_TYPES.MISP_PUBLISHER, "MISP Publisher", "Publisher for MISP", MISPPublisherParameters),
    _definition(WORKER_TYPES.TAXII_PUBLISHER, "TAXII Publisher", "Publisher for a TAXII 2.1 collection", TaxiiPublisherParameters),
    _definition(WORKER_TYPES.KAFKA_PUBLISHER, "KAFKA Publisher", "Publisher for a Kafka topic", KafkaPublisherParameters),
    _definition(
        WORKER_TYPES.TARANIS_CONNECTOR, "Taranis AI Connector", "Publish or subscribe to Taranis AI stories", TaranisConnectorParameters
    ),
    _definition(WORKER_TYPES.MISP_CONNECTOR, "MISP Connector", "Connector for MISP", MISPConnectorParameters),
)

WORKER_DEFINITIONS: dict[WORKER_TYPES, WorkerDefinition] = {definition.type: definition for definition in _DEFINITIONS}
if len(WORKER_DEFINITIONS) != len(_DEFINITIONS) or set(WORKER_DEFINITIONS) != set(WORKER_TYPES):
    raise RuntimeError("Every worker type must have exactly one worker definition")


def get_worker_definition(worker_type: WORKER_TYPES | str) -> WorkerDefinition:
    return WORKER_DEFINITIONS[WORKER_TYPES(worker_type)]


def parameter_schema(worker_type: WORKER_TYPES | str) -> dict[str, Any]:
    return get_worker_definition(worker_type).parameter_model.model_json_schema(mode="validation", by_alias=True)


def secret_parameter_names(worker_type: WORKER_TYPES | str) -> frozenset[str]:
    model = get_worker_definition(worker_type).parameter_model
    return frozenset(
        name for name, field in model.model_fields.items() if field.annotation is SecretStr or "SecretStr" in str(field.annotation)
    )


def _plain_value(value: Any) -> Any:
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def normalize_parameter_values(
    worker_type: WORKER_TYPES | str,
    values: dict[str, Any],
    complete: bool = True,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate configured values and return submitted keys with native values."""
    model = get_worker_definition(worker_type).parameter_model
    if complete:
        validated = model.model_validate(values, context=context)
        native = validated.model_dump(mode="python")
        return {name: _plain_value(native[name]) for name in values if native[name] is not None}

    if unknown := set(values) - set(model.model_fields):
        raise ValueError(f"Unknown parameters: {', '.join(sorted(unknown))}")
    normalized: dict[str, Any] = {}
    for name, value in values.items():
        field = model.model_fields[name]
        native = TypeAdapter(field.rebuild_annotation()).validate_python(value, context=context)
        if native is not None:
            normalized[name] = _plain_value(native)
    return normalized


def effective_parameter_values(worker_type: WORKER_TYPES | str, values: dict[str, Any]) -> dict[str, Any]:
    """Validate configured values and expand defaults for worker execution."""
    validated = get_worker_definition(worker_type).parameter_model.model_validate(values)
    return {name: _plain_value(value) for name, value in validated.model_dump(mode="python").items()}


SECRET_MASK = "********"


def configured_parameter_values(worker_type: WORKER_TYPES | str, values: dict[str, Any]) -> dict[str, Any]:
    """Expose declared parameters only and mask their secrets."""
    fields = get_worker_definition(worker_type).parameter_model.model_fields
    secrets = secret_parameter_names(worker_type)
    return {name: SECRET_MASK if name in secrets and value else value for name, value in values.items() if name in fields}
