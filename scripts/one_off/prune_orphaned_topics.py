"""
Drop the topic history that no longer has articles behind it.

Two separate leftovers, both safe to remove only because nothing reads them any
more, and both pruned from MongoDB alone: the Chroma collections are untouched.

* Pre-taxonomy categories. Before the canonical taxonomy, the enricher invented
  a free-form topic per cluster, which left hundreds of documents in the topics
  collection with names like 'glory', 'eros' or '**heritage**'. The enricher
  already stops counting new days against them, but the API filters by date
  rather than by taxonomy, so they still surface whenever an old range is asked
  for. Only the canonical categories are kept; they are never deleted, because
  their descriptions are written once with $setOnInsert and dropping one would
  cost a round of LLM calls and translations to rebuild.

* Counts and trends from before a cutover date. A change of embedding model
  means a new collection, so the documents those counts describe are no longer
  searchable: the dashboard would report news on a day whose article search
  comes back empty. The counts themselves were never wrong, they just point at
  nothing, and a number a reader cannot click through to is worse than no
  number.

A canonical category left with an empty series is kept and simply stops being
served: the API matches on a date inside the requested range, and an empty
series matches nothing.

    python scripts/one_off/prune_orphaned_topics.py --before 2026-11-29T23:55:00.000Z --dry-run
    python scripts/one_off/prune_orphaned_topics.py --before 2026-11-29T23:55:00.000Z
"""

import argparse
import logging

from dotenv import load_dotenv

from config import mongo_configuration
from src.core.mongo_client import CustomMongoClient
from src.taxonomy import CATEGORY_LABELS, UNCLASSIFIED_CATEGORY


logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("prune_orphaned_topics")

CANONICAL = set(CATEGORY_LABELS) | {UNCLASSIFIED_CATEGORY}


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--before",
        required=True,
        help="Drop counts and trends dated before this bucket, e.g. 2026-11-29T23:55:00.000Z. "
        "Use the earliest bucket the current collection can serve.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Report what would change without writing.",
    )
    args = parser.parse_args()

    with CustomMongoClient() as client:
        db = client[mongo_configuration["db"]]
        topics = db[mongo_configuration["collection"]]
        trends = db[mongo_configuration["trends_collection"]]

        legacy = sorted(
            doc["_id"]
            for doc in topics.find({"_id": {"$nin": list(CANONICAL)}}, {"_id": 1})
        )
        kept = sorted(
            doc["_id"] for doc in topics.find({"_id": {"$in": list(CANONICAL)}}, {"_id": 1})
        )
        logger.info(f"{len(legacy)} pre-taxonomy categories to drop")
        logger.info(f"  e.g. {legacy[:12]}")
        logger.info(f"{len(kept)} canonical categories kept: {kept}")

        stale_counts = sum(
            1
            for doc in topics.find(
                {"_id": {"$in": list(CANONICAL)}}, {"topics_per_day.date": 1}
            )
            for entry in doc.get("topics_per_day", [])
            if entry["date"] < args.before
        )
        stale_trends = trends.count_documents({"date": {"$lt": args.before}})
        logger.info(f"{stale_counts} daily counts dated before {args.before} to drop")
        logger.info(f"{stale_trends} trend rows dated before {args.before} to drop")

        if args.dry_run:
            logger.info("\nDry run: nothing written.")
            return

        dropped = topics.delete_many({"_id": {"$nin": list(CANONICAL)}}).deleted_count
        pulled = topics.update_many(
            {"_id": {"$in": list(CANONICAL)}},
            {"$pull": {"topics_per_day": {"date": {"$lt": args.before}}}},
        ).modified_count
        removed = trends.delete_many({"date": {"$lt": args.before}}).deleted_count

        logger.info(
            f"\ndropped {dropped} pre-taxonomy categories, "
            f"pruned the series of {pulled} canonical categories, "
            f"removed {removed} trend rows"
        )

        remaining = sorted(
            (doc["_id"], len(doc.get("topics_per_day", [])))
            for doc in topics.find({}, {"topics_per_day.date": 1})
        )
        logger.info("categories now served, with their series length:")
        for category, length in remaining:
            logger.info(f"  {length:>3} days  {category}")


if __name__ == "__main__":
    main()
