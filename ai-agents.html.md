# For AI agents

`liaise` ships artifacts for coding agents alongside its code. This page lists
them, says where each lives in the repository, and points at the
machine-readable copies of this documentation.

## Skills

Skills are folders holding a `SKILL.md` (the [Agent Skills](https://agentskills.io) format): a description that tells an agent when to use it and a body with the procedure. Install one into your agent with `gh skill` (any host: `--agent claude-code`, `copilot`, `cursor`, `codex`, `gemini`), or use the copy bundled in the wheel.

### `liaise`

Use when running liaise as its owner, such as onboarding a partner or a subject, reading liaise status, holding and unholding work, looking into the unrouted queue, migrating a 0.0.x liaise config to 0.1, turning on reviews of a partner’s pull requests, posting a held review verdict, or explaining what a liaise label on a GitHub issue or pull request means. Triggers on “review pat’s pull requests”, “let liaise merge”, “liaise review”, “what does liaise:pr-approved mean”, “post the review”, “add a partner to liaise”, “onboard  to liaise”, “add a subject to liaise”, “check liaise status”, “what is liaise waiting on”, “hold liaise”, “pause liaise for ”, “unhold”, “why is this issue unrouted”, “migrate my liaise config”, “what does liaise:needs-owner mean”, “why hasn’t liaise picked up this issue”, “send the liaise draft”, “approve this draft”, “reject a draft”, “message someone through liaise”, “ask the partner a question outside a case”, “liaise message send”.

Source: [`.claude/skills/liaise`](https://github.com/thorwhalen/liaise/tree/HEAD/.claude/skills/liaise).

## Instruction files

Files agents read before working in this repository.

- [`.claude/CLAUDE.md`](https://github.com/thorwhalen/liaise/tree/HEAD/.claude/CLAUDE.md): read by Claude Code

## Machine-readable documentation

This site publishes the same documentation in forms that fit an agent’s context window:

- [`llms.txt`](https://thorwhalen.github.io/liaise/llms.txt): an index of every page with a one-line description ([llms.txt](https://llmstxt.org) format)
- [`liaise.md`](https://thorwhalen.github.io/liaise/liaise.md): the whole documentation as one Markdown file
- `<page>.html.md`: a rendered Markdown twin of every page, advertised from each page’s `<head>` with `<link rel="alternate" type="text/markdown">`
- [`objects.inv`](https://thorwhalen.github.io/liaise/objects.inv): the Sphinx inventory: a symbol-to-URL index (`sphobjinv convert plain objects.inv -`)
