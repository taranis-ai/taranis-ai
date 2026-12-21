"""Short-lived, sequential files shared by Core and RQ through their binary Redis connection."""

from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from hashlib import sha256
from re import fullmatch
from secrets import token_urlsafe
from time import time
from typing import Any, Literal, Self
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from models.task import TaskSubmission, UserTask, UserTaskResult


PART_SIZE = 8_000_000
SLOTS = "taranis:transfers"
TOKEN_HEADER = "X-Transfer-Token"


def is_transfer_id(value: str) -> bool:
    return fullmatch(r"transfer-[0-9a-f]{32}", value) is not None


def save_transfer_result(redis, submission: TaskSubmission, ttl: int, release: "FileTransfer | None" = None) -> None:
    """Keep one public receipt per transfer. A late failure cannot replace a committed import."""
    index = f"taranis:transfer-results:{submission.user_id}"
    key = f"{index}:{submission.id}"
    task = UserTask(
        id=submission.id,
        job_id=submission.id,
        task=submission.task,
        name=submission.name,
        status=submission.status,
        last_run=datetime.now(UTC).replace(tzinfo=None),
        result=UserTaskResult.model_validate(submission.result, from_attributes=True),
    )

    def record(pipe):
        pipe.set(key, task.model_dump_json(), ex=ttl, nx=task.status != "SUCCESS")
        pipe.zadd(index, {key: time() + ttl})
        pipe.zremrangebyscore(index, "-inf", time())
        pipe.expire(index, ttl)

    if release:
        # A stale cleanup must not publish a failure for a file that has since finished.
        release.delete(redis, record)
        return
    with redis.pipeline() as pipe:
        record(pipe)
        pipe.execute()


def transfer_results(redis, owner: str) -> Iterator[UserTask]:
    keys = redis.zrangebyscore(f"taranis:transfer-results:{owner}", time(), "+inf")
    if keys:
        for raw in redis.mget(keys):
            if raw:
                yield UserTask.model_validate_json(raw)


def transfer_result(redis, owner: str, job_id: str) -> UserTask | None:
    raw = redis.get(f"taranis:transfer-results:{owner}:{job_id}")
    return UserTask.model_validate_json(raw) if raw else None


class TransferError(Exception):
    def __init__(self, message: str, status: int = 409):
        self.public_message = message
        self.status = status
        super().__init__(message)


class UploadSize(BaseModel):
    size: int = Field(strict=True, gt=0)
    reservation: UUID | None = None

    @classmethod
    def checked(cls, payload: object, request_limit: int | None) -> Self:
        try:
            upload = cls.model_validate(payload)
        except ValidationError:
            raise TransferError("Invalid upload request. Select a nonempty file.", 400) from None
        if request_limit is not None and min(upload.size, PART_SIZE) > request_limit:
            raise TransferError("The server request limit is too small for this upload.", 413)
        return upload


class FileTransfer(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    owner: str
    purpose: str
    worker_token: str = Field(default_factory=token_urlsafe, repr=False)
    expires: int
    limit: int
    expected: int | None = None
    options: dict = Field(default_factory=dict)
    state: Literal["writing", "ready", "processing"] = "writing"
    updated_at: float = Field(default_factory=time)
    revision: int = 0
    size: int = 0
    checksums: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"taranis:transfer:{self.id}"

    @classmethod
    def begin(
        cls, redis, owner: str, purpose: str, limit: int, slots: int, ttl: int, expected: int | None = None, options=None, enqueue=None
    ) -> Self:
        if expected is not None and not 0 < expected <= limit:
            raise TransferError(f"File size must be between 1 and {limit} bytes.", 413)
        now = int(time())
        file = cls(
            id=f"transfer-{uuid4().hex}",
            owner=owner,
            purpose=purpose,
            expires=now + ttl,
            limit=limit,
            expected=expected,
            options=options or {},
        )

        def reserve(pipe):
            active = list(cls.active(pipe))
            if expected is not None:
                uploads = [f for f in active if f.owner == owner and f.expected is not None]
                if reservation := file.options.get("reservation"):
                    for other in uploads:
                        if other.purpose == purpose and other.options.get("reservation") == reservation:
                            if other.expected != expected:
                                raise TransferError("Upload size changed.")
                            return other
                if len(uploads) >= max(1, slots - 1):
                    raise TransferError("Finish or discard an existing upload before starting another.", 429)
            if len(active) >= slots:
                raise TransferError("Temporary file storage is full. Remove an export or try again later.", 429)
            pipe.multi()
            pipe.zremrangebyscore(SLOTS, "-inf", now)
            pipe.zadd(SLOTS, {file.id: file.expires})
            pipe.expireat(SLOTS, max(f.expires for f in [file, *active]))
            pipe.hset(file.key, "meta", file.model_dump_json())
            pipe.expireat(file.key, file.expires)
            if enqueue:
                enqueue(file, pipe)
            return file

        return redis.transaction(reserve, SLOTS, value_from_callable=True)

    @classmethod
    def get(cls, redis, file_id: str, purpose: str, owner: str | None = None) -> Self:
        raw = redis.hget(f"taranis:transfer:{file_id}", "meta")
        file = cls.model_validate_json(raw) if raw else None
        if not file or file.purpose != purpose or (owner is not None and file.owner != owner):
            raise TransferError("File unavailable or expired.", 404)
        return file

    @classmethod
    def active(cls, redis, owner: str | None = None) -> Iterator[Self]:
        """Only inspect metadata for the bounded set of active files."""
        for file_id in redis.zrangebyscore(SLOTS, int(time()) + 1, "+inf"):
            raw = redis.hget(f"taranis:transfer:{file_id.decode()}", "meta")
            file = cls.model_validate_json(raw) if raw else None
            if file and (owner is None or file.owner == owner):
                yield file

    def _save(
        self, redis, changes: dict, part: bytes | None = None, enqueue: Callable[[Any], None] | None = None, *, drop_parts: bool = False
    ) -> Self:
        updated = self.model_copy(update={**changes, "revision": self.revision + 1, "updated_at": time()})

        def save(pipe):
            current = self.get(pipe, self.id, self.purpose, self.owner)
            if current.revision != self.revision:
                raise TransferError("File changed. Refresh its status and retry.")
            pipe.multi()
            mapping = {"meta": updated.model_dump_json().encode()}
            if part is not None:
                mapping[f"part:{len(self.checksums)}"] = part
            if drop_parts:
                pipe.unlink(self.key)
            pipe.hset(self.key, mapping=mapping)
            if drop_parts:
                pipe.expireat(self.key, updated.expires)
                pipe.zadd(SLOTS, {self.id: updated.expires})
                pipe.expireat(SLOTS, updated.expires, gt=True)
            if enqueue:
                enqueue(pipe)

        redis.transaction(save, self.key)
        return updated

    def append(self, redis, index: int, part: bytes) -> Self:
        digest = sha256(part).hexdigest()
        if 0 <= index < len(self.checksums) and self.checksums[index] == digest:
            return self
        if self.state != "writing" or index != len(self.checksums) or self.size != index * PART_SIZE:
            raise TransferError("Unexpected or conflicting file part.")
        size = self.size + len(part)
        if not part or len(part) > PART_SIZE or size > self.limit or (self.expected and size > self.expected):
            raise TransferError("File or part exceeds its size limit.", 413)
        if self.expected and size < self.expected and len(part) != PART_SIZE:
            raise TransferError("Incomplete file part.")
        return self._save(redis, {"checksums": (*self.checksums, digest), "size": size}, part)

    def write(self, redis, chunks: Iterable[bytes]) -> Self:
        """Pack variable-sized output into fixed parts without buffering the file."""
        file = self
        buffer = bytearray()
        for chunk in chunks:
            view = memoryview(chunk)
            while view:
                take = min(len(view), PART_SIZE - len(buffer))
                buffer.extend(view[:take])
                view = view[take:]
                if len(buffer) == PART_SIZE:
                    file = file.append(redis, len(file.checksums), bytes(buffer))
                    buffer.clear()
        if buffer:
            file = file.append(redis, len(file.checksums), bytes(buffer))
        return file

    def finish(self, redis, enqueue: Callable[[Any], None] | None = None) -> Self:
        if self.state != "writing" or not self.size or (self.expected is not None and self.size != self.expected):
            raise TransferError("File is incomplete or already finished.")
        return self._save(redis, {"state": "ready"}, enqueue=enqueue)

    def claim(self, redis, options: dict | None = None) -> Self:
        if self.state != "ready":
            raise TransferError("File is incomplete or already claimed.")
        return self._save(redis, {"state": "processing", "options": self.options | (options or {})})

    def release_parts(self, redis, ttl: int, **options) -> Self:
        """Give recovery a full TTL without extending the lifetime of the bytes."""
        if self.state != "processing" or not self.size:
            raise TransferError("File is not claimed or already consumed.")
        changes = {"options": self.options | options, "expires": int(time()) + ttl, "size": 0, "checksums": ()}
        return self._save(redis, changes, drop_parts=True)

    @property
    def pending_work(self) -> bool:
        return self.state == ("ready" if self.expected is not None else "writing")

    def parts(self, redis, start: int = 0, stop: int | None = None) -> Iterator[bytes]:
        if self.state == "writing":
            raise TransferError("File is incomplete.")
        end = self.size if stop is None else stop
        if not 0 <= start <= end <= self.size:
            raise TransferError("Invalid byte range.", 416)
        for index in range(start // PART_SIZE, (end + PART_SIZE - 1) // PART_SIZE):
            part = redis.hget(self.key, f"part:{index}")
            if not part or sha256(part).hexdigest() != self.checksums[index]:
                raise TransferError("File unavailable or damaged.", 410)
            offset = index * PART_SIZE
            yield part[max(0, start - offset) : end - offset]

    def delete(self, redis, finalize: Callable[[Any], None] | None = None) -> None:
        def remove(pipe):
            if self.get(pipe, self.id, self.purpose, self.owner).revision != self.revision:
                raise TransferError("File changed. Refresh its status and retry.")
            pipe.multi()
            if finalize:
                finalize(pipe)
            pipe.unlink(self.key)
            pipe.zrem(SLOTS, self.id)

        redis.transaction(remove, self.key)
