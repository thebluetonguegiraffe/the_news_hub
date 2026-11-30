project_root = "./"

chroma_configuration = {
    # "host": "localhost",
    # "port": 8000,
    "database": "the_news_hub",
    # A new collection for the new embedding model. Vectors from two models are
    # not comparable, so the documents embedded by mistral-embed could not have
    # stayed alongside these ones: searching a mixture returns noise. They were
    # not re-embedded either, which would have cost a few hours and bought back
    # history nobody reads at four days old. The old collection is left in place
    # under its own name, so nothing is destroyed and the data is still there if
    # it is ever wanted.
    "collection_name": "news_2026_voyage"
}

mongo_configuration = {
    "host": "mongodb://localhost:27017/",
    "db": "the_news_hub",
    "collection": "topics_2026",
    "trends_collection": "trends_2026",
}

embeddings_configuration = {
    "endpoint": "https://api.voyageai.com/v1",
    # voyage-4-lite carries 200M free tokens per account, the largest free
    # allowance of the family, and matches the 1024 dimensions already stored.
    "model": "voyage-4-lite",
    "dimensions": 1024,
    # The ceilings an account without a payment method is held to, as the
    # provider states them in its own 429. Adding a payment method raises them
    # to 2000 RPM and 16M TPM without making the first 200M tokens any less
    # free, and these two numbers are then the only thing to change.
    "requests_per_minute": 3,
    "tokens_per_minute": 10_000,
    # Batches are sized by estimated token cost rather than by document count:
    # the collection holds 300-character articles next to 4500-character ones,
    # so a fixed count of documents would blow a minute's token budget on the
    # long ones. Kept under the per-minute allowance so no single call can be
    # rejected on its own.
    "max_batch_tokens": 8_000,
}

news_api_configuration = {"url": "https://api.finlight.me/v2/", "endpoint": "articles/"}

chat_configuration = {
    # Gemini speaks OpenAI's protocol at this endpoint, which is what the
    # `openai` provider in `init_chat_model` talks to.
    "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "model": "gemini-3.5-flash-lite",
    "ask_hub": "gemini-3.5-flash-lite",
    # Gemini 3 reasons before it answers and the reasoning cannot be switched
    # off, only budgeted. Those tokens are charged to the same output budget as
    # the answer, so a model left to reason freely under a tight max_tokens
    # returns an empty string. Measured at "minimal": 0 reasoning tokens on a
    # trend label. Set to "" to stop sending the parameter.
    "reasoning_effort": "minimal",
    # The free tier's published limits stop at the per-model table in AI Studio,
    # which needs a login, so this is set below every figure reported for the
    # Flash-Lite models rather than to a number read off a page. The per-day cap
    # is not paced for: it cannot be, and `DailyQuotaExceeded` handles it.
    "requests_per_minute": 10,
}
