"""
Check that the configured model providers answer before anything is migrated.

Re-embedding the collection is the expensive, hard-to-undo step of a provider
change, so it is worth knowing first that the model names in `config.py` exist,
that the keys work, and above all that the chat model returns a usable label
under the token budget the pipeline actually gives it. Gemini 3 reasons before
it answers and charges that reasoning to the output budget, so a budget that
was fine for a non-reasoning model can come back empty.

Costs a handful of tokens: one chat call, two embedding calls.

    python scripts/check_providers.py
"""

import json
import logging
import os
import sys
import urllib.error
import urllib.request

from dotenv import load_dotenv

from config import chat_configuration, embeddings_configuration
from src.utils.prompts import Prompts


logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger("check_providers")

# The budget the trend labeller runs under. The point of the check is to see
# whether an answer survives it once the model has finished reasoning.
LABEL_MAX_TOKENS = 512

# Real headlines of one story, so the label that comes back can be judged.
SAMPLE_HEADLINES = [
    "Anthropic files for a stock market debut in New York",
    "Anthropic's IPO filing values the AI firm at a record sum",
    "Investors weigh Anthropic's long-awaited public listing",
]

PASSED = "PASS"
FAILED = "FAIL"


def report(check: str, outcome: str, detail: str) -> bool:
    logger.info(f"[{outcome}] {check}: {detail}")
    return outcome == PASSED


def check_gemini_catalogue(api_key: str) -> bool:
    """Confirm the configured model names exist on the endpoint."""
    url = chat_configuration["endpoint"].rstrip("/") + "/models"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        return report(
            "gemini catalogue", FAILED, f"{error.code} from {url}: {error.read()[:300]!r}"
        )
    except Exception as error:  # noqa: BLE001 - this is the diagnostic
        return report("gemini catalogue", FAILED, f"could not reach {url}: {error}")

    available = {
        entry.get("id", "").removeprefix("models/") for entry in payload.get("data", [])
    }
    wanted = {chat_configuration["model"], chat_configuration["ask_hub"]}
    missing = sorted(name for name in wanted if name not in available)
    if missing:
        flash = sorted(name for name in available if "flash" in name)
        return report(
            "gemini catalogue",
            FAILED,
            f"{missing} not offered. Flash models available: {flash}",
        )
    return report("gemini catalogue", PASSED, f"{sorted(wanted)} offered ({len(available)} total)")


def check_gemini_label() -> bool:
    """
    Run the real trend-label prompt under the real token budget.

    This is the check that matters: it shows whether the reasoning tokens leave
    room for an answer, and what the answer looks like.
    """
    from langchain_core.prompts import ChatPromptTemplate

    from src.utils.llm import build_chat_model

    try:
        llm = build_chat_model("model", max_tokens=LABEL_MAX_TOKENS)
        prompt = ChatPromptTemplate.from_messages([("human", Prompts.TREND_LABEL_TEMPLATE)])
        headlines = "\n".join(f"- {headline}" for headline in SAMPLE_HEADLINES)
        response = (prompt | llm).invoke({"documents": headlines})
    except Exception as error:  # noqa: BLE001 - this is the diagnostic
        return report("gemini trend label", FAILED, f"{type(error).__name__}: {error}")

    usage = getattr(response, "usage_metadata", None) or {}
    details = usage.get("output_token_details") or {}
    budget = (
        f"output {usage.get('output_tokens', '?')} tokens "
        f"(reasoning {details.get('reasoning', 0)}) of {LABEL_MAX_TOKENS} allowed"
    )
    content = (response.content or "").strip()
    if not content:
        return report(
            "gemini trend label",
            FAILED,
            f"empty answer: the budget went entirely to reasoning. {budget}",
        )
    return report("gemini trend label", PASSED, f"{content!r}; {budget}")


def check_voyage() -> bool:
    """Confirm the embedding model exists and returns the expected width."""
    from src.core.chroma_database import CustomEmbedder

    expected = embeddings_configuration["dimensions"]
    try:
        document_vectors = CustomEmbedder(input_type="document")(SAMPLE_HEADLINES[:2])
        query_vectors = CustomEmbedder(input_type="query")(["anthropic ipo"])
    except Exception as error:  # noqa: BLE001 - this is the diagnostic
        return report("voyage embeddings", FAILED, f"{type(error).__name__}: {error}")

    widths = {len(vector) for vector in document_vectors + query_vectors}
    if widths != {expected}:
        return report(
            "voyage embeddings",
            FAILED,
            f"got {sorted(widths)} dimensions, but the collection stores {expected}. "
            "A different width needs a new collection, not a re-embed in place.",
        )
    return report(
        "voyage embeddings",
        PASSED,
        f"{len(document_vectors)} document and {len(query_vectors)} query vectors "
        f"of {expected} dimensions",
    )


def main() -> None:
    load_dotenv()
    logger.info(
        f"chat: {chat_configuration['model']} / {chat_configuration['ask_hub']} "
        f"at {chat_configuration['endpoint']}\n"
        f"embeddings: {embeddings_configuration['model']} "
        f"({embeddings_configuration['dimensions']}d) at {embeddings_configuration['endpoint']}\n"
    )

    results = []
    for variable in ("GEMINI_API_KEY", "VOYAGE_API_KEY"):
        results.append(report(f"{variable} present", PASSED if os.getenv(variable) else FAILED, ""))

    api_key = os.getenv("GEMINI_API_KEY")
    if api_key:
        results.append(check_gemini_catalogue(api_key))
        results.append(check_gemini_label())
    if os.getenv("VOYAGE_API_KEY"):
        results.append(check_voyage())

    if all(results):
        logger.info("\nAll checks passed. Safe to run the migration.")
        return
    logger.error("\nSome checks failed. Fix them before migrating anything.")
    sys.exit(1)


if __name__ == "__main__":
    main()
