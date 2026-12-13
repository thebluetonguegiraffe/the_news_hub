"""
Re-derive MIN_CATEGORY_SIMILARITY for the configured embedding model.

The category assignment keeps a document only when its best category scores
above a threshold. That threshold is a property of the embedding model rather
than of the taxonomy: models put their cosine similarities on different scales,
so a value tuned for one model silently classifies almost nothing under the
next, leaving every document in the unclassified bucket while the ranking
underneath was perfectly fine. That is what a change of embedding provider does
if nobody re-measures.

This reports the distribution of the best-category similarity over a real
bucket and what share of it each candidate threshold would keep, plus the
assignments at face value so the cut can be judged against actual headlines.

    python scripts/one_off/calibrate_category_threshold.py --date 2026-11-24T23:55:00.000Z

Costs one embedding call per batch of the sample; it writes nothing.
"""

import argparse
import logging

import numpy as np
from dotenv import load_dotenv

from src.core.vector_database import CustomEmbedder
from src.core.topics_enricher import TopicsEnricher
from src.taxonomy import NEWS_CATEGORIES


logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("calibrate")
logging.getLogger("qdrant_client").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)

CANDIDATE_THRESHOLDS = (0.25, 0.30, 0.35, 0.40, 0.45, 0.50, 0.55)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="The ingestion bucket to sample.")
    parser.add_argument("--sample", type=int, default=150, help="How many documents to use.")
    args = parser.parse_args()

    enricher = TopicsEnricher()
    bucket = enricher.fetch_documents(
        date=args.date, overwrite=True, include=["metadatas", "documents"]
    )
    documents = bucket["documents"][: args.sample]
    if not documents:
        logger.error(f"No documents in {args.date}.")
        return

    # Embedded here rather than read from the collection, so the calibration
    # reflects the configured model even before the collection is migrated.
    embedder = CustomEmbedder(input_type="document")
    vectors = enricher._normalise(np.asarray(embedder(documents), dtype=np.float32))
    labels = list(NEWS_CATEGORIES.keys())
    prototypes = enricher._normalise(
        np.asarray(embedder([NEWS_CATEGORIES[label] for label in labels]), dtype=np.float32)
    )

    similarities = vectors @ prototypes.T
    ordered = np.sort(similarities, axis=1)
    best = ordered[:, -1]
    margins = best - ordered[:, -2]

    logger.info(f"\n{len(documents)} documents from {args.date}, model {embedder.model}")
    percentiles = {q: float(np.percentile(best, q)) for q in (5, 25, 50, 75, 95)}
    logger.info(
        "best-category similarity: "
        + "  ".join(f"p{q}={value:.3f}" for q, value in percentiles.items())
    )
    logger.info(f"margin over the runner-up: median={float(np.median(margins)):.3f}")
    logger.info(f"currently configured: {enricher.MIN_CATEGORY_SIMILARITY}\n")

    for threshold in CANDIDATE_THRESHOLDS:
        kept = int((best >= threshold).sum())
        logger.info(
            f"  threshold {threshold:.2f} -> {kept}/{len(documents)} classified "
            f"({100 * kept / len(documents):.0f}%)"
        )

    logger.info("\nweakest assignments, where the cut belongs:")
    for position in np.argsort(best)[:10]:
        category = labels[int(similarities[position].argmax())]
        logger.info(f"  {best[position]:.3f}  {category:<12} {documents[position][:70]}")

    logger.info("\nstrongest assignments, which any sane threshold keeps:")
    for position in np.argsort(best)[-5:]:
        category = labels[int(similarities[position].argmax())]
        logger.info(f"  {best[position]:.3f}  {category:<12} {documents[position][:70]}")


if __name__ == "__main__":
    main()
