"""RQ-style suspension scoped to one queue. Redis is disposable, so missing state is unknown."""

from pydantic import BaseModel, ConfigDict


class QueueState(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    stopped: bool
    resumed_at: float

    def job_id(self, base_id: str) -> str:
        # RQ stores queued references by ID. Reusing an old ID would replace its stop generation.
        return f"{base_id}--{round(self.resumed_at * 1_000_000):020d}" if self.resumed_at else base_id


def suspension_key(queue_name: str) -> str:
    return f"taranis:queue:{queue_name}:suspension"


def read_queue_state(connection, queue_name: str) -> QueueState | None:
    value = connection.get(suspension_key(queue_name))
    return QueueState.model_validate_json(value) if value is not None else None


def watch_queue_state(pipeline, queue_name: str, *other_keys: str) -> QueueState | None:
    pipeline.watch(suspension_key(queue_name), *other_keys)
    return read_queue_state(pipeline, queue_name)


def write_queue_state(connection, queue_name: str, state: QueueState | None) -> None:
    key = suspension_key(queue_name)
    if state is None:
        connection.delete(key)
    else:
        connection.set(key, state.model_dump_json())
