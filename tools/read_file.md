## readfile

Read a text file from the local filesystem into your context (source code, logs, notes, CSV/JSON, configs, etc.). Also lists the entries of a directory. The path goes in the `path` attribute or the body.

**Syntax Example:**

<readFile path="/path/to/file.txt">
</readFile>

<readFile>
/path/to/file.txt
</readFile>

**Paging through large files (all optional, quotes required):**

<readFile path="/var/log/app.log" offset="1201" limit="400">
</readFile>

- **offset** — first line to return (1-based). Default `1`. A negative number counts from the end: `offset="-100"` returns the last 100 lines.
- **limit** — maximum number of lines to return. Default: as many as fit.
- **byte_offset** — start at a byte position instead of a line (negative = from the end, e.g. `byte_offset="-60000"` for the last ~60 KB). Use this for files with enormous lines (minified JS, single-line JSON) or files too large to count lines in. Cannot be combined with `offset`/`limit`.

**What you get back:**
- A header with the file path, total size in bytes, and which lines (or bytes) were returned, plus the total line count when known.
- The file content exactly as stored — lines are never shortened.
- A final line telling you whether you reached the end of the file or exactly which `offset` / `byte_offset` to use to continue.

**Notes:**
- A single call returns at most the larger of 64 KB or 15% of your remaining context. If a file is bigger, follow the continuation hint to read the next section — only keep reading while you actually need more.
- Prefer `offset`/`limit` to jump to the part you need rather than reading a whole large file.
- Text encodings (UTF-8, UTF-16/32 with BOM, Windows-1252) are detected automatically.
- Binary files are refused. Use `<readImage>` for images and `<runCmd>` with a converter/extractor for PDFs, archives, spreadsheets, etc.
- This reads files. To search many files or pipe through other tools, use `<runCmd>`. To write a file, use `<writefile>`.
- Not available when `!socialMode` is active or in autonomous contexts.
