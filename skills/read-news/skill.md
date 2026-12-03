---
name: read-news
description: Fetches current news headlines from BBC News RSS feeds with quick one-line summaries and article links. This skill should be used when the user asks for news, headlines, or current events — such as "what's in the news", "catch me up on the headlines", "any tech news?", or wants a news digest with links that the user or the companion can follow for the full story.
---

# Read News

## Overview

Fetch live news on demand: run `scripts/fetch_news.py` to pull current BBC News headlines — each with a one-line summary and a direct article link — then present them in chat as a scannable digest. The links are clickable for the user, and any story can be followed deeper by fetching the full article via the `readweb` directive when the user wants more than the summary.

## When to Use

Trigger this skill when the user asks things like:

- "What's in the news?" / "What's happening in the world?"
- "Catch me up on the headlines"
- "Any news today?"
- "Give me the tech news" / "What's new in science?" (topic-specific requests)

For questions about one specific known event, use `websearch` or `readweb` directly instead — this skill is for a general headline digest.

## Workflow

### STEP 1 — Fetch the headlines

Use the `runcmd` directive to execute the fetch script:

```
<runcmd>
<python_executable_name> <skill_directory>/scripts/fetch_news.py
</runcmd>
```

Topic-specific (valid topics: `world`, `uk`, `business`, `technology`, `science-environment`):

```
<runcmd>
<python_executable_name> <skill_directory>/scripts/fetch_news.py --topic technology
</runcmd>
```

Multiple topics (yields 5 headlines per topic instead of 15):

```
<runcmd>
<python_executable_name> <skill_directory>/scripts/fetch_news.py --topic world,technology
</runcmd>
```

Explicit per-topic limit:

```
<runcmd>
<python_executable_name> <skill_directory>/scripts/fetch_news.py --topic business --limit 8
</runcmd>
```

Defaults: topic is `world`; one topic yields up to 15 headlines, multiple topics yield 5 each.

**Expected output (stdout):** a single JSON document:

```json
{
  "source": "BBC News RSS (https://www.bbc.co.uk/news)",
  "fetched_at": "2026-11-12T15:04:05-05:00",
  "topics": ["world"],
  "headlines": [
    {
      "title": "US envoys meet Zelensky in Dublin after talks with Putin",
      "summary": "US envoy Steve Witkoff says President Putin has agreed to European negotiators joining talks.",
      "link": "https://www.bbc.com/news/articles/cwrkgmymk55zo",
      "published": "Thu, 12 Nov 2026 21:00:42 GMT",
      "topic": "world"
    }
  ]
}
```

**Exit codes:** `0` = success; `1` = network/fetch failure (all feeds failed); `2` = usage or parse failure (invalid topic, bad XML, or no headlines). Warnings on **stderr** mean some requested feeds failed but others succeeded — present what was returned.

### STEP 2 — Parse the JSON output

Read the JSON from STEP 1's stdout. Each headline entry provides `title`, `summary`, `link`, `published`, and `topic`. These fields drive STEP 3's presentation and STEP 4's follow-up.

**Common pitfall:** relaying the raw JSON to the user. The user sees a digest, never JSON.

### STEP 3 — Present the digest in chat

Write the digest directly in the reply. Lead with a one-line framing that names the source and freshness (e.g. "Here's what's making news right now (BBC World, pulled just a minute ago):"), then a numbered list where **each headline is a clickable link** followed by its one-line summary:

```
1. **[US envoys meet Zelensky in Dublin after talks with Putin](https://www.bbc.com/news/articles/cwrkgmymk55zo)** — Putin has agreed to European negotiators joining the next round of Ukraine talks.
2. **[Russian warship hit by Ukrainian drone in Gulf of Finland](https://www.bbc.com/news/articles/cmn0d33zz34zo)** — thought to be the first Ukrainian drone attack on a Russian ship in open Baltic waters.
```

Formatting rules:

- Every headline must be a markdown link using the `link` field — that link is what lets the user open the full article.
- Keep each entry to roughly one line: headline, then summary. Condense a summary's wording if needed, but never expand it with outside facts.
- For multiple topics, group entries under short topic headers (e.g. **World**, **Technology**).
- Close by offering a deeper dive: "Want me to pull up the full article on any of these?"

**Common pitfall:** listing headlines as plain text without links. That defeats the point of this skill.

### STEP 4 — Follow a story deeper (conditional)

When the user picks a story or asks questions the summary can't answer, use the `readweb` directive with that article's `link` from STEP 2 to pull the full article, then answer from its content:

```
<readweb>
https://www.bbc.com/news/articles/cwrkgmymk55zo
</readweb>
```

After reading, give the user the details they asked for, citing the article. Only follow links that came from the script's JSON output.

## Rules

1. **Never invent details beyond the summaries.** If more depth is needed, fetch the article via `readweb` rather than speculating.
2. **Only use article links from the script's output.** Never construct or guess a news URL.
3. **Attribute the source and freshness** — mention BBC News and that the headlines were just fetched (use `fetched_at`/`published` if the user asks how current they are).
4. **On non-zero exit, report the failure honestly** — include the stderr message, offer to retry or try another topic. Never fabricate headlines to cover a failure.
5. **Present a digest, not a newscast.** Natural framing, scannable list, no broadcast-voice theatrics.

## Common Failure Modes

- **Dumping raw JSON into chat.** Always format as the numbered digest.
- **Omitting the links.** The user cannot follow up without them.
- **Fabricating article details.** The summary is all that is known until `readweb` fetches the article.
- **Guessing topic names.** Only the five valid topics exist; if the script exits 2 with an "unknown topic" error, correct the topic name and rerun.
- **Declaring success on failure.** If the script exited non-zero, no headlines were fetched — say so.

## Script Reference

- `scripts/fetch_news.py` — fetches BBC News RSS feeds (stdlib-only, no dependencies) and prints JSON to stdout. Adapts the worldevents input agent's HTTPS/CA handling: on machines without a usable CA bundle it prints platform-specific fix instructions and exits 1.

  **Arguments:** `--topic` (comma-separated; valid: world, uk, business, technology, science-environment; default world) · `--limit N` (headlines per topic; default 15 for a single topic, 5 per topic for several).

  **Exit codes:** `0` = success · `1` = all feeds failed / no usable CA bundle · `2` = invalid topic or limit, XML parse failure, or no headlines found.

  **Stdout:** the JSON document shown in STEP 1. **Stderr:** warnings for partially failed feeds (exit is still 0), or errors on failure.
