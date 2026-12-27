## alcoveCommand

Run one of a small set of Alcove's own `!commands` on the user's behalf. The command returns its instructions to you as a tool result; you then carry them out in your next reply.

**Syntax Examples:**

<alcoveCommand>!updateJournal</alcoveCommand>

or

<alcoveCommand>!updateJournal perm</alcoveCommand>

**Supported commands:**

    - `!updateJournal` — returns the instructions for writing a regular journal entry. Follow them by replying with an <autoJournal> tool call.
    - `!updateJournal perm` — returns the instructions for writing a permanent, never-archived journal entry. Follow them by replying with a <permJournal> tool call.

Any other command is rejected.

**Directive Usage Notes:**

    - Only use this tool when the user expressly asks you to update the journal, or when a scheduled task's prompt asks you to. Otherwise it creates too many noisy entries.
    - Call it once per request. The tool result contains the journaling instructions — do not call it again; write the journal entry using the tool call it names.
    - Do not announce the tool call itself in your reply.
