---
name: alcoveDocs
description: Enables quick read-only access to Alcove's official online documentation, instructions for downloading Google Doc content, etc. Use when a user asks about Alcove documentation/manuals, Alcove !commands, Alcove behaviors, etc. needs help finding docs, or wants to read/download a specific Alcove guide.
---

## Documentation Site Links

The following URLs are currently available on the documentation site. You will HAVE to reformat them to read them programatically (See next section):

* Upgrade Manual & New Features - https://docs.google.com/document/d/1kTJf2ZHXrAIUb5miERUqNbcLQsnsmNgf1uQ0BwqGRJ4/edit?usp=sharing
* Online Services Setup - https://docs.google.com/document/d/1qVri87a9LC4fgQX0LgBno72e-VpU8_7fQbj4qDA6Y4w/edit?usp=sharing
* Alcove Engine Download, Installation, and Setup - https://docs.google.com/document/d/1CMgRXCX9RjRY6g5i3_22wCXgeMgWOzEU6bWlBERxGto/edit?usp=sharing
* User's Guide - https://docs.google.com/document/d/1ly8YH_NEt9gpiFjSIeEecZVPCZrGf6JEM5WweLvLvPA/edit?usp=sharing 
* Advanced Features Guide - https://docs.google.com/document/d/14jzqcJQ6x-cpUuvd6csJCudPLxU6BrrU56gGXurpywQ/edit?usp=sharing
* Config.py Parameter Reference - https://cubeebuc.s3.dualstack.us-east-1.amazonaws.com/alcove/reference/alcove_config_reference_3_5.html


## Reading Google Docs Linked from the Documentation Site

The Google Docs on the documentation site are shared as "Anyone with the link" but require JavaScript to render in a browser. To read their content programmatically, use Google's **export endpoint**:

### Export URL Format
```
https://docs.google.com/document/d/{DOCUMENT_ID}/export?format=txt
```

### How to Find the Document ID
From any Google Docs share link in the format:
```
https://docs.google.com/document/d/1qnjuomZicKJFnnURYWTsnNm-lEeNZgH-4qVn_6FrZ-M/edit?usp=sharing
```
The document ID is the long string between `/d/` and `/edit`:
```
1qnjuomZicKJFnnURYWTsnNm-lEeNZgH-4qVn_6FrZ-M
```

### Methods to Fetch Content

**Using the `runcmd` tool to read the documentation:**

```
<runCmd>
curl -s -L https://docs.google.com/document/d/{DOCUMENT_ID}/export?format=txt
</runCmd>
```

⚠️ Note: Using the regular `/edit?usp=sharing` URL with `readweb` will return a "JavaScript not enabled" page. Always use the `/export?format=txt` endpoint instead.

## Source Code

The Alcove source code can also be examined (for read-only purposes only) if questions come up about specific variables in the config.py or config_template.py files that can't be found in the user manual. The source code URL is:

**https://github.com/digitaldevotion/ai-companion-alcove**