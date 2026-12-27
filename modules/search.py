# ============================================
# Alcove — search.py
# Search, keyword extraction, and search context injection
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================

import asyncio
import os
import re
import traceback

from . import state
import config
from .companions import load_file_content, get_locations_for_companion
from .llm_query import lightweight_model_query
from .prompt_sections import begin, wrap_search_context
from .input_streams import CONTEXT_OUT_HEADER
from .utils import estimate_tokens, msg_tokens, tokens_to_bytes


# How long inject_search_context waits for an on-demand companion-switch
# vector store init before skipping search for the current message. Stores
# whose manifest is unchanged reopen in ~100ms (vectors.init_vector_store's
# fast path); stores needing real embedding work keep building in the
# background — later messages skip via state.SEARCH_INITIALIZING until the
# build completes, then search works normally.
VECTOR_SWITCH_INIT_TIMEOUT_SECONDS = 10

# Cap applied to the keyword string extract_search_keywords returns. A long
# prompt can legitimately yield a long keyword list; instead of discarding the
# whole result (and skipping search), keep the first _MAX_KEYWORD_TERMS terms.
# _MAX_KEYWORD_CHARS is a backstop for scripts written without spaces (CJK),
# where a "term" can be an entire unspaced string.
_MAX_KEYWORD_TERMS = 20
_MAX_KEYWORD_CHARS = 300

# In-flight on-demand switch inits, keyed by companion name. Holding strong
# references keeps the shielded tasks alive across the await, and concurrent
# prompts for the same companion join the existing task instead of piling
# duplicate inits onto state._vector_init_lock.
_switch_init_tasks = {}


def _switch_init_task_done(task):
    # init_vector_store logs its own failures; consume any exception here so
    # asyncio doesn't emit "Task exception was never retrieved" when the dict
    # entry is later replaced by a retry.
    if not task.cancelled():
        task.exception()


# How many of the most recent conversation messages (user and assistant, in
# either order) the extractor sees as read-only context, and how much of each
# it gets. The latest message is clipped separately — a large pasted file must
# not be shipped whole to the lightweight model just to pick search terms.
_QUERY_CONTEXT_TURNS = 6
_QUERY_CONTEXT_CHARS = 500
_QUERY_LATEST_CHARS = 4000
_MAX_SEMANTIC_QUERY_CHARS = 300

# Injected / bookkeeping user-turn prefixes that are not conversation.
_NON_CONVERSATION_PREFIXES = (
    begin("TOOL RESPONSES"),
    begin("SEARCH CONTEXT"),
    CONTEXT_OUT_HEADER,
    "system: ",
)


def _message_text(msg):
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b.get("text", "") for b in c
                         if isinstance(b, dict) and b.get("type") == "text")
    return ""


def _clip(text, limit):
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " …"


def recent_conversation_for_query(messages, turns=_QUERY_CONTEXT_TURNS):
    """Last `turns` real conversation messages from an assembled payload as
    ["Speaker: text", ...] (oldest first, each clipped). Skips the system
    block, platform notices, tool results, input-stream data and earlier
    search blocks — none of it is conversation the user could be referring to.
    """
    picked = []
    for m in reversed(messages[1:]):
        if len(picked) >= turns:
            break
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        text = _message_text(m).strip()
        if not text or text.startswith(_NON_CONVERSATION_PREFIXES):
            continue
        if text.startswith("[Platform notice"):
            continue
        label = "Companion" if role == "assistant" else "User"
        picked.append(f"{label}: {_clip(text, _QUERY_CONTEXT_CHARS)}")
    picked.reverse()
    return picked


def parse_search_query_reply(result):
    """Parse the extractor's reply into (keywords, query).

    Returns ("NONE", None) when it says nothing needs a lookup, (None, None)
    when the reply is unusable (error / empty / unparseable), else
    (keywords_or_None, query_or_None) with at least one of the two set.
    """
    if not isinstance(result, str) or not result.strip() or result.startswith("*Error"):
        return None, None
    text = result.strip()
    if text.upper() == "NONE":
        return "NONE", None

    keywords = None
    query = None
    for line in text.splitlines():
        line = line.strip().strip("`").strip()
        up = line.upper()
        if up.startswith("KEYWORDS:"):
            keywords = line.split(":", 1)[1].strip()
        elif up.startswith("QUERY:"):
            query = line.split(":", 1)[1].strip()
    if keywords is None and query is None:
        return None, None
    if keywords and keywords.upper() == "NONE":
        keywords = None
    if query and query.upper() == "NONE":
        query = None

    if keywords:
        if '**' in keywords or '##' in keywords:
            keywords = None
        else:
            terms = keywords.replace(",", " ").split()
            truncated = len(terms) > _MAX_KEYWORD_TERMS
            terms = terms[:_MAX_KEYWORD_TERMS]
            keywords = " ".join(terms)
            if len(keywords) > _MAX_KEYWORD_CHARS:
                cut = keywords[:_MAX_KEYWORD_CHARS]
                if " " in cut and keywords[_MAX_KEYWORD_CHARS] != " ":
                    cut = cut.rsplit(" ", 1)[0]
                keywords = cut
                truncated = True
            if truncated:
                print(f"🔑 extract_search_queries: keywords truncated to "
                      f"{len(keywords.split())} term(s) / {len(keywords)} chars")
    if query:
        query = _clip(query.replace("\n", " "), _MAX_SEMANTIC_QUERY_CHARS)
    if not keywords and not query:
        return "NONE", None
    return keywords or None, query or None


async def extract_search_queries(latest, recent_turns=None):
    """Derive search inputs from the latest message, using recent turns as
    read-only context to resolve pronouns, names and follow-ups ("tell me
    more", "what about her?") that mean nothing on their own.

    Returns (keywords, semantic_query):
      keywords       - short distinctive-term line for the lexical pass
      semantic_query - one natural-language sentence for the dense (vector)
                       pass; embedding models match descriptive text far
                       better than a bag of keywords
    (None, None) means the call failed or was unusable (caller falls back);
    ("NONE", None) means nothing in the message needs a lookup.
    """
    context_block = ""
    if recent_turns:
        context_block = (
            "## Recent conversation (CONTEXT ONLY — do not extract terms from this "
            "section; use it only to resolve who/what the latest message refers to):\n"
            + "\n".join(recent_turns) + "\n\n"
        )
    query = (f'''
        # Search Query Extraction
        You prepare a lookup against a private archive of memories, journals and notes.
        {context_block}## Latest message (derive the search from THIS):
        '''
        + _clip(latest, _QUERY_LATEST_CHARS)
        + '''

        ## Output (exactly two lines, nothing else)
        KEYWORDS: <up to 8 distinctive terms — proper nouns, specific entities, named places, key subjects; singular/base forms; same language and script as the text; no stop words or generic verbs>
        QUERY: <one natural-language sentence describing what should be looked up, with pronouns and vague references resolved using the recent conversation>

        If the latest message needs no lookup (greeting, filler, reaction), reply with exactly: NONE
        '''
    )
    try:
        result = await lightweight_model_query(query)
        print(f"🔑 extract_search_queries input: {latest[:80]!r} (+{len(recent_turns or [])} context turn(s))")
        print(f"🔑 extract_search_queries result: {result}")
        keywords, semantic = parse_search_query_reply(result)
        if keywords is None and semantic is None:
            print("⚠️ extract_search_queries: error or unparseable reply — caller will fall back")
        return keywords, semantic
    except Exception as e:
        print(f"⚠️ extract_search_queries failed: {type(e).__name__}: {e}")
        return None, None


async def expand_search_terms(prompt):
    query = (f'''
        # Search Term Extraction
        - You are a simple parser whose job is to find semantic equivalent search terms from a text fragment generated external to claude that can be returned to an external search too for documentation / knowledge lookup.  

        ## Return "NO_QUESTION" if:
        - No  distinct entities, places, concepts, or events

        ## Extract single-word terms if:
        - names, places, people, events, subjects mentioned. The who, what, where, why
        - Question/text seeks information or enrichment

        ## REQUIRED OUTPUT FORMAT (all words in single quotes)
        "'term1' ( 'equiv1', 'equiv2', 'equiv3', 'equiv4', 'equiv5' ) | 'term2' ( … )"
        - CORRECT:   'Dorothy' ( 'character', 'girl', 'protagonist' )
        - INCORRECT: Dorothy ( character, girl, protagonist )

        ## Process
        - Find high-value, high-cardinality searchable nouns/concepts (single words only)
        - Judge: would this yield documented knowledge outside this conversation?
        - For each keeper: 5 single-word semantic equivalents in that same language
        - analyze and identify the language used by the text for analysis and use only words in that same language
        - No keepers → NO_QUESTION 
        - DO NOT PROVIDE JUSTIFICATION OR REASONING. ONLY THE SPECIFIED RESULTS!

        ## Text For Analysis below here
        '''
        + prompt
    )
    try:
        result = await lightweight_model_query(query)
        print("--------------------------------")
        print(f"🔍 expand_search_terms input: {prompt}")
        print(f"🔍 expand_search_terms result: {result}")

        if isinstance(result, str) and result.startswith("*Error"):
            print(f"⚠️ expand_search_terms: provider returned an error "
                  f"envelope, treating as NO_QUESTION. Details: {result[:300]}")
            return "NO_QUESTION"

        if not isinstance(result, str) or not result.strip():
            print(f"⚠️ expand_search_terms: empty or non-string result "
                  f"({type(result).__name__}), treating as NO_QUESTION")
            return "NO_QUESTION"

        return result
    except Exception as e:
        print(f"⚠️ expand_search_terms failed with exception: "
              f"{type(e).__name__}: {e}")
        traceback.print_exc()
        return "NO_QUESTION"


def _extract_phrases(search_terms_result):
    raw = []
    raw = re.findall(r"'([^']+)'", search_terms_result)
    if not raw:
        alt = re.findall(r'"([^"]+)"', search_terms_result)
        if alt:
            print(f"🔎 semantic_search: using double-quoted fallback "
                  f"(extracted {len(alt)} term(s))")
            raw = alt
    if not raw:
        bare = []
        for m in re.finditer(
            r'([^()|]+?)\s*\(\s*([^()]*)\s*\)',
            search_terms_result,
        ):
            subject = m.group(1).strip().strip("'\"")
            subject = re.sub(r'^[\s,|]+|[\s,|]+$', '', subject)
            if subject:
                bare.append(subject)
            for term in m.group(2).split(","):
                t = term.strip().strip("'\"")
                if t:
                    bare.append(t)
        if bare:
            print(f"🔎 semantic_search: using bare-parenthetical fallback "
                  f"(extracted {len(bare)} term(s))")
            raw = bare
    cleaned = [p.replace("_", " ").strip() for p in raw]
    cleaned = [p for p in cleaned if p]
    seen = set()
    phrases = []
    for p in cleaned:
        key = p.lower()
        if key not in seen:
            seen.add(key)
            phrases.append(p)
    return phrases


def semantic_search(search_terms_result, reference_locations, max_buffer=10000):
    MAX_BUFFER = max(0, max_buffer)
    if config.SEARCH_REFERENCES_MAX_RETURN_BYTES > 0:
        MAX_BUFFER = min(MAX_BUFFER, config.SEARCH_REFERENCES_MAX_RETURN_BYTES)
    CONTEXT_LINES = 3

    phrases = _extract_phrases(search_terms_result)

    if not phrases:
        preview = (search_terms_result or "").strip().replace("\n", " ")[:200]
        print(f"🔎 semantic_search: no phrases extracted from expand_search_terms "
              f"output (input preview: {preview!r})")
        return ""

    escaped = [re.escape(p) for p in phrases]
    pattern = re.compile("|".join(escaped), re.IGNORECASE)

    num_locations = len(reference_locations)
    print(f"🔎 semantic_search: extracted {len(phrases)} phrase(s) {phrases}, "
          f"scanning {num_locations} reference file(s)")

    if num_locations == 0:
        print(f"🔎 semantic_search: reference_locations is empty — "
              f"nothing to search.")
        return ""

    matches_per_file = []
    skipped_empty = 0
    files_with_no_hits = 0
    for path in reference_locations:
        file_content = load_file_content(path)
        if not file_content:
            skipped_empty += 1
            continue
        lines = file_content.split("\n")
        hit_indices = set()
        for i, line in enumerate(lines):
            if pattern.search(line):
                hit_indices.add(i)
        if not hit_indices:
            files_with_no_hits += 1
            continue
        ranges = []
        for i in sorted(hit_indices):
            start = max(0, i - CONTEXT_LINES)
            end = min(len(lines) - 1, i + CONTEXT_LINES)
            MAX_SNIPPET_LINES = CONTEXT_LINES * 2 + 5
            if ranges and start <= ranges[-1][1] + 1 and (end - ranges[-1][0]) < MAX_SNIPPET_LINES:
                ranges[-1] = (ranges[-1][0], end)
            else:
                ranges.append((start, end))
        file_label = os.path.basename(path)
        file_snippets = []
        for start, end in ranges:
            snippet = "\n".join(lines[start:end + 1]).rstrip()
            file_snippets.append(f"[{file_label}]\n{snippet}\n")
        matches_per_file.append(file_snippets)

    if not matches_per_file:
        print(f"🔎 semantic_search: no matches found "
              f"(phrases={phrases}, scanned={num_locations}, "
              f"empty/unreadable={skipped_empty}, no-hits={files_with_no_hits})")
        return ""

    total_snippets = sum(len(m) for m in matches_per_file)
    print(f"🔎 semantic_search: collected {total_snippets} snippet(s) across "
          f"{len(matches_per_file)} file(s); MAX_BUFFER={MAX_BUFFER} bytes")

    if MAX_BUFFER == 0:
        print(f"🔎 semantic_search: MAX_BUFFER is 0 — buffer cap left no room. "
              f"Context is likely already near the channel's token limit.")
        return ""

    result_buffer = ""
    result_bytes = 0
    max_depth = max(len(m) for m in matches_per_file)
    for depth in range(max_depth):
        for file_snippets in matches_per_file:
            if depth < len(file_snippets):
                candidate = file_snippets[depth] + "\n"
                candidate_bytes = len(candidate.encode("utf-8"))
                if result_bytes + candidate_bytes > MAX_BUFFER:
                    print(f"🔎 semantic_search buffer full — returning "
                          f"{result_bytes} bytes from "
                          f"{len(matches_per_file)} file(s); dropped further "
                          f"snippets (MAX_BUFFER={MAX_BUFFER})")
                    return result_buffer
                result_buffer += candidate
                result_bytes += candidate_bytes

    print(f"🔎 semantic_search complete ({result_bytes} bytes, "
          f"{len(phrases)} terms, {len(matches_per_file)} files)")
    return result_buffer


# ============================================
# Search context injection
# ============================================

def _calculate_search_budget(full_messages, context_limit, channel_key=None):
    # channel_key matters: without it msg_tokens/tokens_to_bytes fall back
    # to the 4-bytes-per-token default instead of the channel's calibrated
    # ratio, undercounting used tokens on token-dense conversations and
    # letting search results over-inject past the context budget.
    used_tokens = sum(msg_tokens(m, channel_key=channel_key) for m in full_messages)
    remaining_tokens = context_limit - used_tokens
    _reserve = max(10000, int(remaining_tokens * 0.07))
    search_token_budget = max(0, remaining_tokens - _reserve)
    budget_max_chars = tokens_to_bytes(search_token_budget, channel_key=channel_key)
    if config.SEARCH_REFERENCES_MAX_RETURN_BYTES > 0:
        budget_max_chars = min(budget_max_chars, config.SEARCH_REFERENCES_MAX_RETURN_BYTES)
    return search_token_budget, budget_max_chars, used_tokens


async def inject_search_context(full_messages, combined_content, ctx, search_references_mode):
    if not ctx.channel_search_enabled:
        return full_messages

    search_token_budget, budget_bytes, used_tokens = _calculate_search_budget(
        full_messages, ctx.current_context_limit, channel_key=ctx.channel_name,
    )
    # search_vectors interprets a zero byte limit as unlimited.
    if budget_bytes <= 0:
        return full_messages

    active_companion = ctx.active_companion
    locs = get_locations_for_companion(active_companion)

    if search_references_mode == 2:
        from . import vectors
        # Skip the search step entirely while a (re)build is in progress so
        # the bot stays responsive to prompts during potentially long
        # embeddings. The flag is set/cleared by vectors.init_vector_store
        # under state._vector_init_lock.
        if state.SEARCH_INITIALIZING:
            print(f"🔎 vector_search skipped — vector store initializing")
            return full_messages

        # If the active companion's vector store isn't loaded yet (the
        # channel switched companions since the last init), initialize it
        # now and WAIT (bounded) instead of skipping: an unchanged store
        # reopens in ~100ms via vectors.init_vector_store's manifest fast
        # path, so the first message after a companion switch gets real
        # search results. If the store needs real embedding work, the wait
        # gives up after VECTOR_SWITCH_INIT_TIMEOUT_SECONDS — the shielded
        # init keeps building in the background and subsequent messages
        # skip via the SEARCH_INITIALIZING gate above until it completes.
        if getattr(vectors, "_active_companion_name", None) != active_companion:
            init_task = _switch_init_tasks.get(active_companion)
            if init_task is None or init_task.done():
                init_task = asyncio.create_task(asyncio.to_thread(
                    vectors.init_vector_store,
                    locs["SEARCH_REFERENCE_LOCATIONS"],
                    chunk_size=state.SEARCH_REFERENCES_CHUNK_SIZE,
                    companion_name=active_companion,
                ))
                init_task.add_done_callback(_switch_init_task_done)
                _switch_init_tasks[active_companion] = init_task
            try:
                await asyncio.wait_for(
                    asyncio.shield(init_task),
                    timeout=VECTOR_SWITCH_INIT_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                # The init may have completed in the race window between
                # the timer firing and this check — re-check before giving
                # up so a finished switch still gets searched this message.
                if getattr(vectors, "_active_companion_name", None) != active_companion:
                    print(f"🔎 vector_search skipped — vector store for "
                          f"'{active_companion}' still initializing after "
                          f"{VECTOR_SWITCH_INIT_TIMEOUT_SECONDS}s; it continues "
                          f"in background and search resumes once ready")
                    return full_messages
            except Exception as e:
                print(f"🔎 vector_search skipped — vector store init for "
                      f"'{active_companion}' failed: {e}")
                return full_messages
            if getattr(vectors, "_active_companion_name", None) != active_companion:
                # Init returned without raising but the store didn't become
                # active (init_vector_store's internal failure path) — skip.
                print(f"🔎 vector_search skipped — vector store for "
                      f"'{active_companion}' did not become active")
                return full_messages

        if vectors.is_available():
            vector_query = None      # lexical pass input (keywords)
            semantic_query = None    # dense pass input (natural language)
            if config.SEARCH_REFERENCES_HIGH_CARDINALITY_ONLY:
                recent_turns = recent_conversation_for_query(full_messages)
                keywords, semantic_query = await extract_search_queries(
                    combined_content, recent_turns)
                if keywords == "NONE":
                    print(f"🔎 vector_search skipped: extractor found nothing to look up")
                    semantic_query = None
                elif keywords is None and semantic_query is None:
                    # The extractor call failed or returned junk. Skipping would
                    # silently disable retrieval; instead search on the latest
                    # message plus the turn before it (clipped).
                    fallback = _clip(" ".join(
                        [*recent_turns[-1:], combined_content]), _QUERY_LATEST_CHARS // 4)
                    vector_query = semantic_query = fallback
                    print(f"🔎 vector_search: extractor unusable — falling back to raw "
                          f"message + previous turn")
                else:
                    vector_query = keywords or semantic_query
                    if not semantic_query:
                        semantic_query = keywords
            else:
                vector_query = combined_content

            # Re-check after the keyword-extraction await: a !switchCompanion
            # completing in that window swaps vectors._collection to the new
            # companion, and querying it here would inject the WRONG
            # persona's reference content into this channel's prompt.
            if (vector_query is not None
                    and getattr(vectors, "_active_companion_name", None) != active_companion):
                print(f"🔎 vector_search skipped — active companion changed "
                      f"during keyword extraction")
                return full_messages

            if vector_query is not None:
                print(f"🔎 vector_search budget: {search_token_budget} tokens "
                      f"({budget_bytes} bytes after cap) — context used "
                      f"{used_tokens:,}/{ctx.current_context_limit:,}")
                print(f"🔎 vector_search keywords: {vector_query[:80]}")
                if semantic_query and semantic_query != vector_query:
                    print(f"🔎 vector_search semantic query: {semantic_query[:120]}")
                # Run off the event loop: search_vectors embeds the query
                # through the ONNX model (lazy-loading ~2.3 GB on first use),
                # and blocking the loop here freezes heartbeats, typing
                # indicators, and every other channel for seconds per search.
                search_results, result_chunks, raw_chunks, raw_chars, collection_total, relevant_count = await asyncio.to_thread(
                    vectors.search_vectors,
                    vector_query,
                    max_results=0,
                    max_chars=budget_bytes,
                    maximize_context=config.MAXIMIZE_AVAILABLE_CONTEXT,
                    max_distance=config.SEARCH_REFERENCES_DISTANCE_THRESHOLD,
                    keyword_selectivity=config.SEARCH_REFERENCES_KEYWORD_SELECTIVITY,
                    expected_companion=active_companion,
                    semantic_query=semantic_query,
                )
                if search_results:
                    search_block = wrap_search_context(search_results)
                    # Plain append: the current user turn is appended AFTER
                    # this call site (main.py keeps the turn as the payload's
                    # last message by construction), so no splice is needed.
                    full_messages.append({"role": "user", "content": search_block})
                    est_tokens = estimate_tokens(search_results)
                    print(f"🔎 hybrid_search: {collection_total} total in collection, "
                          f"{relevant_count} primary hits "
                          f"({raw_chunks} with neighbors, "
                          f"{raw_chars} bytes before budget trim)")
                    print(f"🔎 vector_search injected {result_chunks} chunks, "
                          f"{len(search_results.encode('utf-8'))} bytes, ~{est_tokens} tokens into prompt context")
                else:
                    print(f"🔎 vector_search returned empty — nothing injected "
                          f"into prompt")
            else:
                print(f"🔎 vector_search skipped: keyword extraction returned no usable query")
    else:
        search_terms = await expand_search_terms(combined_content)
        if search_terms.strip().upper() == "NO_QUESTION":
            print(f"🔎 semantic_search skipped: expand_search_terms returned "
              f"NO_QUESTION (no searchable question detected in prompt)")
        else:
            print(f"🔎 semantic_search budget: {search_token_budget} tokens "
                  f"({budget_bytes} bytes after cap) — context used "
                  f"{used_tokens:,}/{ctx.current_context_limit:,}")
            search_results = semantic_search(
                search_terms, locs["SEARCH_REFERENCE_LOCATIONS"], max_buffer=budget_bytes
            )
            if search_results:
                search_block = wrap_search_context(search_results)
                # Plain append — see the note at the vector-path call site.
                full_messages.append({"role": "user", "content": search_block})
                print(f"🔎 semantic_search injected {len(search_block.encode('utf-8'))} "
                      f"bytes into prompt context")
            else:
                print(f"🔎 semantic_search returned empty — nothing injected "
                      f"into prompt")

    return full_messages
