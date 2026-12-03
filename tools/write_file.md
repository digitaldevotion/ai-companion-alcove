## writefile

Write content to a specified file when requested by the user. There is no size limit on the content you write (apart from what fits in a single reply — use `mode="append"` to build larger files across several calls).

**Syntax Example:**

<writefile path="/path/to/file.txt">
Your content here
multiple lines
etc.
</writefile>

**Parameters:**
- **path** (required) — Absolute or relative file path, specified in the path attribute
- **mode** (optional) — how to treat an existing file. Quotes are required.
  - `new` (default) — never touches an existing file. If the path is already taken, the content is saved next to it under a datestamped name and the result tells you the final path.
  - `append` — add the content to the end of the file (created if it doesn't exist). Use this to write a large file in several chunks, one `<writefile mode="append">` per chunk.
  - `overwrite` — replace the existing file's contents. This is destructive: ONLY use it when the user has explicitly asked you to replace that file.

**Notes:**
- Call this tool when specifically asked to CREATE or WRITE a file by the user. Keep the output inline unless user specifically asks
- By default, files should be saved to the user's desktop folder
- Content is written verbatim (UTF-8) — do not wrap it in markdown code fences
- Parent directories are created automatically
- The result reports how many characters/bytes were written and the final path
- `<output>` is the legacy name for this tool and still works, but use `<writefile>`
