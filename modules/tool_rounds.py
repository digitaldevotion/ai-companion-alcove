# Copyright (C) 2026 Robert Shea. See LICENSE.md for distribution terms.
"""Advance an LLM turn after directives have executed, across all delivery modes."""

from dataclasses import dataclass

import config
from .attachments import build_tool_result_content
from .context import ChannelContext
from .llm_prompt_builder import (
    PayloadCannotFitError, context_reserve_tokens, retrim_history_for_tool_round,
)
from .utils import format_tool_results, msg_tokens, should_skip_summary_round, tool_limit_notice


@dataclass
class ToolRounds:
    messages: list
    ctx: ChannelContext
    model: str
    history_end_idx: int
    count: int = 0
    last_reply_recorded: bool = False

    def budget(self):
        limit = self.ctx.current_context_limit
        used = sum(msg_tokens(m, channel_key=self.ctx.channel_name) for m in self.messages)
        return max(0, limit - used - context_reserve_tokens(limit))

    async def run(self, reply, results, *, record, follow_up, interrupted=None,
                  notify_overflow=None):
        """Record executed results before requesting another reply. A follow-up
        returns (reply, results), or None if delivery was interrupted. At the
        limit it must process the reply with tool execution disabled.
        """
        key = self.ctx.channel_name
        while results:
            summary = self.count >= config.MAX_TOOL_ROUNDS
            if not summary:
                self.count += 1
            budget = self.budget()
            text, images = format_tool_results(results, budget, channel_key=key)
            if interrupted and await interrupted(text):
                return None
            if summary:
                text += "\n\n" + tool_limit_notice(config.MAX_TOOL_ROUNDS)
            content = await build_tool_result_content(text, images, key)
            self.messages.append({"role": "assistant", "content": reply})
            self.messages.append({"role": "user", "content": content})
            record(reply, text)
            self.last_reply_recorded = True
            if not summary and should_skip_summary_round(results, self.count):
                break
            try:
                self.history_end_idx = retrim_history_for_tool_round(
                    self.messages, self.history_end_idx, self.ctx.current_context_limit,
                    key, self.model,
                )
            except PayloadCannotFitError:
                print(f"🚫 [{key}] Tool-round payload cannot fit — skipping follow-up")
                if notify_overflow:
                    try:
                        await notify_overflow()
                    except Exception as error:
                        print(f"⚠️ [{key}] Could not deliver context overflow notice: {error}")
                break
            next_turn = await follow_up(self.budget() if summary else budget, summary)
            if next_turn is None:
                return None
            reply, results = next_turn
            self.last_reply_recorded = False
            if summary:
                break
        return reply
