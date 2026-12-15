"""PostgreSQL storage and ranking for HRAG chunk embeddings."""

import json

from models.hrag import ChunkEmbedding
from sqlalchemy import Select, func, select, text
from sqlalchemy import cast as sql_cast

from core.managers.db_manager import db
from core.model.hrag import Vector, chunk_embeddings


# Positive answers only: Core creates the table at startup, and installing pgvector needs a restart.
_vector_tables: set[str] = set()


def vectors_supported() -> bool:
    """Chunk vectors need PostgreSQL with pgvector and the table Core creates at startup."""
    if db.engine.dialect.name != "postgresql":
        return False
    url = db.engine.url.render_as_string(hide_password=True)
    if url not in _vector_tables:
        with db.engine.connect() as conn:
            if not conn.scalar(text("SELECT to_regclass('news_item_chunk_embedding') IS NOT NULL")):
                return False
        _vector_tables.add(url)
    return True


def save_chunks(index_id: str, chunks: list[ChunkEmbedding]):
    if not vectors_supported():
        return
    db.session.execute(text("DELETE FROM news_item_chunk_embedding WHERE index_id = :id"), {"id": index_id})
    if chunks:
        db.session.execute(
            text("""INSERT INTO news_item_chunk_embedding (index_id, chunk_index, start_offset, end_offset, embedding)
            VALUES (:id, :index, :start, :end, CAST(:vector AS vector))"""),
            [
                {"id": index_id, "index": index, "start": chunk.start, "end": chunk.end, "vector": json.dumps(chunk.embedding)}
                for index, chunk in enumerate(chunks)
            ],
        )


def ranked_chunk_query(vector: list[float], candidate_indexes: Select, per_item: int):
    """Stream candidates in distance order with the source fingerprint used for that ranking."""
    indexes = candidate_indexes.subquery()
    chunks = chunk_embeddings.c
    distance = chunks.embedding.op("<=>")(sql_cast(json.dumps(vector), Vector()))
    ranked = (
        select(
            chunks.index_id,
            chunks.chunk_index,
            indexes.c.fingerprint,
            distance.label("distance"),
            func.row_number().over(partition_by=chunks.index_id, order_by=(distance, chunks.chunk_index)).label("item_rank"),
        )
        .join(indexes, indexes.c.id == chunks.index_id)
        .subquery()
    )
    return (
        select(ranked.c.index_id, ranked.c.chunk_index, ranked.c.fingerprint)
        .where(ranked.c.item_rank <= per_item)
        .order_by(ranked.c.distance, ranked.c.index_id, ranked.c.chunk_index)
    )
