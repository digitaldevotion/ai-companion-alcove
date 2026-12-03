## createimage

Generate an image using an LLM-supplied prompt.

**Syntax:**

<createimage>
a cat wearing a top hat, oil painting style
</createimage>

<createimage use="reference">
add a pixie to the scene, matching the style and lighting of the reference photo
</createimage>

<createimage source="/path/to/ref.png, https://example.com/ref.jpg">
a cat wearing a top hat, matching the style of the reference image(s)
</createimage>

**Parameters:**
- **use** (optional) — Set to `"reference"` to incorporate the user's attached reference image(s) into the generated image
- **source** (optional) — A comma-separated list of reference image files (multiple files supported). Each entry is a local file path (e.g. a path returned by a previous `<createimage>` call) or an http(s) URL. Images are attached to the generation as reference input.

**When to use `use="reference"`:**
- The user asks you to modify, edit, add to, or transform a photo they shared
- The user says things like "use this photo", "add yourself to this picture", "make it look like this", "change the background of this image"
- The user's request clearly depends on a specific image they attached

**When to use `source="..."`:**
- You want to build on a specific image file you already have a path or URL for — e.g. the result of an earlier `<createimage>` call this turn, or an image you saved with `<writefile>`/`<runcmd>`
- The user asks you to iterate on a previously generated image ("make another one like that", "change the hat color in that image you made")
- Combine with `use="reference"` to send BOTH the user's attached photos and your explicit source files (they are merged)

**When NOT to use `use="reference"`:**
- The user wants a brand new image from scratch, even if they previously shared a photo
- The user says "never mind" or changes direction away from the reference image
- The reference image was shared for context only (e.g. "what does this look like?" → describe it, don't generate from it, unless they ask you to generate an image based on it)

**Notes:**
- Not all image models support reference images, and limits vary by model. If the model doesn't support references, you'll get an error — try a different model or omit the reference.
- Source files must be images (`.png`, `.jpg`, `.jpeg`, `.gif`, `.webp`), max 10 MB each, up to 8 images per call.
- **Result feedback:** after the image is generated, its local file path is returned to you as a tool response (e.g. `🎨 Image generated: /path/to/output/images/20260930_101530_cat.png [SUCCESS]`). The image itself is **already delivered to the user in this turn** — do not attach or re-post it. Use the path only as an *input* for further steps (e.g. `<createvideo source="...">` to animate it, `<createimage source="...">` to iterate on it, `<readimage>` to view it, or `<runcmd>` to process it).
- Local images are **auto-deleted after 7 days**, so complete multi-step workflows (generate → process → deliver) in the same turn rather than deferring.
- **Multi-step requests:** if the user wants more steps after this image (e.g. "make an image, then add three more elements one at a time"), include `<toolchain>` in the same reply as your first `<createimage>`. Otherwise a single successful image ends your turn and you will not get a follow-up round.
