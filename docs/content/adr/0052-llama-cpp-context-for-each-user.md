<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0052 llama.cpp: tokens for each session, not one shared cache

- Status: proposed
- Date: 2026-12-21

## Context
OrbitalWindow started llama.cpp with `--ctx-size <tokens> --parallel <sessions> --kv-unified`
(ADR 0039, ADR 0050). All sessions then share **one** KV cache of `<tokens>`, and each session can
use up to `<tokens>` of it. The dashboard and the OpenCode help page tell clients that they have
`<tokens>`.

On the office server (Radeon AI PRO R9700, Qwen3.6-35B-A3B UD-Q4_K_M, Vulkan, 65,536 tokens,
2 sessions), two OpenCode sessions sent prompts of 48K and 35K tokens. Each one was in the
context, but together they were more than the shared cache. llama.cpp then stopped **both**
requests with `Context size has been exceeded`. OpenCode sent both again, and they failed again
together, about every 28 seconds. The sessions could not continue (#120).

A longer shared context does not fix this. With 128,256 tokens shared by 2 sessions, two
prompts of 103K tokens sent at the same time through the API were both stopped; the LLM gateway
sent one again, and it passed only after 162 s. A slot also keeps the tokens of its last request in
the shared cache when it is idle, and OpenCode sends more than one request at the same time
(subagents, titles, summaries), so OpenCode failed even with its limit at 64K of the 128K.

An agent such as OpenCode sends the whole conversation with each request, and it compacts the
conversation only when it comes near the context it was told. It cannot know how much of a
shared cache other people use. A shared cache is good for short chats, but it makes agents fail.

The page and this ADR say "tokens per session" and "sessions at the same time": Martin found them
easier to understand than "context" and "users" (#120). The form field "Users at the same time"
(ADR 0050) is renamed to "Sessions at the same time". The setting is still stored as `ai_users`.

## Decision
- **llama.cpp gives each session its own cache of the full tokens per session.** OrbitalWindow
  starts it without `--kv-unified` and with `--ctx-size <tokens per session> × <sessions>`.
  llama.cpp then gives each slot `ctx-size / parallel` tokens. The tokens per session are rounded
  up to whole 256-token blocks first, so the division is exact.
- **The tokens in the AI form, on the dashboard and in the help pages are per session.** The
  dashboard and the API details say "N tokens per session, M sessions". Each start keeps its
  sessions in `ai_sessions.sessions`.
- **The fit check counts the cache of the full-attention layers once for each session**
  (`fit.estimate(..., contexts=sessions)`). The suggested and the longest tokens per session that
  fit are for each session. The estimate shows "cache … for N tokens per session × M sessions".
- vLLM does not change. It shares one cache too, but when the cache is full it makes a request
  wait (or computes it again later) instead of stopping it.

Measured on the office server with this change (`--ctx-size 256512 --parallel 2`, so 128,256
tokens per session, 2 sessions): llama.cpp reported `n_ctx_slot = 128256, kv_unified = 'false'`,
the same two 103K prompts both answered correctly, with no "Context size has been exceeded" error,
next to a running OpenCode session. The GPU used 27.3 GB of 34.2 GB, 2.7 GB more than with the
shared cache.

## Consequences
- One session's long request never makes another session's request fail. Each client has the
  tokens it was told, so OpenCode's compaction works as it should.
- A request that is longer than the tokens per session fails at once with llama.cpp's clear
  "exceeds the available context size" error, which OpenCode answers with compaction.
- The cache costs more GPU memory: it is multiplied by the sessions at the same time. For hybrid
  models with few full-attention layers this is small (Qwen3.6-35B-A3B: about 1.25 GiB per session
  at 64K). For dense models it is large (Qwen3-8B: 144 KiB a token, so 4 sessions × 40K need about
  22 GiB). On a small GPU the page then suggests fewer tokens per session, or the admin chooses
  fewer sessions.
- On amdai with 10 sessions and Qwen4-35B-A3B, the tokens per session that fit may be fewer than
  64K. The "sessions at the same time" setting is how an admin chooses between more sessions and
  more tokens for each.
- llama.cpp can no longer share the cache of a prompt between slots (the same system prompt
  from two clients is computed twice). Each slot keeps its own prompt cache, so a session's next
  request still uses the cache of its last one.

## Alternatives considered
- **Keep `--kv-unified`, with `--ctx-size <tokens per session> × <sessions>`:** more room in
  total, and one session could use more when the others are idle. But a slot can still grow to the
  whole cache, and two long sessions can still fill it and fail together. The failure is rarer but
  not gone.
- **Keep the shared cache and tell clients fewer tokens:** clients cannot know how many other
  sessions use the model, so no number is safe.
- **Retry or queue in the LLM gateway:** the gateway cannot make room in llama.cpp's cache; the
  retries fail in the same way, as OpenCode's did.

## Stakeholders consulted
Martin (on #120, 2026-12-21: "fix OrbitalWindow so that it makes local AI with an Agent usable for
our clients"; "tokens per session will be easier to understand"; rename the field to "Sessions at
the same time").

## Links
#120, ADR 0039 (llama.cpp), ADR 0042 (the fit check), ADR 0050 (sessions at the same time).
