import os
import uuid
from typing import Dict, Iterator, List, Optional
from dotenv import load_dotenv

import voyageai
from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from src.models.vector_models import VectorDoc
from src.utils.rate_limit import embeddings_limiter
from config import vector_configuration, embeddings_configuration

# Stamped on every document as it is embedded. A collection that does not record
# which model produced its vectors is how a change of provider becomes invisible:
# the numbers keep their shape and the queries keep returning rows, they just
# stop meaning anything. One field per document makes that answerable by looking.
EMBEDDING_MODEL_KEY = "embedding_model"

# Characters per token, used only to size a batch before sending it. The real
# count comes back in the response; this just has to be close enough to keep a
# request inside the per-minute token allowance, so it errs on the small side.
CHARS_PER_TOKEN = 3.5

# Qdrant requires integer or UUID point ids, so the document's SHA-256 hex id
# cannot travel through as-is. The first 128 bits of the hash are kept — still
# plenty of collision resistance for a corpus of this size — and formatted as a
# UUID string, which also parses back to the same UUID on every read.
_DOC_TEXT_KEY = "document"

# The payload fields the pipelines filter on. Qdrant rejects a range query on an
# un-indexed field, and equality queries on an un-indexed field have to scan the
# whole collection; creating the index at startup is idempotent, so a running
# collection is left alone.
INDEXED_FIELDS = {
    "url": models.PayloadSchemaType.KEYWORD,
    "source": models.PayloadSchemaType.KEYWORD,
    "topic": models.PayloadSchemaType.KEYWORD,
    "trend": models.PayloadSchemaType.KEYWORD,
    "ingestion_date": models.PayloadSchemaType.KEYWORD,
    "timestamp": models.PayloadSchemaType.FLOAT,
}


def estimate_tokens(text: str) -> int:
    """A cheap upper-ish estimate of what a text will cost to embed."""
    return max(1, int(len(text or "") / CHARS_PER_TOKEN))


def batch_by_tokens(texts: List[str], max_tokens: int) -> List[List[str]]:
    """
    Split texts into batches no single one of which blows the token allowance.

    A text that is over the allowance on its own still goes out alone: the
    provider truncates it at the model's context length, which is the same
    outcome as before and better than dropping the document.
    """
    batches: List[List[str]] = []
    current: List[str] = []
    current_tokens = 0
    for text in texts:
        tokens = estimate_tokens(text)
        if current and current_tokens + tokens > max_tokens:
            batches.append(current)
            current, current_tokens = [], 0
        current.append(text)
        current_tokens += tokens
    if current:
        batches.append(current)
    return batches


class CustomEmbedder:
    """
    Embed text with Voyage.

    Voyage is asymmetric: it prefixes a document and a query differently, and a
    query embedded as a document retrieves worse. `input_type` picks the side.
    The default embeds documents, which is what the collection stores and what
    the category prototypes are compared against; `VectorDatabase` keeps a
    second instance for the query side.
    """

    def __init__(self, input_type: str = "document"):
        self.client = voyageai.Client(
            api_key=os.getenv("VOYAGE_API_KEY"),
            base_url=embeddings_configuration["endpoint"],
            # Transient network failures only. A 429 is left to the limiter,
            # which paces the next call instead of hammering the same one.
            max_retries=2,
        )
        self.model = embeddings_configuration["model"]
        self.dimensions = embeddings_configuration["dimensions"]
        self.input_type = input_type

    def __call__(self, texts) -> List[List[float]]:
        if isinstance(texts, str):
            texts = [texts]

        texts = list(texts)
        if not texts:
            return []

        embeddings: List[List[float]] = []
        for batch in batch_by_tokens(texts, embeddings_configuration["max_batch_tokens"]):
            tokens = sum(estimate_tokens(text) for text in batch)
            response = embeddings_limiter.call(
                lambda batch=batch: self.client.embed(
                    batch,
                    model=self.model,
                    input_type=self.input_type,
                    output_dimension=self.dimensions,
                ),
                description=f"{len(batch)} {self.input_type} embeddings",
                tokens=tokens,
            )
            embeddings.extend(list(vector) for vector in response.embeddings)
        return embeddings


def _to_qdrant_id(doc_id) -> str:
    """
    Accept either a SHA-256 hex id or a UUID string, return a UUID.

    Documents built in-process carry the 64-character SHA-256 their text hashes
    to; documents read back from the collection return the UUID that the hash
    was folded into. An update may be given either, so the conversion has to be
    idempotent on a UUID and deterministic on a hash.
    """
    text = str(doc_id)
    if "-" in text:
        return text
    return str(uuid.UUID(text[:32]))


def _to_qdrant_filter(where_filter: Optional[Dict]) -> Optional[models.Filter]:
    """
    Translate a Mongo-style filter dict into a Qdrant Filter.

    Supports the operators the pipelines actually use: direct equality, nested
    `$and`, and `$gte`/`$lte`/`$gt`/`$lt` ranges. An unsupported operator fails
    loudly rather than silently returning the whole collection.
    """
    if not where_filter:
        return None
    conditions = _flatten_conditions(where_filter)
    if not conditions:
        return None
    return models.Filter(must=conditions)


def _flatten_conditions(clause: Dict) -> List:
    if "$and" in clause:
        collected = []
        for inner in clause["$and"]:
            collected.extend(_flatten_conditions(inner))
        return collected
    conditions = []
    for key, value in clause.items():
        if isinstance(value, dict):
            range_kwargs = {}
            for op, bound in value.items():
                if op == "$gte":
                    range_kwargs["gte"] = bound
                elif op == "$lte":
                    range_kwargs["lte"] = bound
                elif op == "$gt":
                    range_kwargs["gt"] = bound
                elif op == "$lt":
                    range_kwargs["lt"] = bound
                else:
                    raise ValueError(
                        f"Unsupported filter operator {op!r} on field {key!r}"
                    )
            conditions.append(
                models.FieldCondition(key=key, range=models.Range(**range_kwargs))
            )
        else:
            conditions.append(
                models.FieldCondition(key=key, match=models.MatchValue(value=value))
            )
    return conditions


def _point_to_dict(point) -> Dict:
    payload = dict(point.payload or {})
    document = payload.pop(_DOC_TEXT_KEY, "")
    return {"id": str(point.id), "document": document, "metadata": payload}


def _points_to_batch(points, include: Optional[List[str]]) -> Dict:
    """
    Repack a list of Qdrant points as the dict shape the callers already know.

    The shape is deliberately the same the Chroma `get()` returned — ids,
    documents, metadatas, embeddings — so the existing pagination and filter
    logic stays unchanged. `include` lists which of those four columns to fill;
    anything not asked for comes back as an empty list, matching Chroma.
    """
    include = set(include or ["metadatas", "documents"])
    batch = {"ids": [], "metadatas": [], "documents": [], "embeddings": []}
    for point in points:
        payload = dict(point.payload or {})
        document = payload.pop(_DOC_TEXT_KEY, "")
        batch["ids"].append(str(point.id))
        if "metadatas" in include:
            batch["metadatas"].append(payload)
        if "documents" in include:
            batch["documents"].append(document)
        if "embeddings" in include:
            batch["embeddings"].append(list(point.vector) if point.vector is not None else [])
    return batch


class VectorDatabase:
    PAGE_SIZE = 300

    def __init__(self, collection_name: str):
        self.collection_name = collection_name
        self.client = QdrantClient(
            url=os.getenv("QDRANT_URL"),
            api_key=os.getenv("QDRANT_API_KEY"),
            timeout=60,
        )
        self.embedder = CustomEmbedder(input_type="document")
        # Queries are embedded on the query side of the model, so they cannot go
        # through the document embedder.
        self.query_embedder = CustomEmbedder(input_type="query")
        self._ensure_collection()

    def _ensure_collection(self) -> None:
        """
        Make sure the collection and its payload indexes exist.

        Both operations are idempotent: a collection that already has the right
        shape is left alone, and a payload index that already exists is a 400
        from Qdrant that we swallow. That way a fresh environment bootstraps on
        the first call and an existing one keeps running untouched.
        """
        if not self.client.collection_exists(self.collection_name):
            self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=models.VectorParams(
                    size=self.embedder.dimensions,
                    distance=models.Distance.COSINE,
                ),
            )
        for field, schema in INDEXED_FIELDS.items():
            try:
                self.client.create_payload_index(
                    collection_name=self.collection_name,
                    field_name=field,
                    field_schema=schema,
                )
            except UnexpectedResponse:
                pass

    def _stamped(self, metadata: Dict) -> Dict:
        """Record which model produced the vector stored beside this metadata."""
        return {**metadata, EMBEDDING_MODEL_KEY: self.embedder.model}

    def add_documents(self, documents: List[VectorDoc]) -> None:
        if not documents:
            return
        texts = [d.document for d in documents]
        vectors = self.embedder(texts)
        points = [
            models.PointStruct(
                id=_to_qdrant_id(doc.id),
                vector=vector,
                payload={_DOC_TEXT_KEY: doc.document, **self._stamped(doc.metadata.to_dict())},
            )
            for doc, vector in zip(documents, vectors)
        ]
        self.client.upsert(collection_name=self.collection_name, points=points)

    def add_document(self, doc: VectorDoc) -> None:
        self.add_documents([doc])

    def update_documents(
        self,
        ids: List[str],
        metadatas: Optional[List[Dict]] = None,
        documents: Optional[List[str]] = None,
        embeddings: Optional[List[List[float]]] = None,
    ) -> None:
        """
        Update the payload (and optionally the text and vector) of existing points.

        When `embeddings` is given, the point is rewritten in full via upsert so
        text, vector and model stamp always move together — that is how
        re-embedding keeps the collection internally consistent. When only
        `metadatas` changes, each point's payload is merged (Qdrant's own
        `set_payload` semantics), so writing `{"topic": "..."}` adds that key
        without erasing url/title/excerpt.
        """
        if not ids:
            return
        qids = [_to_qdrant_id(doc_id) for doc_id in ids]

        if embeddings is not None:
            points = []
            for idx, (qid, vector) in enumerate(zip(qids, embeddings)):
                payload = dict(metadatas[idx]) if metadatas else {}
                if documents is not None:
                    payload[_DOC_TEXT_KEY] = documents[idx]
                points.append(models.PointStruct(id=qid, vector=vector, payload=payload))
            self.client.upsert(collection_name=self.collection_name, points=points)
            return

        if metadatas is None:
            return

        # One SetPayloadOperation per point, sent in one HTTP call. Qdrant has
        # no "different payload for each of N points" primitive, but batching
        # the ops keeps the round trip count at one.
        operations = [
            models.SetPayloadOperation(
                set_payload=models.SetPayload(payload=metadatas[idx], points=[qid])
            )
            for idx, qid in enumerate(qids)
        ]
        self.client.batch_update_points(
            collection_name=self.collection_name, update_operations=operations
        )

    def search(
        self, query: str, top_k: int = 5, where_filter: Optional[Dict] = None
    ) -> List[Dict]:
        qfilter = _to_qdrant_filter(where_filter)
        query_vector = self.query_embedder([query])[0]
        result = self.client.query_points(
            collection_name=self.collection_name,
            query=query_vector,
            limit=top_k,
            query_filter=qfilter,
            with_payload=True,
        )
        return [_point_to_dict(point) for point in result.points]

    def search_with_filter(
        self,
        where_filter: Optional[Dict] = None,
        limit: Optional[int] = None,
        include: Optional[List[str]] = None,
    ) -> Dict:
        """
        Return up to `limit` documents matching `where_filter` in one scroll.

        For bulk reads larger than a single page, use `iterate_all`: Qdrant's
        scroll is cursor-based, so paging by integer offset is not what the API
        is built for, and a cursor-aware iterator is the honest shape.
        """
        qfilter = _to_qdrant_filter(where_filter)
        with_vectors = include is not None and "embeddings" in include
        points, _ = self.client.scroll(
            collection_name=self.collection_name,
            scroll_filter=qfilter,
            limit=limit or self.PAGE_SIZE,
            with_payload=True,
            with_vectors=with_vectors,
        )
        return _points_to_batch(points, include)

    def iterate_all(
        self, where_filter: Optional[Dict] = None, include: Optional[List[str]] = None
    ) -> Iterator[Dict]:
        """Yield pages of records until the filter is exhausted."""
        qfilter = _to_qdrant_filter(where_filter)
        with_vectors = include is not None and "embeddings" in include
        next_offset = None
        while True:
            points, next_offset = self.client.scroll(
                collection_name=self.collection_name,
                scroll_filter=qfilter,
                limit=self.PAGE_SIZE,
                offset=next_offset,
                with_payload=True,
                with_vectors=with_vectors,
            )
            if points:
                yield _points_to_batch(points, include)
            if next_offset is None:
                break

    def list_collections(self) -> list:
        try:
            collections = self.client.get_collections()
            return [collection.name for collection in collections.collections]
        except Exception as e:
            print(f"Failed to list collections: {e}")
            return []

    def delete_collection(self, collection_name: str) -> None:
        try:
            self.client.delete_collection(collection_name)
            print(f"Collection '{collection_name}' deleted successfully.")
        except Exception as e:
            print(f"Failed to delete collection '{collection_name}': {e}")


if __name__ == "__main__":
    load_dotenv()
    db = VectorDatabase(collection_name=vector_configuration["collection_name"])
    print(db.list_collections())
