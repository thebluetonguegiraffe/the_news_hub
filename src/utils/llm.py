"""Build the chat model the pipeline talks to.

Gemini is reached through its OpenAI-compatible endpoint, which is the protocol
the `openai` provider in `init_chat_model` already speaks. The native LangChain
integration (`langchain-google-genai`) requires langchain-core 1.x, an upgrade
that has nothing to do with changing provider, so the compatibility layer is
what keeps this migration to a change of endpoint and model name.

Both callers build their model here, so the endpoint, the provider and the
reasoning budget are stated once instead of being repeated at each call site.
"""

import os
from typing import Any

from langchain.chat_models import init_chat_model

from config import chat_configuration

API_KEY_VARIABLE = "GEMINI_API_KEY"


def build_chat_model(role: str = "model", **kwargs: Any):
    """
    Return the chat model configured for `role` ("model" or "ask_hub").

    A missing key is reported here rather than as a 401 raised from somewhere
    inside a chain on the first call.
    """
    api_key = os.getenv(API_KEY_VARIABLE)
    if not api_key:
        raise RuntimeError(
            f"{API_KEY_VARIABLE} is not set. Create a key at "
            "https://aistudio.google.com/apikey and put it in the environment."
        )

    options = dict(kwargs)
    # Sending an empty reasoning_effort would be rejected, so the config value
    # doubles as the switch for whether the parameter is sent at all.
    if chat_configuration.get("reasoning_effort"):
        options["reasoning_effort"] = chat_configuration["reasoning_effort"]

    return init_chat_model(
        model=chat_configuration[role],
        model_provider="openai",
        api_key=api_key,
        base_url=chat_configuration["endpoint"],
        **options,
    )
