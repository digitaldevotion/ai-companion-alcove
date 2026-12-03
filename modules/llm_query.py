# ============================================
# Alcove — llm_query.py
# One-off lightweight LLM query helpers
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

from . import provider
import config


async def lightweight_model_query(query):
    # Minimal query to the lightweight logic model — no system prompt, no memory, no history.
    # Returns the model's response as a string.
    return await provider.chat_completion_text(
        config.LIGHTWEIGHT_LOGIC_MODEL,
        [{"role": "user", "content": query}],
    )
