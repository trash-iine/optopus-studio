# 0023. Keep driving Claude Code and Codex, and when to add another way

- Status: Proposed
- Date: 2026-12-22

## Context

The studio drives two agents, each through its vendor's own interface: Claude through the Agent
SDK (ADR 0003), Codex through `codex app-server` (ADR 0012). This record looks at how other
applications reach several models, at where the studio's way ends, and at what to do then. The
sources were read on 2026-12-22, and their terms and interfaces change often.

## How others do it

1. **Drive each vendor's agent**, as the studio does.
   [T3 Code](https://github.com/pingdotgg/t3code/blob/main/docs/internals/03_providers.md) keeps
   an adapter per agent, and what is above it reads the capabilities an adapter declares, never
   its name. [OpenCode](https://opencode.ai/docs/claude-agent) runs Claude Code for the user's
   plan, with OpenCode's tools in place of Claude Code's.
2. **Drive agents over the Agent Client Protocol.**
   [Goose](https://github.com/aaif-goose/goose/blob/main/documentation/docs/guides/acp-providers.md)
   replaced its own Claude Code and Codex integrations with it, and T3 Code uses it for every
   agent it has no adapter for. Claude and Codex are reached through adapters from npm.
3. **Call the models' APIs and own the loop.**
   [Aider](https://aider.chat/docs/llms/other.html) does so through LiteLLM, and
   [OpenCode](https://opencode.ai/docs/providers) through provider packages and the models.dev
   catalog. Any model with an API can be used, local ones too. The application then owns context
   compaction, prompt caching and each provider's rules, such as handing
   [thinking blocks](https://docs.litellm.ai/docs/reasoning_content) back with tool results, and
   the user pays per token.

## Where the studio's way ends

- **Models**: only Claude and Codex. Gemini, or a model on the user's own machine, has no
  vendor's agent the studio can drive in the same way.
- **Terms**, which matter because the repository is public:
  - Anthropic says that developers of products built on the Agent SDK
    [should use API keys](https://code.claude.com/docs/en/legal-and-compliance), and does not
    permit them to offer a claude.ai login. The page does not address an open-source tool a
    person runs on their own machine with their own login. The studio drops an exported API key
    (ADR 0003), so today it offers no way to follow the recommendation.
  - OpenAI lets local and open-source applications
    [go on using](https://learn.chatgpt.com/docs/app-server.md) the app-server's login,
    recommends moving to
    [Sign in with ChatGPT](https://developers.openai.com/siwc/token-sharing-open-source.md), and
    has never permitted the login for commercial or hosted services.
- **Codex's interface**: dynamic tools are still marked experimental, and behave differently
  from model to model (ADR 0022).
- **Switching agents** hands over the text of the chat, cut to its latest part. An agent sees
  earlier images only by asking for them (ADR 0022), and earlier tool results not at all.

## Proposal

Keep both backends as they are: images needed no other way to connect, and nothing above is
urgent for someone using their own logins. Take the step that fits when its reason comes up.

| When | Then |
|---|---|
| the studio is handed to others, or the terms for Claude tighten | allow an API key, only when the user chooses it for the project; an exported key is still never picked up by itself (amends ADR 0003) |
| Gemini or a local model is needed | a third `Backend` that calls a model's API and runs the loop itself (way 3) |
| dynamic tools go away or break | serve the tools over MCP (ADR 0012, option 2) |
| ACP gets a standard way to turn off an agent's own tools | look again at way 2 (ADR 0012, option 5) |

For another model, way 3 fits the studio better than way 2. The studio's agent works only through
the studio's tools, so most of what a coding agent brings would have to be turned off, and
[ACP's session setup](https://agentclientprotocol.com/protocol/session-setup) describes no
standard way to do that. A loop of the studio's own has no other tools to begin with, and takes
`Tools.specs()` as it is.

Whatever is added, what a model can do is declared in `ModelChoice`, as `images` is, and read from
there; code outside a backend does not ask which agent it is.

## Consequences

- Nothing changes until one of the reasons above comes up; each step would get its own record.
- Way 3 means keys in the studio, a bill per token, and compaction to write and maintain.
- Until an API key is allowed, whether using the studio on a Claude login is within Anthropic's
  terms is for each user to judge.
