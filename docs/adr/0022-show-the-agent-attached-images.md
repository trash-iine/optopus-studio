# 0022. Show the agent the images a user attaches

- Status: Accepted
- Date: 2026-12-22

## Context

A task often starts from something that is not a table: a photo of a schedule on a wall, a sketch
of a layout, a map, a screenshot of the tool in use today. The chat took only tables and JSON
(ADR 0004), so the user had to type such a thing out. Claude and Codex both read images.

## Options

1. A separate step reads the image into a table before the agent sees it.
2. The agent gets a path or a name, and looks at the image through a tool when it wants to.
3. The image goes to the model with the message it was attached to, and a tool shows it again.

## Decision

Option 3.

- **Files**: PNG, JPEG, GIF and WebP, which both agents read, kept in `uploads/` like the other
  attachments and exported with the project (ADR 0007). The content has to match the suffix.
  An image never replaces another of its name, since every pasted one is called `image.png` and
  the chat goes on showing the earlier ones.
- **Size**: the browser scales an image down to 2576 px on its longest edge, the most Claude
  uses, and to 3.5 MiB, before it uploads it. The agent's service refuses larger ones, and as an
  image stays in the conversation, it would refuse every later turn too. The server checks the
  bytes and decodes nothing, so it needs no imaging library.
- **The message**: `UserMessage` and `ChatEntry` carry the images' names. Claude gets them as
  base64 image blocks, Codex as `localImage` inputs.
- **Looking again**: `preview_upload` answers with the image when it is given one. An agent that
  joins a conversation, after a switch (ADR 0012) or an import, gets the text of the chat only,
  and sees its images this way. It is not a new tool because a resumed Codex thread keeps the
  tools it was started with.
- **Codex and a tool's images**: the studio puts them into the turn with `turn/steer`. A dynamic
  tool may answer with an `inputImage`, but models in code mode call tools from JavaScript,
  where it arrived as the text of a data URL, cut short (seen on Codex 0.153.4).
- **What the model reads**: `ModelChoice.images` says whether a model reads images, from Codex's
  `inputModalities`; the chat does not send one to a model that does not.
- **The data**: `model.py` never reads an image. The agent writes what it read into
  `instance.json` and lists it in its reply for the user to check, so a revision is still
  reproducible from its own files (ADR 0004).

The first option needs a second model call and loses what is not a table. The second costs a
round trip for each image, and leaves it to the agent whether to look.

## Consequences

- A model can misread a digit, and nothing in the studio notices; the list in the reply is the
  user's check. For more than a few dozen numbers a file is still the better way.
- Images use the agent's context and the user's plan on every turn after them.
- Text in an image reaches the agent, as a table's cells do. The system prompt calls it material,
  not instructions, and what it could make the agent do is bounded as ADR 0016 describes.
- An app's inputs are unchanged: it has no agent to read an image.
- An older studio cannot import a project whose chat has images. One without them is written as
  before.
