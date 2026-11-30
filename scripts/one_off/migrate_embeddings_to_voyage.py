"""
Re-embed every document in the collection with the configured embedding model.

Changing embedding provider invalidates every vector already stored. The width
happens to be unchanged, but the numbers mean something different: a query
embedded by the new model and a document embedded by the old one are not
comparable, so search returns noise for whatever has not been rewritten yet.
Until this finishes, the collection is a mixture and retrieval is unreliable.

The rewrite happens in place. The new model returns vectors of the same 1024
dimensions the old one did, so the collection accepts them and nothing has to
be copied into a second collection, which matters on a free storage tier.

Every document is stamped with the model that produced its vector, so an
interrupted run resumes where it stopped rather than paying for the whole
collection again. Run the recent buckets first with --days: those are the ones
search actually reads, so migrating them before the long tail keeps the window
of mixed results short.

    python scripts/one_off/migrate_embeddings_to_voyage.py --days 7 --dry-run
    python scripts/one_off/migrate_embeddings_to_voyage.py --limit 50
    python scripts/one_off/migrate_embeddings_to_voyage.py --days 7
    python scripts/one_off/migrate_embeddings_to_voyage.py

The last form walks the whole collection. At 26k documents and the rate limits
of an embedding account with no payment method it takes a few hours, so run it
somewhere it will not be interrupted, or in --days slices.
"""

import argparse
from datetime import datetime, timezone
import logging
import time

from dotenv import load_dotenv

from config import chroma_configuration, embeddings_configuration
from src.core.chroma_database import (
    EMBEDDING_MODEL_KEY,
    ChromaDatabase,
    CustomEmbedder,
    estimate_tokens,
)
from scripts.db_population.backfill_topics import recent_buckets


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("migrate_embeddings")
logger.setLevel(logging.INFO)
logging.getLogger("chromadb").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

# Chroma rejects a get() or an update() over 300 rows.
PAGE_SIZE = 300


class Progress:
    """Count what has been rewritten and say how long the rest will take."""

    def __init__(self, total: int):
        self.total = total
        self.done = 0
        self.skipped = 0
        self.tokens = 0
        self.started_at = time.monotonic()

    def record(self, written: int, tokens: int) -> None:
        self.done += written
        self.tokens += tokens

    def report(self) -> str:
        elapsed = max(time.monotonic() - self.started_at, 1e-9)
        rate = self.done / elapsed
        remaining = max(self.total - self.done - self.skipped, 0)
        eta = f"{remaining / rate / 60:.0f} min" if rate > 0 and remaining else "done"
        return (
            f"{self.done} re-embedded, {self.skipped} already current, "
            f"{remaining} to go (~{eta}, {self.tokens / 1000:.0f}k tokens so far)"
        )


def fetch_page(collection, offset: int, bucket: str = None) -> list:
    """One page of documents with their text and metadata, oldest id order."""
    where = {"ingestion_date": bucket} if bucket else None
    batch = collection.get(
        where=where,
        include=["metadatas", "documents"],
        limit=PAGE_SIZE,
        offset=offset,
    )
    ids = batch.get("ids") or []
    return list(zip(ids, batch["documents"], batch["metadatas"]))


def migrate_page(collection, embedder, records: list, progress: Progress, dry_run: bool) -> int:
    """
    Re-embed the documents on this page that are not on the new model yet.

    Returns how many were written. A document with no text is left alone: there
    is nothing to embed, and its vector is as meaningless after the migration
    as it was before.
    """
    pending = [
        (doc_id, text, metadata)
        for doc_id, text, metadata in records
        if (text or "").strip()
        and metadata.get(EMBEDDING_MODEL_KEY) != embedder.model
    ]
    progress.skipped += len(records) - len(pending)
    if not pending:
        return 0

    texts = [text for _, text, _ in pending]
    tokens = sum(estimate_tokens(text) for text in texts)
    if dry_run:
        progress.record(0, 0)
        logger.info(f"would re-embed {len(pending)} documents (~{tokens} tokens)")
        return 0

    vectors = embedder(texts)
    if len(vectors) != len(texts):
        # Writing a partial page would leave documents whose stamp says they are
        # migrated while their vector is not. Skip the page; the next run
        # retries it, because nothing was stamped.
        logger.error(f"got {len(vectors)} vectors for {len(texts)} texts; page skipped")
        return 0

    collection.update(
        ids=[doc_id for doc_id, _, _ in pending],
        embeddings=vectors,
        metadatas=[
            {**metadata, EMBEDDING_MODEL_KEY: embedder.model} for _, _, metadata in pending
        ],
    )
    progress.record(len(pending), tokens)
    return len(pending)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--days",
        type=int,
        default=None,
        help="Only the ingestion buckets of the last N days, newest first. "
        "Omit to walk the whole collection.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Stop after re-embedding this many documents, to try it out first.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Report what would change without writing to the database.",
    )
    args = parser.parse_args()

    chroma_db = ChromaDatabase(collection_name=chroma_configuration["collection_name"])
    collection = chroma_db.collection
    embedder = CustomEmbedder(input_type="document")

    total = collection.count()
    logger.info(
        f"collection {chroma_configuration['collection_name']}: {total} documents\n"
        f"target model: {embedder.model} "
        f"({embeddings_configuration['dimensions']} dimensions)"
    )
    progress = Progress(total)

    # Newest buckets first: those are the ones the API's time window reads, so
    # search recovers there first instead of last.
    buckets = list(reversed(recent_buckets(args.days))) if args.days else [None]

    for bucket in buckets:
        offset = 0
        while True:
            records = fetch_page(collection, offset=offset, bucket=bucket)
            if not records:
                break
            migrate_page(collection, embedder, records, progress, args.dry_run)
            logger.info(f"{bucket or 'collection'} @{offset}: {progress.report()}")

            if args.limit and progress.done >= args.limit:
                logger.info(f"reached the --limit of {args.limit} documents; stopping")
                logger.info(progress.report())
                return
            if len(records) < PAGE_SIZE:
                break
            offset += PAGE_SIZE

    finished_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    logger.info(f"finished at {finished_at}: {progress.report()}")


if __name__ == "__main__":
    main()
