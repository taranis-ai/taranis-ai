import json
from datetime import datetime, timedelta
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from typing import Any, ClassVar

from models.task import FAILURE_MESSAGES, TaskRunFilter, UserTaskFilter
from sqlalchemy import String, column, func, or_, select, update, values
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Mapped
from sqlalchemy.sql.elements import ColumnElement

from core.log import logger
from core.managers.db_manager import db
from core.model.base_model import UUID_STR_LENGTH, BaseModel


class Task(BaseModel):
    __tablename__ = "task"

    STORY_IMPORT = "story_import"
    IMPORT_PREFIX = "story-import-"
    SUCCESS_STATUSES = frozenset({"SUCCESS", "NOT_MODIFIED", "WARNING"})
    FAILURE_STATUSES = frozenset({"FAILURE"})
    USER_TASK_TERMINAL_STATUSES = SUCCESS_STATUSES | FAILURE_STATUSES | {"PREVIEW"}
    DEFAULT_RESULT: ClassVar[dict[str, object]] = {
        "message": "No task result was recorded",
        "reason": "missing_result",
        "retryable": False,
        "data": None,
    }

    id: Mapped[str] = db.Column(db.String(UUID_STR_LENGTH), primary_key=True, default=BaseModel.uuid7_str)
    job_id: Mapped[str] = db.Column(db.String, unique=True, nullable=False)
    name: Mapped[str | None] = db.Column(db.String, nullable=True)
    task: Mapped[str] = db.Column(db.String, nullable=True)
    user_id: Mapped[str | None] = db.Column(db.String(UUID_STR_LENGTH), nullable=True)
    worker_id: Mapped[str] = db.Column(db.String, nullable=True)
    worker_type: Mapped[str] = db.Column(db.String, nullable=True)
    result: Mapped[str | None] = db.Column(db.String, nullable=True)
    status: Mapped[str] = db.Column(db.String, nullable=True)
    last_run: Mapped[datetime] = db.Column(db.DateTime, nullable=True)
    last_success: Mapped[datetime] = db.Column(db.DateTime, nullable=True)

    def __init__(self, result=None, status=None, id=None, task=None, user_id=None, worker_id=None, worker_type=None, name=None):
        if id:
            try:
                self.id = self.normalize_uuid_id(id)
                self.job_id = id
            except ValueError:
                self.id = self.uuid7_str()
                self.job_id = str(id)
        else:
            self.id = self.uuid7_str()
            self.job_id = self.id
        self.name = name
        if status:
            self.status = status
        if task:
            self.task = task
        if user_id is not None:
            self.user_id = user_id
        if worker_id is not None:
            self.worker_id = worker_id
        if worker_type is not None:
            self.worker_type = worker_type
        self.result = self._serialize_result(result)
        if status in self.SUCCESS_STATUSES:
            self.last_success = self.utcnow()
        self.last_run = self.utcnow()

    @classmethod
    def register_story_import(cls, job_id: str, user_id: str) -> None:
        # Unique insert only. A lost HTTP acknowledgement must never restart an existing import.
        task = cls(
            id=job_id,
            user_id=user_id,
            task=cls.STORY_IMPORT,
            name="Import stories",
            status="RUNNING",
            result={"message": "Importing file. Check the result here before retrying."},
        )
        task.last_run = func.timezone("UTC", func.now()) if db.engine.dialect.name == "postgresql" else func.current_timestamp()
        db.session.add(task)
        db.session.commit()

    @classmethod
    def _running_import(cls):
        return (cls.task == cls.STORY_IMPORT) & (cls.status == "RUNNING")

    @classmethod
    def claim_story_import(cls, job_id: str, user_id: str) -> bool:
        """Hold this row until the import and its success receipt commit or roll back together."""
        claim = (
            update(cls)
            .where(cls._running_import(), cls.job_id == job_id, cls.user_id == user_id)
            .values(last_run=cls.utcnow())
            .returning(cls.id)
        )
        return db.session.scalar(claim) is not None

    @classmethod
    def fail_story_imports(
        cls,
        user_id: str | None = None,
        job_id: str | None = None,
        message: str = "Import interrupted. No records were imported. Upload the file again.",
    ) -> list[str]:
        """Fail one rolled-back job, or reconcile unlocked imports on a task read or history cleanup."""
        candidates = select(cls.id).where(cls._running_import())
        if user_id is not None:
            candidates = candidates.where(cls.user_id == user_id)
        sqlite = db.engine.dialect.name == "sqlite"
        if job_id is not None:
            candidates = candidates.where(cls.job_id == job_id)
        else:
            # Allow the thread to start. Age alone never means the import was interrupted.
            cutoff = func.datetime("now", "-30 seconds") if sqlite else func.timezone("UTC", func.now()) - timedelta(seconds=30)
            candidates = candidates.where(cls.last_run < cutoff)

        # A normal My Tasks read should not write or commit the caller's session.
        ids = db.session.scalars(candidates.with_for_update(skip_locked=True)).all()
        if not ids:
            return []
        if sqlite:
            # SQLite has a single writer and no SKIP LOCKED. Never wait behind a running import.
            conn = db.session.connection()
            timeout = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
            try:
                conn.exec_driver_sql("PRAGMA busy_timeout=0")
                if not getattr(conn.connection.driver_connection, "in_transaction", False):
                    conn.exec_driver_sql("BEGIN IMMEDIATE")
            except OperationalError as error:
                if getattr(error.orig, "sqlite_errorcode", 0) & 0xFF in (SQLITE_BUSY, SQLITE_LOCKED):
                    return []
                raise
            finally:
                conn.exec_driver_sql(f"PRAGMA busy_timeout={timeout}")

        failed = (
            update(cls)
            .where(cls._running_import(), cls.id.in_(ids))
            .values(status="FAILURE", result=cls._serialize_result({"message": message}), last_run=cls.utcnow())
            .returning(cls.user_id)
        )
        owners = {owner for owner in db.session.scalars(failed) if owner}
        db.session.commit()
        return list(owners)

    @classmethod
    def get_filter_query(cls, filter_args: dict):
        return super().get_filter_query(filter_args).where(cls.task.is_distinct_from(cls.STORY_IMPORT))

    @classmethod
    def add_or_update(cls, entry_data, commit: bool = True):
        if entry := cls.get_by_job_id(entry_data["id"]):
            entry.result = cls._serialize_result(entry_data["result"])
            entry.status = entry_data.get("status")
            entry.name = entry_data.get("name", entry.name)
            entry.task = entry_data.get("task", entry.task)
            entry.user_id = entry_data.get("user_id", entry.user_id)
            entry.worker_id = entry_data.get("worker_id", entry.worker_id)
            entry.worker_type = entry_data.get("worker_type", entry.worker_type)
            if entry.status in cls.SUCCESS_STATUSES:
                entry.last_success = cls.utcnow()
            entry.last_run = cls.utcnow()
            if commit:
                db.session.commit()
            else:
                db.session.flush()
            return entry.to_dict(), 200
        if commit:
            new_entry = cls.add(entry_data)
        else:
            new_entry = cls.from_dict(entry_data)
            db.session.add(new_entry)
            db.session.flush()
        return new_entry.to_dict(), 201

    def stored_result(self) -> dict:
        if not self.result:
            logger.warning("Task %s has no stored result; using the default result", self.job_id)
            result = self.DEFAULT_RESULT.copy()
        else:
            try:
                result = json.loads(self.result)
            except (TypeError, ValueError):
                logger.warning("Task %s has malformed result JSON", self.job_id)
                result = self.DEFAULT_RESULT.copy()
            else:
                if not isinstance(result, dict):
                    logger.warning("Task %s has a non-object result payload", self.job_id)
                    result = self.DEFAULT_RESULT.copy()
                else:
                    # Older rows may still contain restricted content.
                    result = self._history_result(result)
        return result

    def to_dict(self):
        result = self.stored_result()
        if self.status == "FAILURE" and (self.task == "collector_preview" or self.job_id.startswith("source_preview_")):
            code = result.get("reason")
            reason = code if isinstance(code, str) and code in FAILURE_MESSAGES else "preview_failed"
            result = {
                "message": FAILURE_MESSAGES[reason],
                "reason": reason,
                "retryable": bool(result.get("retryable")),
                "data": None,
            }
        return {
            "id": self.id,
            "job_id": self.job_id,
            "name": self.name,
            "result": result,
            "task": self.task,
            "user_id": self.user_id,
            "worker_id": self.worker_id,
            "worker_type": self.worker_type,
            "status": self.status,
            "last_run": self.last_run.isoformat() if self.last_run else None,
            "last_success": self.last_success.isoformat() if self.last_success else None,
        }

    @classmethod
    def _serialize_result(cls, result: Any) -> str:
        if result is None:
            return json.dumps(cls.DEFAULT_RESULT)
        if not isinstance(result, dict):
            result = {"message": "Task result was recorded", "reason": None, "retryable": False, "data": result}
        return json.dumps(cls._history_result(result))

    @staticmethod
    def _history_result(result: dict[str, Any]) -> dict[str, Any]:
        """Task readers may lack access to the Product render or the Story's image captions."""
        data = result.get("data")
        if not isinstance(data, dict):
            return result

        def without_captions(entry: Any) -> Any:
            if not isinstance(entry, dict) or not isinstance(output := entry.get("result"), dict):
                return entry
            changes = output.get("changes")
            if not isinstance(changes, dict) or "image_descriptions" not in changes:
                return entry
            changes = changes.copy()
            del changes["image_descriptions"]
            return {**entry, "result": {**output, "changes": changes}}

        data = data.copy()
        data.pop("render_result", None)
        if isinstance(stages := data.get("bot_stages"), list):
            data["bot_stages"] = [without_captions(stage) for stage in stages]
        # Standalone bots also include their output alongside the stages.
        return {**result, "data": without_captions(data)}

    @classmethod
    def get_failed(cls, task_id: str) -> "Task | None":
        return db.session.execute(db.select(cls).where(cls.job_id == task_id).where(cls.status == "FAILURE")).scalar()

    @classmethod
    def get_successful(cls, task_id: str) -> "Task | None":
        return db.session.execute(db.select(cls).where(cls.job_id == task_id).where(cls.status.in_(cls.SUCCESS_STATUSES))).scalar()

    @classmethod
    def get(cls, item_id: str | None) -> "Task | None":
        if item_id is None:
            return None
        lookup_id = str(item_id)
        if task := super().get(lookup_id):
            return task
        try:
            normalized_id = cls.normalize_uuid_id(item_id)
        except (TypeError, ValueError):
            normalized_id = None
        if normalized_id and normalized_id != lookup_id and (task := super().get(normalized_id)):
            return task
        if lookup_id:
            return cls.get_by_job_id(lookup_id)
        return None

    @classmethod
    def get_by_job_id(cls, job_id: str) -> "Task | None":
        return cls.get_first(db.select(cls).where(cls.job_id == job_id))

    @classmethod
    def get_user_tasks_for_api(cls, user_id: str, filters: UserTaskFilter) -> tuple[dict[str, Any], int]:
        return cls.get_completed_runs_for_api(filters, user_id=user_id)

    @classmethod
    def get_completed_runs_for_api(
        cls, filters: UserTaskFilter, user_id: str | None = None, offset: int | None = None
    ) -> tuple[dict[str, Any], int]:
        completed = cls.status.in_(cls.USER_TASK_TERMINAL_STATUSES)
        query = db.select(cls).where(cls.last_run.is_not(None))
        if user_id is not None:
            query = query.where(cls.user_id == user_id, completed | cls._running_import())
        else:
            query = query.where(completed, cls.task.is_distinct_from(cls.STORY_IMPORT))
        if isinstance(filters, TaskRunFilter):
            if filters.status:
                query = query.where(cls.status == filters.status)
            if filters.job_ids is not None:
                query = query.where(cls.job_id.in_(filters.job_ids))

        if filters.search:
            pattern = f"%{filters.search}%"
            query = query.where(
                or_(
                    cls.job_id.ilike(pattern),
                    cls.name.ilike(pattern),
                    cls.task.ilike(pattern),
                    cls.worker_id.ilike(pattern),
                    cls.worker_type.ilike(pattern),
                    cls.status.ilike(pattern),
                )
            )

        filter_args = filters.model_dump()

        count = cls.get_filtered_count(query)
        query = cls._add_paging_to_query(filter_args, query)
        if offset is not None:
            query = query.offset(offset)
        field, direction = filters.order.rsplit("_", 1)
        column = getattr(cls, field)
        if field == "worker_type":
            # Match the live-task merge's ordering on both PostgreSQL and SQLite.
            column = func.coalesce(column, "")
        # Locale collation must agree with Python before selecting the history window.
        collation = "C" if db.engine.dialect.name == "postgresql" else "BINARY"
        if field != "last_run":
            column = column.collate(collation)
        query = query.order_by(column.desc() if direction == "desc" else column.asc(), cls.id.collate(collation).desc())
        items = cls.get_filtered(query) or []
        return {"items": cls.to_list(items), "total_count": count}, 200

    @classmethod
    def get_latest_for_schedules(cls, schedule_specs: dict[str, tuple[str, str]]) -> dict[str, "Task"]:
        """Match legacy IDs and cron runs, returning one result per schedule."""
        if not schedule_specs:
            return {}

        schedules = (
            values(column("schedule_id", String), column("prefix", String), column("task_name", String))
            .data([(task_id, prefix, task_name) for task_id, (prefix, task_name) in schedule_specs.items()])
            .cte("schedules")
        )
        ranked = (
            select(
                schedules.c.schedule_id,
                cls.id.label("task_id"),
                func.row_number()
                .over(partition_by=schedules.c.schedule_id, order_by=(cls.last_run.desc(), cls.last_success.desc(), cls.job_id.desc()))
                .label("position"),
            )
            .select_from(schedules)
            .join(
                cls,
                (cls.task == schedules.c.task_name)
                & (
                    (cls.job_id == schedules.c.schedule_id)
                    | cls.job_id.startswith(schedules.c.schedule_id + "--")
                    | cls.job_id.like(schedules.c.prefix + "%")
                ),
            )
            .subquery()
        )
        query = select(ranked.c.schedule_id, cls).join(cls, cls.id == ranked.c.task_id).where(ranked.c.position == 1)
        return {schedule_id: task for schedule_id, task in db.session.execute(query)}

    @classmethod
    def get_latest_matching(
        cls,
        exact_ids: set[str] | None = None,
        prefixes: list[str] | None = None,
        task_name: str | None = None,
        worker_id: str | None = None,
    ) -> "Task | None":
        conditions: list[ColumnElement[bool]] = []

        exact_ids = {task_id for task_id in (exact_ids or set()) if task_id}
        prefixes = [prefix for prefix in (prefixes or []) if prefix]

        if exact_ids:
            conditions.append(cls.job_id.in_(exact_ids))
        conditions.extend(cls.job_id.like(f"{prefix}%") for prefix in prefixes)
        if worker_id:
            conditions.append(cls.worker_id == worker_id)

        if not conditions:
            return None

        stmt = db.select(cls).where(or_(*conditions))
        if task_name is not None:
            stmt = stmt.where(cls.task == task_name)

        stmt = stmt.order_by(cls.last_run.desc(), cls.last_success.desc(), cls.job_id.desc()).limit(1)
        return db.session.execute(stmt).scalars().first()

    @classmethod
    def get_failed_by_task(cls, task_type: str) -> int:
        """returns the number of tasks failed based on the task type which is determined by task"""
        stmt = db.select(func.count()).select_from(cls).where(cls.task.like(f"%{task_type}%")).where(cls.status == "FAILURE")
        return db.session.execute(stmt).scalar_one()

    @staticmethod
    def _sum_status_counts(task_stats: dict[str, dict[str, Any]]) -> dict[str, int]:
        successes = sum(int(stats.get("successes", 0) or 0) for stats in task_stats.values())
        warnings = sum(int(stats.get("warnings", 0) or 0) for stats in task_stats.values())
        failures = sum(int(stats.get("failures", 0) or 0) for stats in task_stats.values())
        total = successes + warnings + failures

        return {
            "successes": successes,
            "warnings": warnings,
            "failures": failures,
            "total": total,
            "success_pct": int((successes * 100) / total) if total else 0,
        }

    @classmethod
    def get_status_totals(cls) -> dict[str, int]:
        """Return overall outcome counts for current worker status."""
        return cls._sum_status_counts(cls.get_status_counts_by_task())

    @classmethod
    def get_admin_menu_badges(cls) -> dict[str, int]:
        """Return the failure counts needed for the admin sidebar badges."""
        from core.model.bot import Bot
        from core.model.osint_source import OSINTSource

        return {
            "osint_source": OSINTSource.get_current_failure_count(),
            "bot": Bot.get_current_failure_count(),
        }

    @classmethod
    def get_status_counts_by_task(
        cls,
        include_timestamps: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Return per-task execution stats grouped by worker type.

        Counts are based on the latest persisted result per worker identity so repeated
        runs of the same bot or OSINT source do not inflate the totals.
        """

        task_label = func.coalesce(cls.worker_type, cls.task)
        worker_key = func.coalesce(cls.worker_id, cls.id)
        group_filter = or_(cls.worker_type.is_not(None), cls.task.is_not(None))
        row_number = (
            func.row_number()
            .over(
                partition_by=(task_label, worker_key),
                order_by=(cls.last_run.desc(), cls.last_success.desc(), cls.id.desc()),
            )
            .label("row_number")
        )

        columns = [
            task_label.label("task_type"),
            worker_key.label("worker_key"),
            cls.status.label("status"),
            cls.worker_type.label("worker_type"),
            cls.worker_id.label("worker_id"),
            row_number,
        ]
        if include_timestamps:
            columns.extend(
                [
                    cls.last_run.label("last_run"),
                    cls.last_success.label("last_success"),
                ]
            )

        latest_rows = db.select(*columns).where(group_filter, cls.task.is_distinct_from(cls.STORY_IMPORT)).subquery()

        stmt_columns = [
            latest_rows.c.task_type,
            latest_rows.c.worker_key,
            latest_rows.c.status,
            latest_rows.c.worker_type,
            latest_rows.c.worker_id,
        ]
        if include_timestamps:
            stmt_columns.extend([latest_rows.c.last_run, latest_rows.c.last_success])

        stmt = db.select(*stmt_columns).where(latest_rows.c.row_number == 1).order_by(latest_rows.c.task_type, latest_rows.c.worker_key)

        results = db.session.execute(stmt).mappings().all()

        data: dict[str, dict[str, Any]] = {}
        seen_workers: dict[str, set[str]] = {}

        for row in results:
            task_type = row["task_type"]
            worker_key_value = row["worker_key"]
            if task_type not in data:
                entry: dict[str, Any] = {
                    "failures": 0,
                    "successes": 0,
                    "warnings": 0,
                    "success_pct": 0,
                    "total": 0,
                    "worker_type": row["worker_type"] or task_type,
                    "worker_id": row["worker_id"],
                }
                if include_timestamps:
                    entry["last_run"] = row["last_run"]
                    entry["last_success"] = row["last_success"]
                data[task_type] = entry
                seen_workers[task_type] = set()

            entry = data[task_type]
            if include_timestamps:
                current_last_run = entry.get("last_run")
                if row["last_run"] and (current_last_run is None or row["last_run"] > current_last_run):
                    entry["last_run"] = row["last_run"]

                current_last_success = entry.get("last_success")
                if row["last_success"] and (current_last_success is None or row["last_success"] > current_last_success):
                    entry["last_success"] = row["last_success"]

            if worker_key_value in seen_workers[task_type]:
                continue

            seen_workers[task_type].add(worker_key_value)
            if len(seen_workers[task_type]) == 1:
                entry["worker_id"] = row["worker_id"]
            elif entry.get("worker_id") != row["worker_id"]:
                entry["worker_id"] = None

            if row["status"] in cls.FAILURE_STATUSES:
                entry["failures"] += 1
            elif row["status"] == "WARNING":
                entry["warnings"] += 1
            elif row["status"] in cls.SUCCESS_STATUSES:
                entry["successes"] += 1

        for entry in data.values():
            failures = int(entry.get("failures") or 0)
            successes = int(entry.get("successes") or 0)
            warnings = int(entry.get("warnings") or 0)
            total = failures + successes + warnings
            entry["failures"] = failures
            entry["successes"] = successes
            entry["total"] = total
            entry["success_pct"] = int((successes * 100) / total) if total else 0
        return data

    @staticmethod
    def _build_task_status_badge(stats: dict[str, Any]) -> dict[str, str]:
        successes = int(stats.get("successes") or 0)
        warnings = int(stats.get("warnings") or 0)
        failures = int(stats.get("failures") or 0)
        total_runs = int(stats.get("total") or successes + warnings + failures)
        success_pct = int(stats.get("success_pct") or 0)

        if total_runs == 0:
            return {"variant": "ghost", "label": "No Runs"}
        if failures == 0:
            if warnings:
                return {"variant": "warning", "label": "Warning"}
            return {"variant": "success", "label": "All Success"}
        if failures == 1 and total_runs == 1:
            return {"variant": "warning", "label": "First Failure"}
        if success_pct >= 80:
            return {"variant": "warning", "label": "Mostly Success"}
        if failures <= 2:
            return {"variant": "warning", "label": "Some Failures"}
        return {"variant": "error", "label": "Many Failures"}

    @staticmethod
    def _serialize_timestamp(value: datetime | str | None) -> str | None:
        if value is None or isinstance(value, str):
            return value
        return value.isoformat()

    @classmethod
    def _format_task_stats(cls, raw_stats: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        formatted: dict[str, dict[str, Any]] = {}
        for task_name, stats in raw_stats.items():
            formatted_stats = stats.copy()
            formatted_stats["last_run"] = cls._serialize_timestamp(stats.get("last_run"))
            formatted_stats["last_success"] = cls._serialize_timestamp(stats.get("last_success"))

            formatted_stats["last_run_display"] = formatted_stats["last_run"]
            formatted_stats["last_success_display"] = formatted_stats["last_success"]
            formatted_stats["status_badge"] = cls._build_task_status_badge(formatted_stats)
            formatted[task_name] = formatted_stats
        return formatted

    @classmethod
    def get_task_statistics(cls) -> dict[str, Any]:
        """Return per-task stats along with overall totals."""

        raw_task_stats = cls.get_status_counts_by_task(include_timestamps=True)
        task_stats = cls._format_task_stats(raw_task_stats)
        totals = cls._sum_status_counts(raw_task_stats)

        return {
            "task_stats": task_stats,
            "totals": {
                "successes": totals["successes"],
                "warnings": totals["warnings"],
                "failures": totals["failures"],
                "overall_success_rate": totals["success_pct"],
            },
        }

    @classmethod
    def delete_older_than_last_run(cls, cutoff: datetime) -> int:
        result = db.session.execute(
            db.delete(cls).where(
                or_(cls.last_run < cutoff, cls.last_run.is_(None)),
                or_(cls.task.is_distinct_from(cls.STORY_IMPORT), cls.status.is_distinct_from("RUNNING")),
            )
        )
        db.session.commit()
        return int(getattr(result, "rowcount", 0) or 0)
