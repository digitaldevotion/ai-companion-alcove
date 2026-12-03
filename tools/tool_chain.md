## toolchain

Declare that the user's request is a multi-step process, so the system keeps running tool rounds until you are done.

**Syntax:**

<toolchain>
create a base image, then add 3 random elements one at a time
</toolchain>

**Parameters:**
- The body is an optional one-line plan. It is echoed back to you in the tool response.

**When to use:**
- The user asks for a sequence where a later step depends on the result of an earlier tool call (e.g. "create an image, then make 3 more edits to it", "generate an image, then animate it", "download this, process it, then post the result")
- Put `<toolchain>` in your FIRST reply of the sequence, together with the first step's tool call(s)

**When NOT to use:**
- A single, standalone tool call (e.g. one image on request) — no chain needed
- Steps that are independent and can all be emitted in one reply

**How a chain runs:**
1. First reply: `<toolchain>` plus the first step's tool call(s). Do ONE step per reply when later steps need the earlier results (e.g. the file path of the generated image).
2. You receive the tool results and continue with the next step. You do not need to repeat `<toolchain>` in later replies; the chain continues as long as each reply contains tool calls.
3. When all steps are finished, reply with plain text and NO tool calls. This ends the chain.

**Notes:**
- Without `<toolchain>`, a single successful image/video creation ends your turn immediately and you will NOT get a chance to run the next step.
- Chains are limited to a fixed number of tool rounds per request; plan accordingly.
