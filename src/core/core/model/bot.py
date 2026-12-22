from collections.abc import Sequence
from datetime import UTC, datetime
from graphlib import CycleError, TopologicalSorter
from typing import Any

from models.admin import CronSpec
from models.scheduler import StoredTaskResult
from models.types import BOT_TYPES
from models.worker_parameters import normalize_parameter_values
from sqlalchemy import func, literal
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Mapped
from sqlalchemy.sql import Select

from core.config import Config
from core.log import logger
from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel
from core.model.task import Task as TaskModel
from core.service.task_events import batch_task_changes
from core.service.worker_parameters import configured_parameters, effective_parameters, set_parameters


RUN_AFTER_COLLECTOR = "RUN_AFTER_COLLECTOR"
RUN_AFTER_BOTS = "RUN_AFTER_BOTS"


class BotIndexConflictError(ValueError):
    public_message = "A bot with this index already exists."


class Bot(BaseModel):
    __tablename__ = "bot"

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    name: Mapped[str] = db.Column(db.String(), nullable=False)
    description: Mapped[str] = db.Column(db.String())
    type: Mapped[BOT_TYPES] = db.Column(db.Enum(BOT_TYPES), nullable=False)
    index: Mapped[int] = db.Column(db.Integer, unique=True, nullable=False)
    enabled: Mapped[bool] = db.Column(db.Boolean, default=True)
    parameters: Mapped[dict[str, Any]] = db.Column(db.JSON, nullable=False, default=dict)

    def __init__(
        self,
        name: str,
        type: str | BOT_TYPES,
        description: str = "",
        index: int | None = None,
        parameters=None,
        enabled: bool = True,
        id: str | None = None,
    ):
        self.id = self.normalize_uuid_id(id)
        self.name = name
        self.description = description
        self.type = type if isinstance(type, BOT_TYPES) else BOT_TYPES(type.lower())
        self.index = Bot.get_highest_index() + 1 if index is None else index
        self.enabled = enabled
        self.parameters = set_parameters(self.type, {}, parameters, patch=False, complete=self.enabled)

    @property
    def status(self):
        if task_result := TaskModel.get_latest_matching(
            task_name=self.task_id,
            worker_id=self.id,
        ):
            return task_result.to_dict()
        return None

    @property
    def task_id(self):
        return f"bot_{self.id}"

    @property
    def cron_job_id(self) -> str:
        return f"bot_{self.id}"

    @property
    def cron_run_prefix(self) -> str:
        return f"cron_{self.cron_job_id}_"

    @classmethod
    def add(cls, data):
        try:
            bot = cls.from_dict(data)
            db.session.add(bot)
            cls.validate_dependency_config()
            db.session.commit()
            bot.schedule_bot()
            return bot
        except Exception:
            db.session.rollback()
            raise

    @classmethod
    def update(cls, bot_id: str, data: dict[str, Any], patch: bool = False) -> "Bot | None":
        if not isinstance(data, dict):
            raise TypeError("Bot update payload must be an object")
        bot = cls.get(bot_id)
        if not bot:
            return None
        index = None
        try:
            if name := data.get("name"):
                bot.name = name

            if "description" in data:
                bot.description = data.get("description", "")
            elif not patch:
                bot.description = ""
            if "type" in data and cls.normalize_bot_type(data["type"]) != bot.type:
                raise ValueError("Worker type is immutable")
            if "enabled" in data:
                if not isinstance(data["enabled"], bool):
                    raise ValueError("enabled must be a boolean")
                bot.enabled = data["enabled"]
            if "parameters" in data:
                bot.parameters = set_parameters(
                    bot.type,
                    bot.parameters,
                    data.get("parameters"),
                    patch=patch,
                    complete=bot.enabled,
                )
            elif bot.enabled:
                bot.parameters = set_parameters(bot.type, bot.parameters, {}, patch=True, complete=True)
            if (index := data.get("index")) is not None:
                if cls.index_exists(index, exclude_id=bot_id):
                    raise BotIndexConflictError
                bot.index = index
            cls.validate_dependency_config()
            db.session.commit()
        except IntegrityError as exc:
            db.session.rollback()
            if index is not None and cls.index_exists(index, exclude_id=bot_id):
                raise BotIndexConflictError from exc
            raise
        except Exception:
            db.session.rollback()
            raise

        bot._refresh_schedule_registration()

        return bot

    @classmethod
    def get_highest_index(cls):
        result = db.session.query(func.max(cls.index)).scalar()
        return result or 0

    @classmethod
    def index_exists(cls, index: int, exclude_id: str | None = None) -> bool:
        condition = cls.index == index
        if exclude_id:
            condition &= cls.id != exclude_id
        query = db.select(db.exists().where(condition))
        return db.session.execute(query).scalar_one()

    @classmethod
    def filter_by_type(cls, filter_type: str | BOT_TYPES) -> "Bot | None":
        try:
            bot_type = cls.normalize_bot_type(filter_type)
        except ValueError:
            return None
        try:
            return db.session.execute(db.select(cls).where(cls.type == bot_type).order_by(cls.index)).scalars().first()
        except SQLAlchemyError:
            logger.exception(f"Error filtering bots by type: {filter_type}")
            return None

    @classmethod
    def get_all_by_type(cls, filter_type: str | BOT_TYPES) -> Sequence["Bot"]:
        try:
            bot_type = cls.normalize_bot_type(filter_type)
        except ValueError:
            return []
        return cls.get_filtered(db.select(cls).where(cls.type == bot_type).order_by(cls.index)) or []

    @classmethod
    def get_post_collection(cls) -> Sequence[str]:
        bots, _ = cls.get_collector_run_graph()
        return [bot.id for bot in bots]

    @classmethod
    def get_collector_run_graph(cls) -> tuple[list["Bot"], dict[str, list[str]]]:
        return cls._get_run_graph()

    @classmethod
    def get_dependent_run_graph(cls, completed_bot_id: str) -> tuple[list["Bot"], dict[str, list[str]]]:
        return cls._get_run_graph(after_bot_id=completed_bot_id)

    @classmethod
    def _get_run_graph(cls, after_bot_id: str | None = None) -> tuple[list["Bot"], dict[str, list[str]]]:
        from core.model.settings import Settings

        settings = Settings.get_settings()
        bots_by_id = {bot.id: bot for bot in cls._get_all_ordered()}
        enabled_bots_by_id = {bot_id: bot for bot_id, bot in bots_by_id.items() if bot.enabled and bot.is_llm_endpoint_available(settings)}
        dependencies = cls._dependency_map(bots_by_id)
        order, scheduled_dependencies = cls._build_run_graph(
            enabled_bots_by_id,
            dependencies,
            after_bot_id=after_bot_id,
        )
        return [enabled_bots_by_id[bot_id] for bot_id in order], {bot_id: list(scheduled_dependencies[bot_id]) for bot_id in order}

    @classmethod
    def _build_run_graph(
        cls,
        bots_by_id: dict[str, "Bot"],
        dependencies: dict[str, set[str]],
        after_bot_id: str | None = None,
    ) -> tuple[list[str], dict[str, tuple[str, ...]]]:
        if after_bot_id is None:
            scheduled = {bot_id for bot_id, bot in bots_by_id.items() if bot.run_after_collector}
        else:
            scheduled = {bot_id for bot_id, parents in dependencies.items() if bot_id in bots_by_id and after_bot_id in parents}

        scheduled = cls._reachable_bot_ids(scheduled, dependencies, set(bots_by_id))
        if not scheduled:
            return [], {}

        def sort_key(bot_id: str) -> int:
            return bots_by_id[bot_id].index

        graph = {
            bot_id: tuple(sorted(dependencies.get(bot_id, set()) & scheduled, key=sort_key)) for bot_id in sorted(scheduled, key=sort_key)
        }
        return cls._topological_order(graph), graph

    @staticmethod
    def _reachable_bot_ids(start_ids: set[str], dependencies: dict[str, set[str]], enabled_ids: set[str]) -> set[str]:
        scheduled = set(start_ids)
        pending = list(start_ids)
        while pending:
            parent_id = pending.pop()
            for bot_id, parents in dependencies.items():
                if bot_id in enabled_ids and parent_id in parents and bot_id not in scheduled:
                    scheduled.add(bot_id)
                    pending.append(bot_id)
        return scheduled

    @staticmethod
    def _topological_order(graph: dict[str, tuple[str, ...]]) -> list[str]:
        try:
            return list(TopologicalSorter(graph).static_order())
        except CycleError as exc:
            cycle = " -> ".join(str(item) for item in exc.args[1])
            raise ValueError(f"Bot run order contains a cycle: {cycle}") from exc

    @classmethod
    def _get_all_ordered(cls) -> list["Bot"]:
        return list(db.session.execute(db.select(cls).order_by(cls.index)).scalars().all())

    @classmethod
    def _dependency_map(cls, bots_by_id: dict[str, "Bot"]) -> dict[str, set[str]]:
        dependencies: dict[str, set[str]] = {bot_id: set() for bot_id in bots_by_id}
        for bot_id, bot in bots_by_id.items():
            for parent_id in bot.run_after_bot_ids:
                if parent_id == bot_id:
                    raise ValueError(f"{bot.name} cannot run after itself")
                dependencies[bot_id].add(parent_id)
        return dependencies

    @classmethod
    def validate_dependency_config(cls) -> None:
        bots_by_id = {bot.id: bot for bot in cls._get_all_ordered()}
        dependencies = cls._dependency_map(bots_by_id)

        def sort_key(bot_id: str) -> int:
            return bots_by_id[bot_id].index

        graph = {
            bot_id: tuple(sorted(parents & set(bots_by_id), key=sort_key))
            for bot_id, parents in sorted(dependencies.items(), key=lambda item: sort_key(item[0]))
        }
        cls._topological_order(graph)

    @staticmethod
    def normalize_bot_type(value: str | BOT_TYPES) -> BOT_TYPES:
        if isinstance(value, BOT_TYPES):
            return value
        try:
            return BOT_TYPES(str(value).strip())
        except ValueError as exc:
            raise ValueError(f"Unknown bot type: {value}") from exc

    @staticmethod
    def parse_run_after_bots(value: Any) -> tuple[str, ...]:
        raw_values = value if isinstance(value, list) else str(value or "").split(",")
        result: list[str] = []
        for raw_value in raw_values:
            if not (value_text := str(raw_value).strip()):
                continue
            try:
                bot_id = Bot.normalize_uuid_id(value_text)
            except ValueError as exc:
                raise ValueError(f"Invalid bot ID: {value_text}") from exc
            if bot_id not in result:
                result.append(bot_id)
        return tuple(result)

    @property
    def parameter_map(self) -> dict[str, Any]:
        return dict(self.parameters)

    @property
    def run_after_collector(self) -> bool:
        return self.parameter_map.get(RUN_AFTER_COLLECTOR, False)

    @property
    def run_after_bot_ids(self) -> tuple[str, ...]:
        return self.parse_run_after_bots(self.parameter_map.get(RUN_AFTER_BOTS, ""))

    @classmethod
    def get_dag_preview(cls, candidate: dict[str, Any]) -> dict[str, Any]:
        from core.model.settings import Settings

        settings = Settings.get_settings()
        bots = cls._get_all_ordered()
        allowed_fields = {"id", "type", "index", "enabled", "parameters"}
        if unexpected_fields := set(candidate) - allowed_fields:
            raise ValueError(f"Unexpected bot DAG preview fields: {', '.join(sorted(unexpected_fields))}")

        parameters = candidate.get("parameters", {})
        if not isinstance(parameters, dict):
            raise TypeError("Bot DAG preview parameters must be an object")
        if unexpected_parameters := set(parameters) - {RUN_AFTER_COLLECTOR, RUN_AFTER_BOTS, "CAPTIONING_API", "LLM_ENDPOINT"}:
            raise ValueError(f"Unexpected bot DAG preview parameters: {', '.join(sorted(unexpected_parameters))}")

        bot_type = cls.normalize_bot_type(candidate.get("type", ""))
        candidate_id = candidate.get("id") or None
        stored_bot = next((bot for bot in bots if bot.id == candidate_id), None)
        index = candidate.get("index")
        candidate_bot = cls(
            id=candidate_id,
            name=stored_bot.name if stored_bot else "Unsaved bot",
            type=bot_type,
            index=int(index) if index not in ("", None) else stored_bot.index if stored_bot else None,
            enabled=False,
        )
        preview_parameters = {}
        if stored_bot and stored_bot.type == bot_type:
            preview_parameters = {
                key: stored_bot.parameters[key] for key in ("CAPTIONING_API", "LLM_ENDPOINT") if key in stored_bot.parameters
            }
        # Preview eligibility with the form values without locking settings for a saved assignment.
        candidate_bot.parameters = normalize_parameter_values(bot_type, preview_parameters | parameters, complete=False)
        candidate_bot.enabled = str(candidate.get("enabled", stored_bot.enabled if stored_bot else True)).lower() == "true"
        bots = [bot for bot in bots if bot.id != candidate_bot.id]
        bots.append(candidate_bot)
        bots.sort(key=lambda bot: bot.index)

        warnings_by_id: list[tuple[str, str]] = []
        bots_by_id = {bot.id: bot for bot in bots}
        enabled_by_id = {bot_id: bot for bot_id, bot in bots_by_id.items() if bot.enabled and bot.is_llm_endpoint_available(settings)}
        dependencies: dict[str, set[str]] = {bot.id: set() for bot in bots}
        edges: list[dict[str, Any]] = []
        for bot_id, bot in bots_by_id.items():
            try:
                parent_ids = bot.run_after_bot_ids
            except ValueError as exc:
                warnings_by_id.append((bot_id, str(exc)))
                continue
            for parent_id in parent_ids:
                if parent_id == bot_id:
                    warnings_by_id.append((bot_id, f"{bot.name} cannot run after itself"))
                    continue
                dependencies[bot_id].add(parent_id)
                parent_bot = bots_by_id.get(parent_id)
                if not parent_bot:
                    warnings_by_id.append((bot_id, f"{bot.name} waits for missing bot {parent_id}"))
                    continue
                if parent_id not in enabled_by_id:
                    warnings_by_id.append((bot_id, f"{bot.name} waits for disabled bot {parent_bot.name}"))
                edges.append(
                    {
                        "from_id": parent_id,
                        "from_type": parent_bot.type.name,
                        "from_name": parent_bot.name,
                        "to_id": bot_id,
                        "to_type": bot.type.name,
                        "to_name": bot.name,
                        "disabled": parent_id not in enabled_by_id or bot_id not in enabled_by_id,
                    }
                )

        related_ids = {candidate_bot.id}
        changed = True
        while changed:
            changed = False
            for edge in edges:
                edge_ids = {edge["from_id"], edge["to_id"]}
                if related_ids & edge_ids and not edge_ids <= related_ids:
                    related_ids.update(edge_ids)
                    changed = True

        edges = [edge for edge in edges if edge["from_id"] in related_ids and edge["to_id"] in related_ids]
        warnings = [warning for bot_id, warning in warnings_by_id if bot_id in related_ids]
        try:
            cls._topological_order(
                {bot_id: tuple(parent_ids & related_ids) for bot_id, parent_ids in dependencies.items() if bot_id in related_ids}
            )
            order, _ = cls._build_run_graph(enabled_by_id, dependencies)
            if candidate_bot.id not in order:
                order = []
        except ValueError as exc:
            warnings.append(str(exc))
            order = []

        return {
            "order": [
                {
                    "id": bot_id,
                    "type": enabled_by_id[bot_id].type.name,
                    "name": enabled_by_id[bot_id].name,
                    "enabled": enabled_by_id[bot_id].enabled,
                }
                for bot_id in order
            ],
            "edges": edges,
            "warnings": list(dict.fromkeys(warnings)),
            "nodes": [
                {"id": bot.id, "type": bot.type.name, "name": bot.name, "enabled": bot.enabled}
                for bot in sorted(bots_by_id.values(), key=lambda item: item.index)
                if bot.id in related_ids
            ],
        }

    def to_dict(self) -> dict[str, Any]:
        data = super().to_dict()
        data["parameters"] = configured_parameters(self.type, self.parameters)
        from core.service.endpoint_health import bot_status

        data["endpoint_health"] = bot_status(self)
        if status := self.status:
            data["status"] = status
        return data

    @classmethod
    def _latest_task_status(cls):
        task_name = func.concat(literal("bot_"), cls.id)
        return (
            db.select(TaskModel.status)
            .where(
                TaskModel.task == task_name,
                TaskModel.worker_id == cls.id,
            )
            .order_by(TaskModel.last_run.desc(), TaskModel.last_success.desc(), TaskModel.job_id.desc())
            .limit(1)
            .correlate(cls)
            .scalar_subquery()
        )

    @classmethod
    def failure_condition(cls):
        from core.model.settings import Settings
        from core.service.endpoint_health import get_status

        settings = Settings.get_settings()
        failed_endpoints = {
            endpoint_id for endpoint_id in settings["llm_endpoints"] if get_status("llm", endpoint_id, settings)["status"] == "down"
        }
        failed_ids = [bot.id for bot in cls.get_all_for_collector() if bot.get_llm_endpoint_id(settings) in failed_endpoints]
        return db.or_(cls._latest_task_status() == "FAILURE", cls.id.in_(failed_ids))

    @classmethod
    def get_current_failure_count(cls) -> int:
        query = db.select(func.count()).select_from(cls).where(cls.failure_condition())
        return db.session.execute(query).scalar_one()

    @classmethod
    def delete(cls, id: str) -> tuple[dict[str, Any], int]:
        from core.managers import queue_manager

        bot = cls.get(id)
        if not bot:
            return {"error": "Bot not found"}, 404

        db.session.delete(bot)
        db.session.commit()
        bot.unschedule_bot()
        queue_manager.queue_manager.purge_job_artifacts(
            exact_ids={bot.task_id},
            prefixes=[bot.cron_run_prefix],
        )
        return {"message": "Bot deleted"}, 200

    def get_schedule(self) -> str:
        return self.parameters.get("REFRESH_INTERVAL", "")

    @property
    def job_timeout(self) -> int:
        return self.parameters.get("EXECUTION_TIMEOUT") or Config.RQ_DEFAULT_JOB_TIMEOUT

    @property
    def llm_feature(self) -> str | None:
        from models.llm import LLM_BOT_FEATURES

        if self.type == BOT_TYPES.IMAGE2TEXT_BOT and self.parameters.get("CAPTIONING_API") == "media_miner":
            return None
        return LLM_BOT_FEATURES.get(self.type.value)

    def get_llm_endpoint_id(self, settings: dict) -> str | None:
        if feature := self.llm_feature:
            return self.parameters.get("LLM_ENDPOINT") or settings.get(f"llm_{feature}_endpoint") or settings.get("llm_default_endpoint")
        return None

    def to_worker_dict(self) -> dict[str, Any]:
        from models.llm import LLMProvider

        from core.model.settings import Settings

        data = super().to_dict()
        data["parameters"] = effective_parameters(self.type, self.parameters)
        if feature := self.llm_feature:
            settings = Settings.get_settings()
            endpoint_id = self.get_llm_endpoint_id(settings)
            endpoint = settings["llm_endpoints"].get(endpoint_id)
            data["llm_endpoint"] = LLMProvider.model_validate(endpoint).for_feature(feature) if endpoint else None
            data["llm_endpoint_id"] = endpoint_id if endpoint else None
        return data

    def is_llm_endpoint_available(self, settings: dict | None = None) -> bool:
        from models.llm import LLMProvider

        from core.model.settings import Settings

        if not (feature := self.llm_feature):
            return True
        settings = settings if settings is not None else Settings.get_settings()
        endpoint = settings.get("llm_endpoints", {}).get(self.get_llm_endpoint_id(settings))
        return endpoint is None or (endpoint.get("enabled", True) and LLMProvider.model_validate(endpoint).supports(feature))

    def get_cron_spec(self) -> CronSpec:
        return CronSpec(
            meta={
                "name": f"Bot: {self.name}",
                "task": self.task_id,
                "worker_id": self.id,
                "worker_type": self.type.value.upper(),
            },
            job_id=self.cron_job_id,
            cron=self.get_schedule(),
            func_path="bot_task",
            args=[self.id],
            queue_name="bots",
            job_options={"job_timeout": self.job_timeout},
        )

    def schedule_bot(self):
        from core.managers import queue_manager

        cron_schedule = self.get_schedule()
        if not self.enabled or not cron_schedule or not self.is_llm_endpoint_available():
            return False

        return queue_manager.queue_manager.register_cron_job(self.get_cron_spec())

    def unschedule_bot(self):
        from core.managers import queue_manager

        return queue_manager.queue_manager.unregister_cron_job(self.cron_job_id)

    @classmethod
    def get_enabled_schedule_entries(cls, now: datetime | None = None) -> list[dict[str, Any]]:
        """Get schedule entries for all enabled bots.

        Note: All times are calculated in UTC for consistency across the system.
        """

        from core.managers.queue_manager import QueueManager

        now = now or datetime.now(UTC).replace(tzinfo=None)
        entries: list[dict[str, Any]] = []

        bots = cls.get_all_for_collector()
        task_results = TaskModel.get_latest_for_schedules({bot.task_id: (bot.cron_run_prefix, bot.task_id) for bot in bots})
        for bot in bots:
            if not (cron_schedule := bot.get_schedule()):
                continue

            try:
                task_result = task_results.get(bot.task_id)

                entries.append(
                    QueueManager.build_cron_schedule_entry(
                        job_id=bot.cron_job_id,
                        name=f"Bot: {bot.name}",
                        queue="bots",
                        cron_schedule=cron_schedule,
                        now=now,
                        bot_id=bot.id,
                        task_id=bot.task_id,
                        last_run=task_result.last_run if task_result else None,
                        last_success=task_result.last_success if task_result else None,
                        last_status=task_result.status if task_result else None,
                        last_reason=StoredTaskResult.model_validate(task_result).result.reason if task_result else None,
                    )
                )
            except Exception as exc:
                logger.error(f"Failed to calculate next run for bot {bot.id}: {exc}")

        return entries

    @classmethod
    def get_filter_query(cls, filter_args: dict[str, Any]) -> Select:
        query = db.select(cls)

        if search := filter_args.get("search"):
            query = query.filter(db.or_(Bot.name.ilike(f"%{search}%"), Bot.description.ilike(f"%{search}%")))

        if str(filter_args.get("state") or "").strip().lower() == "failure":
            query = query.where(cls.failure_condition())

        return query

    @classmethod
    def get_all_for_collector(cls) -> Sequence["Bot"]:
        from core.model.settings import Settings

        settings = Settings.get_settings()
        query = db.select(cls).where(cls.enabled.is_(True)).order_by(cls.index)
        return [bot for bot in db.session.execute(query).scalars() if bot.is_llm_endpoint_available(settings)]

    @classmethod
    @batch_task_changes()
    def schedule_all_bots(cls):
        """Refresh cron registrations, including bots paused by their endpoint."""
        for bot in cls._get_all_ordered():
            bot._refresh_schedule_registration()

    def _refresh_schedule_registration(self) -> None:
        if self.enabled and self.get_schedule() and self.is_llm_endpoint_available():
            self.schedule_bot()
        else:
            self.unschedule_bot()
