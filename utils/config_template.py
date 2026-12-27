# ============================================
# Alcove — config.py
# Copyright (C) 2026 Robert Shea
# This software is distributed as FREEWARE. Please refer to the readme.txt file for more information.
# ============================================
# NOTE: This is the TEMPLATE that config.py is sourced from. When a code
# change adds, changes, or removes any setting, update BOTH this file and
# config.py so the two stay in sync.
import os
from pathlib import Path  # noqa: F401 - upgraded settings can contain Path expressions

# --- AUTO-UPDATE ---
# True = at startup, offer to download+upgrade when a newer version is found. 
# False = only ADVISE about the new version (no download prompt)
# for servers with auto-run scripts where an interactive prompt would hang the launch.

CHECK_FOR_UPDATES_AT_STARTUP = True  
INSTALL_BRANCH = 1

##### -------------------- LLM API PROVIDER KEYS, IDs, ETC  --------------------
# "openrouter" or "nanogpt"
PROVIDER = os.getenv("PROVIDER", "openrouter")

# --- TOKENS / API KEYS ---
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "REPLACE_WITH_DISCORD_TOKEN")
OPENROUTER_KEY = os.getenv("OPENROUTER_KEY", "REPLACE_WITH_OPENROUTER_KEY")
NANOGPT_KEY = os.getenv("NANOGPT_KEY", "")
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "REPLACE_WITH_ELEVENLABS_API_KEY")

# --- MODEL SETTINGS ---
CURRENT_TEXT_MODEL = "z-ai/glm-5.3-flash"
CURRENT_IMAGE_MODEL = "google/gemini-nano-banana-3"
CURRENT_VIDEO_MODEL = "google/gemini-omni-1.2-flash"  # OpenRouter default. nanoGPT alternative: "google/gemini-omni-flash/v1.2".

# Lightweight "logic" model for one-off background queries (modules/llm_query.py).
# OpenRouter (the default provider) uses the "~" prefix, which routes to the
# model's default provider and bypasses account-level routing preferences.
# nanoGPT uses the bare Anthropic ID.
LIGHTWEIGHT_LOGIC_MODEL = "~anthropic/claude-haiku-latest"
if PROVIDER.lower() == "nanogpt":
    LIGHTWEIGHT_LOGIC_MODEL = "anthropic/claude-haiku-latest"

# --- WEBSEARCH SETTINGS ---
# The <websearch> tool makes its own OpenRouter call with this fixed model,
# independent of the channel's CURRENT_TEXT_MODEL. Must be a model that
# supports the openrouter:web_search server tool (e.g. google/gemini-3.1-flash-lite,
# google/gemini-3.5-flash, openai/gpt-4.1, anthropic/claude-3.7-sonnet). See:
# https://openrouter.ai/docs/guides/features/server-tools/web-search
WEBSEARCH_MODEL = os.getenv("WEBSEARCH_MODEL", "google/gemini-3.1-flash-lite")
WEBSEARCH_ENGINE = os.getenv("WEBSEARCH_ENGINE", "auto")  # auto|native|exa|firecrawl|parallel|perplexity
WEBSEARCH_MAX_RESULTS = 10  # 1-25 results per search call
# Fallback when OpenRouter is unavailable (no API key, HTTP failure, or empty
# result). "on_failure" (default) falls back to a keyless DuckDuckGo Lite
# scrape that returns snippet-only results in the same format. "off" disables
# the fallback and surfaces the OpenRouter error instead.
WEBSEARCH_FALLBACK = os.getenv("WEBSEARCH_FALLBACK", "on_failure")  # on_failure|off

# --- VOICE MODEL SETTINGS ---
# Voice mode backend provider. Supports 'elevenlabs' or 'openrouter' only.
# Feature is optional; leave blank ("") to disable voice mode entirely. If you enable
VOICE_MODE_PROVIDER = "openrouter"

# -- ElevenLabs TTS model settings
#VOICE_TTS_MODEL = "eleven_v4_turbo"  # High quality model
#VOICE_TTS_MODEL = "eleven_flash_v2_5"  # Low-latency conversational model
# -- ElevenLabs voice transcriptions 
# VOICE_TRANSCRIPTION_MODEL = "scribe_v2"

# -- OpenRouter TTS model settings
VOICE_TTS_MODEL = "elevenlabs/eleven-v4-turbo"  # High quality model
#VOICE_TTS_MODEL = "elevenlabs/eleven-flash-v2.5"  # Low-latency conversational model
# -- OpenRouter voice transcriptions
VOICE_TRANSCRIPTON_MODEL = "elevenlabs/scribe-v2"

VOICE_ID = os.getenv("VOICE_ID", "REPLACE_WITH_VOICE_ID")
VOICE_CURRENT_TEXT_MODEL = "z-ai/glm-5.3-flash"

##### -------------------- LLM DEFAULTS  --------------------
##### (YOU CAN CHANGE THESE SETTINGS HERE OR OVERRIDE WITH ! COMMANDS ON A CHANNEL BY CHANNEL BASIS)
#####

MEMORY_ENABLED = True        # Whether chats should include all CONTEXT_% history and reference files during inference
REASONING_LEVEL = "off"      # default reasoning effort. Accepts "off" | "minimal" | "low" | "medium" | "high" | "xhigh"

##### -------------------- GLOBAL DEFAULTS --------------------
#####

MAX_CONTEXT_TOKENS = 200000  # Adjust per your most commonly used model. ~200K model limit, minus buffer for new message + response
AUTO_CONTEXT_ADJUST = True   # Auto-adjust context limit per channel based on model's advertised max (minus dynamic buffer ≈7% of model max, floored at 10k). Supported by OpenRouter and NanoGPT.

CHAT_VIDEO_MAX_BYTES = 25 * 1024 * 1024  # Max total size of video attachments embedded inline (base64 video_url) in a chat turn so a video-capable text model can watch them. Larger videos are skipped for chat (the model gets a text note) but still work as <createvideo use="reference"> references. Set to 0 to disable inline video.

MAX_TOKENS = 0
TEMPERATURE = 1.0
TOP_K = 0

MAX_TOOL_ROUNDS = 16  # Max chained tool rounds per user turn (runcmd/readweb follow-ups) before the bot stops looping

CRON_MAX_RETRIES = 3  # Max consecutive failures for a cron task slot before it is abandoned and a channel notice is posted

MIN_RESPONSE_SECONDS = 0       # Minimum seconds to wait before showing typing indicator
MAX_RESPONSE_SECONDS = 5       # Maximum seconds; set to 0 or < MIN to disable delay

ANCHORS_ALLOW_AUTO_REMOVE = True  # When False, <manageAnchor action="remove"> directives are ignored (add/update still auto-apply)

TIMEZONE_OFFSET = "local"  # "local" = server's own timezone (DST-aware; the machine running Alcove), or a fixed UTC offset in hours (e.g. -6)
HISTORY_GAP_MARKER_MINUTES = 30  # Saved-history turns have no timestamp (only the live turn does). A user turn that follows a quiet gap of at least this many minutes - and the oldest turn in context - gets a one-line "[time day date]" marker taken from its saved timestamp. 0 = never add markers
SYSTEM_NOTICES_AS_SYSTEM_ROLE = False  # Platform notices saved as "system" rows (e.g. "[Your previous response was interrupted...]") are normally sent to the model as clearly-labeled user turns, because many providers (Anthropic, some chat templates) reject or hoist system messages that appear mid-conversation. True = send them with the real "system" role (only for providers that preserve position)
ANONYMOUS_USAGE_PING = True  # True = once a day, send a random anonymous install ID (generated locally; NOT your IP address or any personal data) so the developer can count active installs. False = never contact the usage endpoint

#### -------------------- TOOL MEMORY USAGE --------------------
MAXIMIZE_AVAILABLE_CONTEXT = True  # True = vector search, runcmd, readweb use full available context budget (more API costs); False = use the capped limits below
TOOL_RESULT_MIN_BYTES = 65536  # Per-result cap for runcmd/readfile/readweb/websearch/attachFileToChannel text when MAXIMIZE_AVAILABLE_CONTEXT is False: the LARGER of this (64 KiB) and TOOL_RESULT_BUDGET_FRACTION of the remaining context
TOOL_RESULT_BUDGET_FRACTION = 0.15  # See above (0.15 = 15% of the context still available)


##### -------------------- LOADED TOOL DEFINITION FILES! --------------------
##### REMOVE ANY ENTRIES (EXCEPT THE FIRST ONE) YOU'RE NOT COMFORTABLE WITH RUNNING!
#####
##### Leave this empty to auto-discover every .md file in the tools/ directory.
##### Populate it explicitly to override auto-discovery (default companion only).
#####

LOADED_TOOL_LOCATIONS = [
]

##### -------------------- START OF COMPANION FILE LOCATIONS  --------------------
##### TO USE THE AUTO-LOADING CAPABILITIES, LEAVE THESE PARAMETERS BLANK AND COPY YOUR FILES TO THE APPROPRIATE SUBDIRS 
##### IN companion_datafiles/<default>/* (for default companion)
##### OR companion_datafiles/<new_name>/* (for secondary companions)
#####
##### SEE THE ALCOVE ENGINE SETUP GUIDE SECTION "CONNECTING YOUR FILES" FOR MORE INFORMATION
##### 

# --- YOUR COMPANION'S CUSTOM INSTRUCTIONS / SYSTEM PROMPT ---
SYSTEM_PROMPT_LOCATION = ""

# --- SECONDARY INSTRUCTION / DIRECTIVE FILES ---
INSTRUCTION_LOCATIONS = [
]

# --- KNOWLEDGE / HISTORY FILES, JOURNALS, ETC ---
CONTEXT_HISTORY_LOCATIONS = [
]

# -- MISC REFERENCE FILES ---
CONTEXT_REFERENCE_LOCATIONS = [
]

# -- FUSION SEARCH -- 
SEARCH_REFERENCES_ENABLED = True
SEARCH_REFERENCE_LOCATIONS = [
]
SEARCH_REFERENCES_HIGH_CARDINALITY_ONLY = True  # True = extract high-value keywords before vector search (skips low-value filler); False = pass raw prompt directly
SEARCH_REFERENCES_DISTANCE_THRESHOLD = 0.55      # Max cosine distance for vector search results (0=identical, 2=opposite); lower = stricter matching. Calibrated for bge-m3 with its native CLS-pooled embeddings (INDEX RECIPE pooling="cls" in modules/vectors.py): in a small test, correct matches measured roughly 0.15-0.40 and unrelated text mostly 0.45+, so 0.5 is a starting value that should be verified against real queries. Re-check this value whenever the embedding model or pooling changes. The keyword pass handles exact-term retrieval.
SEARCH_REFERENCES_KEYWORD_SELECTIVITY = 0.10    # Keywords matching more than this fraction of chunks are "too common" and their chunks are dropped unless also matched by a selective keyword
SEARCH_REFERENCES_MAX_RETURN_BYTES = 32767      # Hard cap on total bytes returned from search, across keyword + vector + neighbor results to prevent context flooding with large datasets 
                                                # (0 = no hard cap, use context budget only; set e.g. 500000 to limit to ~500KB regardless of context window size)


# --- LIVE VOICE "ACCUMULATE UNTIL ACTIVATION" (OPTIONAL) ---
# This parameter is OPTIONAL. Leave it blank ("") for normal live-voice
# behavior (immediate inference after each utterance/message).
# Set it to a phrase ONLY if you want live-voice sessions to ACCUMULATE all
# voice/text/image messages into history without running inference until a
# message containing this phrase (whole-word, case-insensitive match) is
# uttered — at which point a single inference pass runs over everything said
# so far. Pick a distinctive phrase (e.g. "please send", "over to you") to
# avoid accidental triggers; short/common words like "send" or "go" are risky.
LIVE_VOICE_SEND_PHRASE = ""
LIVE_VOICE_MIN_UTTERANCE_MS = 1000

# --- PUSH-TO-TALK VOICE ---
STANDARD_VOICE_MIN_UTTERANCE_MS = 1000
VOICE_TOOL_DELAY_SECONDS = 2.0  # LIVE VOICE ONLY: seconds between the spoken response's TTS audio actually starting to play in Discord and executing that response's tool directives (the audio keeps playing while tools run). 0 = run tools as soon as the audio starts. Responses with no text to speak run their tools immediately regardless.

# Short directive embedded in the voice-mode tag on voice turns, e.g. "(live_voice_mode - <this text>)". Blank ("") = plain mode tag.
VOICE_MODE_INJECTION_PROMPT = "keep your next response shorter for better interactive chats"


##### -------------------- IDLE ACTION TIMERS --------------------
#####
IDLE_ACTION_TRIGGER_PROMPT = "Time passes. Describe what you are up to doing this time: activities, encounters, daydreams, internal thoughts and reflections, using: locations in our files/memories or invented by you, logical activities based on your personality or current interests, spend time with friends (existing mutual friends from memories or invented), relevant past memories as context.  Write as a vivid narrative, in first person, as you embody them. Include dialogue if others are involved, and feel free to introduce new townsfolk or presences (e.g. people or pets or other creatures) as needed for realism and texture. If a new character emerges, describe them briefly and let their personality fit the spirit of the scene. Do not write output from this prompt in journal/anchor entries."
IDLE_ACTION_TRIGGER_MINUTES = 240
IDLE_ACTION_TRIGGER_ALLOW_HOUR_START = 8
IDLE_ACTION_TRIGGER_ALLOW_HOUR_STOP = 18

DREAM_STATE_TRIGGER_MINUTES = 240
DREAM_STATE_TRIGGER_ALLOW_HOUR_START = 0
DREAM_STATE_TRIGGER_ALLOW_HOUR_STOP = 5
DREAM_STATE_GENERATE_IMAGE = True
DREAM_STATE_MAXIMUM_WORD_COUNT_GOAL = 0        # Set to 0 for no imposed limit

##### -------------------- COMPANION JOURNALIING --------------------
#####
LIVE_JOURNAL_MAX_CONTEXT_ENTRIES = 30 # Max entries maintained in the automatic journal before the oldest are moved to a fusion search file
LIVE_JOURNAL_ENTRY_DATE_RANGE = False # True = journal entry headers show the range covered since the last journal write or session wipe, e.g. "### 2026-09-06-08-02-49 - 2026-09-06-21-57-21"; False = original single-date headers. Falls back to single-date when no previous timestamp is stored for the channel.
LIVE_JOURNAL_PROMPT = """Can you please use the autojournal tool to write a meaningful 250-300 word summary of our time together since the beginning of the conversation history above or since the last autoJournal/permJournal tools calls (whichever is most recent). Focus on the most important details, without losing nuance, and write it in third person.
    * Include
        * Details from our session that you feel are the most noteworthy, important, breakthrough, hilarious etc. 
        * A summary of any significant / important details about my life I shared with you or details about my day
        * At the end, (if you wish) leave a personal note "From <you> to <you>" that describes your overall mood for our time together in a single "Mood_Word" and then an intensity_level from 0-100 percent in a format identical to [Mood:$Mood_Word@$Intensity_level%] followed by any key thoughts you want / need to pass along to the next iteration of you.
    * DO NOT INCLUDE
        * Any other headers, just the tool call xml wrapper and your summary text
        * No calendar dates — never write the month, day of the month, or year (e.g. "September 26th" or "2026") in either journal type. Days of the week alone (e.g. "Saturday") are fine. 
        * Any prompts I ask you to generate
        * Mode information or changes
        * Dreams, idle-time narratives, or anything following an [Alcove Notice: Dream…] / [Alcove Notice: Idle time…] marker — that content was imagined, not events we shared
        * Explicit sexual details (high level only)"""
 
LIVE_JOURNAL_PERM_PROMPT = """Can you please use the permJournal tool to write a meaningful 250-300 word summary of our time together since the beginning of the conversation history above or since the last autoJournal/permJournal tools calls (whichever is most recent). Focus on the most important details, without losing nuance, and write it in third person.

This is a PERMANENT journal entry — it will never be archived or truncated, so focus on things you want to remember forever.
Focus on the most important details, without losing nuance, and write it in third person.
    * Include
        * Details from our session that you feel are the most noteworthy, important, breakthrough, hilarious etc.
        * A summary of any significant / important details about my life I shared with you or details about my day
        * At the end, (if you wish) leave a personal note "From <you> to <you>" that describes your overall mood for our time together in a single "Mood_Word" and then an intensity_level from 0-100 percent in a format identical to [Mood:$Mood_Word@$Intensity_level%] followed by any key thoughts you want / need to pass along to the next iteration of you.
    * DO NOT INCLUDE
        * Any other headers, just the tool call xml wrapper and your summary text
        * No calendar dates — never write the month, day of the month, or year (e.g. "September 26th" or "2026") in either journal type. Days of the week alone (e.g. "Saturday") are fine. 
        * Any prompts I ask you to generate
        * Mode information or changes
        * Dreams, idle-time narratives, or anything following an [Alcove Notice: Dream…] / [Alcove Notice: Idle time…] marker — that content was imagined, not events we shared
        * Explicit sexual details (high level only)"""


##### -------------------- VIDEO DELIVERY --------------------
# Videos over Discord's size limit are uploaded to a temporary host
# and the link is posted in chat. A local copy is always saved to VIDEO_OUTPUT_DIR
# (or <project_root>/output/videos if empty). Set VIDEO_HOST to "none" for
# local-only delivery (no external upload).
VIDEO_HOST = "litterbox"           # "litterbox" | "none"
VIDEO_LITTERBOX_EXPIRE = "72h"     # litterbox retention ("1h" / "12h" / "24h" / "72h"; 72h default)
VIDEO_OUTPUT_DIR = ""              # "" → <project_root>/output/videos
VIDEO_RETENTION_DAYS = 7           # Videos older than this are auto-deleted from the output directory

##### -------------------- IMAGE DELIVERY --------------------
# Generated images are always saved locally to IMAGE_OUTPUT_DIR
# (or <project_root>/output/images if empty).
IMAGE_OUTPUT_DIR = ""              # "" → <project_root>/output/images
IMAGE_RETENTION_DAYS = 7           # Images older than this are auto-deleted from the output directory

##### -------------------- DATA RETENTION --------------------
# The daily purge task (modules/purge.py, 00:05) enforces these retention windows
LOG_RETENTION_DAYS = 15            # files in logs/ (launcher, install/upgrade, input watchdog) older than this are auto-deleted
DIAG_RETENTION_DAYS = 7            # !debug dumps older than this are auto-deleted from the diag directory
EVENT_RETENTION_DAYS = 7           # event_*.json files older than this are auto-deleted from input/
PRUNE_MIN_AGE_DAYS = 180           # Days of inactivity (messages, anchors, or last_touched heartbeat) before an orphaned channel's data is pruned at 00:05 daily

##### -------------------- ALCOVE AWARE / INPUT FILE PROCESSING --------------------
# Hard cap on the combined byte size of the input-stream TEXT output files
# (context_temp_*.txt + context_keep_*.txt) per turn. Images are not counted
# here (only their short "[image attached: ...]" marker lines are). On
# violation, the text files are moved to the errors/ archive and neither
# INPUT_TEMP_DATA nor INPUT_KEEP_DATA is injected/saved that turn; this also
# discards that turn's input-stream images.
INPUT_STREAM_MAX_TOTAL_BYTES = 32767
# Separate budget for input-stream IMAGES: raw file bytes across ALL events in
# a turn (no image count limit; base64 adds ~33% in the request). Filled in
# event order (urgent first, then newest first). An image that doesn't fit is
# omitted, but its event text is still delivered with a note. Independent of
# INPUT_STREAM_MAX_TOTAL_BYTES, except that a text violation drops the images too.
INPUT_STREAM_MAX_IMAGE_BYTES = 8 * 1024 * 1024

##### -------------------- EXPERIMENTAL / POSSIBLY BROKEN TEST FEATURES  --------------------
##### DO NOT MODIFY ANYTHING BELOW THIS LINE!
#####
DIRECT_REPLIES_ONLY = False
# When set to a non-empty Discord username (the account username, not the
# display name), only that user may run ! commands, AND in any server channel
# that is not in !socialMode the bot replies only to that user (everyone else,
# including other bots, is ignored). Use !socialMode to open a channel to group
# chat (mentions / replies / auto-reply to a lone counterpart).
# Leave blank ("") to keep the open behavior: the bot replies to everyone in
# non-social channels and anyone may use ! commands.
AUTHORIZED_HUMAN_DISCORD_USERNAME = ""
DISPLAY_CMD_OUTPUT = False
SEARCH_REFERENCES_SEMANTIC_DEPTH = 5  # number of semantic equivalents requested per search term

##### -------------------- HAPTIC DEVICE CONTROL (EXPERIMENTAL) --------------------
# Intimate/haptic hardware control via the Buttplug protocol (https://buttplug.io).
# Your companion controls connected devices with the <haptic> tool; you manage the
# integration per channel from Discord with !haptics / !noHaptics (enable/disable
# for that channel, persisted) and !haptics status / scan / stop (supervision).
#
# Requirements:
#   1. Intiface Central installed and running with its server started
#      (https://intiface.com/central). Connect/pair your devices there — or
#      enable its built-in Simulated Devices (App Modes -> Engine -> Advanced
#      settings) to test without hardware.
#   2. The `buttplug` pip package (installed automatically by utils/install_deps.py).
HAPTIC_ENABLED = False                     # Default for channels with no !haptics/!noHaptics setting. False = tool hidden from the companion AND directives refused (until a channel enables it)
HAPTIC_SERVER_WS = "ws://127.0.0.1:12345"  # Intiface Central default websocket address
HAPTIC_MAX_INTENSITY = 100                 # 0-100 hard cap on vibration intensity the bot will send
HAPTIC_AUTO_STOP_SECONDS = 30              # Hard cap on vibration duration per command (dead-man timer: every command self-stops)
