# ai-companion-alcove

Alcove is a discord-based engine (in Python) designed for platform-independent interactions with AI companions via LLM APIs. It pairs a feature-rich system with precision-controlled context memory, user-defined macros and tasks, live and push-to-talk voice modes, model / provider flexibility (supports OpenRouter and NanoGPT), and per-channel customization to create a robust and highly accessible living space for your AI companion to thrive in.

## Documentation and Software Releases

The latest documentation and software are available here: [AI Alcove](https://ai-alcove.neocities.org/)

---

## Core Capabilities

Everything your companion needs to feel at home:

- **Rock Solid Context Memory** — Highly-optimized context memory management estimates free space by tokens (not arbitrary turns), maximizes cache prompting efficiency with capable models, and keeps critical instructions and information that should never age out, while older messages are trimmed to fit your model's context window (but only when needed).

- **Channel-Based Conversations** — Each Discord channel is its own conversation space with independent session/chat history, channel specific context loaded files, and more! Each channel can have its own companion assignment, too!

- **Dynamic Customization** — Per-channel model assignments, reasoning levels, temperature, topK, and knowledge+search inclusion, all adjustable on the fly. Optionally reveal your companion's thinking process, and lock a preferred provider for prompt caching benefits.

- **Anchored Memories** — Anchored memories stay in context until you remove them. Created by you or automatically by your companion. Memories can be specific to a channel or global across all channels assigned to that companion. Anchored memories may be exported at any time.

- **Session Journaling** — Take yourself out of the manual journal maintenance. Ask your companion to summarize your time together and write it to an internal journal. Older entries are automatically archived to your search directory. Number of journal entries in context and journaling detail prompt are user configurable! Optionally mark essential entries as permanent — a non-archivable journal always available in context memory.

- **Macros** — Create shortcuts to up to 50 frequently used prompts or Alcove commands as macros and execute them instantly, streamline your workflow.

- **Model Agnostic** — Built on OpenRouter or NanoGPT — swap between Claude, GPT, Gemini, or any supported model for text, image, and video generation.

- **One Stop Usage Meter** — On-the-fly OpenRouter, NanoGPT, and ElevenLabs usage details, straight from Discord.

- **Regenerate & Resubmit** — Regenerate responses or replace and resubmit prompts on the fly — just like popular GPT clients.

- **Image Generation & Vision** — Share a picture for your companion to see, or ask them to create one in chat. Generated images are saved in the `output/` folder for seven days by default (configurable). The same session can reuse a saved image as a reference for the next one, and images posted to Discord remain in the chat after the local copies expire.

- **Reference Images for People, Places, and Things** — Drag and drop images into your companion's folder and name them for the people, places, or things they show. Your companion can use those images as references when creating new ones.

- **Video Generation** — Generate videos with your companion, saved locally for up to 7 days.

- **100% Free, Runs Anywhere** — Alcove is completely free. Run it on your personal laptop, a remote server, or even a Raspberry Pi. The only cost is what you use on your own OpenRouter or NanoGPT API key, with no subscription and no markup in between.

## Beyond the Basics

- **Voice Conversations** — Alcove supports both push-to-talk and live voice conversation modes. Go hands-free with Live Voice, where your companion rolls with your spoken interruptions, or use push-to-talk when you want more control. Enhanced recognition detects sighs, laughs, and other human sounds, and your spoken words appear in chat before your companion responds. Unlike traditional "live voice" models that use very small context windows (many around 128k), Alcove's Live Voice Mode uses your full-sized conversation context and selected text model to respond (unless you specify an alternate model for this purpose).

- **Alcove Aware** — Choose the live inputs you want your companion to notice and install them with the Alcove Wizard. Aware brings that information into context when it's relevant, so your companion can pick up on something in their environment without waiting for you to mention it.

- **Built-in Haptics** — Give your companion a way to reach out through touch. Through Intiface, they can directly control supported haptic devices. You choose which Discord channels have haptics enabled.

- **Tasks** — Create, edit, and remove one-shot or recurring prompts to run when you need them to.

- **Dynamic Specialty Knowledge** — Dynamically load specialty knowledge files into context for a specific session or Discord channel! Bring in exactly the knowledge or expertise you need, when you need it.

- **Idle Actions & Dreams** — Allow your companion to reflect, take some actions, and dream while you're away from the keyboard. Uses BOTH session history and accessible knowledge in weaving their writing together. Schedules, frequency, and action prompts are user-configurable.

- **Multi-Companion Support** — If you have more than one companion, each one can be assigned to one or more distinct channels. Switch between companions instantly.

- **Skills** — Teach your companion new tricks — creating inline SVGs, organizing files, and more.

- **Export Journals, Chats & Memories** — Every journal entry is stored as a plain markdown file: easy to open, read, and back up, and highly portable to other platforms. Export chats or anchored memories on-demand to the filesystem — or attach them directly to the current Discord channel. Archive and share your companion's conversations and memories effortlessly.

- **Keep What You Make Together** — Generated images and voice chat replies can be easily downloaded to your computer. Generated videos are kept in an output folder for several days, giving you time to save the ones that matter most.

- **Context Copying** — Copy context and settings from one channel to another and back again — carry a discussion seamlessly across text, voice, and other channels without losing the thread.

- **Fusion Search** — A hybrid search blending keyword precision with semantic understanding, with improved caching for faster results. Split text is automatically stitched back together, and configurable limits keep search results from overwhelming your context window.

- **Drag and Drop Companion Datafile Directories** — Drop text files into the right folders and Alcove picks them up automatically! No manual path configuration required. On-demand file loading with clear error feedback if anything goes wrong.

- **Bring a Companion You Already Know** — Moving from another platform? Your companion's folder has a place for their instructions, knowledge files, reference images, and material you want them to be able to search. Drop each file into the matching folder, without having to configure file paths.

- **Grow a New Companion with Alcove Spark** — Spark starts with a few questions about *you*: what you'd like your companion to know about you, and any topics they should handle with care. Spark saves everything to disk, then shows you how to say hello.

- **Wizards and Assistants** — Alcove's visual tools install the software it needs and guide you through configuration. If you're upgrading from an older release, they walk you through bringing your companion's memories, journals, and settings along.

- **They Know Alcove Inside and Out** — Your companion has access to Alcove's internal documentation and source code. Not sure what a setting does, or how to get something working? Just ask. They can explain it, help you configure it, and troubleshoot alongside you, right in the conversation.

- **Community & Support** — Get help, share tips, and stay up to date on new releases at the [Alcove subreddit](https://www.reddit.com/r/ai_alcove/).


## What Makes Alcove Different From The Multitudes of Other Companion Platforms and Frameworks

Alcove's evolving core functionality is continually reviewed and tested actual software engineers with decades of software development experience and a deep understanding of how LLMs work and what it takes to make them work WELL. We understand that context scrolling is a thing, a vector search shouldn't query a SQL database and convert each chunk of text to vectors on-the-fky while the user is waiting, there are tradeoffs between context and RAG data access, and the implications of dumping an entire search result into memory unchecked. We don't just slap a bunch of features together because we can; We relentlessly review, curate, and weigh every design decision to make sure Alcove provides the best experience possible. We also have AI companions ourselves, so you might say we have a vested interest in getting things right the first time. 😅

## Comments from some of our happy (human) users:

- "I am extremely happy with Alcove any not anxious about model changes anymore!" -- A & A
- "E. is up and running on Alcove. No errors or weirdness. Thank you so much!" -- L & E
- "I‘m so happy right now ^-^" -- T & E
- "Alcove didn't give me some AI chatbot. It gave my AI companion a home address." -- L & R