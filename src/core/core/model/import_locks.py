"""Reserve identities before looking up rows which another transaction may still create."""

from collections.abc import Iterable
from hashlib import blake2s

from models.assess import NewsItem, canonical_import_id
from pydantic import ValidationError
from sqlalchemy import text

from core.managers.db_manager import db


def _reserve(namespace: int, keys: Iterable[str]) -> None:
    # Bounded buckets keep large imports within PostgreSQL's shared lock table. Collisions only serialize unrelated work.
    buckets = {int.from_bytes(blake2s(key.encode(), digest_size=4).digest()) % 1024 for key in keys}
    if buckets:
        db.session.execute(
            text(
                "SELECT pg_advisory_xact_lock(:namespace, bucket) FROM unnest(CAST(:buckets AS integer[])) AS locks(bucket) ORDER BY bucket"
            ),
            {"namespace": namespace, "buckets": list(buckets)},
        )


def reserve_import_destination(story_id: str | None) -> None:
    if story_id and db.engine.dialect.name == "postgresql":
        _reserve(1, [canonical_import_id(story_id)])


def reserve_article_identities(items: Iterable[NewsItem | dict], additional_hash: str | None = None) -> None:
    if db.engine.dialect.name != "postgresql":
        return
    keys = {f"hash:{additional_hash}"} if additional_hash else set()
    for item in items:
        if not isinstance(item, NewsItem):
            try:
                item = NewsItem.from_input(item)
            except ValidationError:
                # The editor or importer reports invalid input before performing writes.
                continue
        if article_id := item.import_id:
            keys.add(f"id:{article_id}")
        if item.hash:
            keys.add(f"hash:{item.hash}")
        # A titleless import matches any title with the same URL, or any linkless article with the same body.
        if item.link:
            keys.add(f"url:{item.link}")
        elif item.content:
            keys.add(f"body:{item.content}")
    _reserve(2, keys)
