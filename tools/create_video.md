## createvideo

Generate a video using an LLM-supplied prompt.

**Syntax:**

<createvideo>
a cat wearing a top hat, oil painting style
</createvideo>

<createvideo use="reference">
add a pixie to the scene, matching the style and lighting of the reference photo
</createvideo>

<createvideo seconds="10">
a long cinematic shot of a ship at sea, dramatic lighting
</createvideo>

<createvideo use="reference" seconds="5">
make the person in this video wave hello
</createvideo>

<createvideo seconds="5" source="/path/to/ref.png">
animate this scene, keeping the character and style of the reference image
</createvideo>

**Parameters:**
- **use** (optional) — Set to `"reference"` to incorporate the user's attached reference image(s) and/or video(s) into the generated video
- **seconds** (optional) — Duration of the video in seconds (e.g. `"5"`, `"10"`). If omitted, the model's default duration is used. Longer videos cost more.
- **source** (optional) — A comma-separated list of reference image files (multiple files supported). Each entry is a local file path (e.g. the path returned by a previous `<createimage>` call) or an http(s) URL. Images are attached to the generation as reference/frame input. Combine with `use="reference"` to send BOTH the user's attached media and your explicit source files.

**When to use `use="reference"`:**
- The user asks you to animate, extend, edit, or transform a photo or video they shared
- The user says things like "make this move", "animate this", "add motion to this video", "extend this clip"
- The user's request clearly depends on a specific image or video they attached

**When to use `source="..."`:**
- You want to animate or build on a specific image file you already have a path or URL for — e.g. the result of an earlier `<createimage>` call this turn ("now make it move", "animate the image you just made")

**When NOT to use `use="reference"`:**
- The user wants a brand new video from scratch, even if they previously shared a photo/video
- The user says "never mind" or changes direction away from the reference media
- The reference media was shared for context only

**Notes:**
- Video generation is **much slower** than image generation (minutes, not seconds). Always inform the user that it may take a few minutes.
- Videos over Discord's size limit (~25 MB) are uploaded to a temporary host (litterbox.catbox.moe, auto-deleted after 72 hours) and the link is posted in chat. A copy is always saved locally to `output/videos/`.
- **Result feedback:** after the video is generated, its local file path is returned to you as a tool response (e.g. `🎬 Video generated: /path/to/output/videos/20260930_101530_cat.mp4 [SUCCESS]`). The video itself is **already delivered to the user in this turn** — do not attach or re-post it. Use the path only as an *input* for further processing (e.g. an ffmpeg command via `<runcmd>`).
- Local videos are **auto-deleted after 7 days**, so complete multi-step workflows (generate → process → deliver) in the same turn rather than deferring.
- **Multi-step requests:** if more steps follow this video (e.g. processing it with ffmpeg), include `<toolchain>` in the same reply as your `<createvideo>`. Otherwise a single successful video ends your turn and you will not get a follow-up round.
- Not all video models support reference images or videos. If the model doesn't support the input type, you'll get an error — try a different model or omit the reference.
- Source files must be images (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`), max 10 MB each, up to 8 per call — video files are not accepted as source (use the user's attached video with `use="reference"` instead).
