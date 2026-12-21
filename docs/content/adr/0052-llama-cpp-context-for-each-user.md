<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0052 llama.cpp: a context for each user, not one shared cache

- Status: proposed
- Date: 2026-12-21

## Context
OrbitalWindow started llama.cpp with `--ctx-size <context> --parallel <users> --kv-unified`
(ADR 0039, ADR 0050). All users then share **one** KV cache of `<context>` tokens, and each user
can use up to `<context>` tokens of it. The dashboard and the OpenCode help page tell clients that
they have `<context>` tokens.

On the office server (Radeon AI PRO R9700, Qwen3.6-35B-A3B UD-Q4_K_M, Vulkan, context 65,536,
2 users), two OpenCode sessions sent prompts of 48K and 35K tokens. Each one was in the context,
but together they were more than the shared cache. llama.cpp then stopped **both** requests with
`Context size has been exceeded`. OpenCode sent both again, and they failed again together, about
every 28 seconds. The sessions could not continue (#120).

A longer shared context does not fix this. With 128,256 tokens shared by 2 sessions, two
prompts of 103K tokens sent at the same time through the API were both stopped; the LLM gateway
sent one again, and it passed only after 162 s. A slot also keeps the tokens of its last request in
the shared cache when it is idle, and OpenCode sends more than one request at the same time
(subagents, titles, summaries), so OpenCode failed even with its limit at 64K of the 128K.

An agent such as OpenCode sends the whole conversation with each request, and it compacts the
conversation only when it comes near the context it was told. It cannot know how much of a
shared cache other people use. A shared cache is good for short chats, but it makes agents fail.

The words "tokens per session" and "sessions" are used in the page and in this ADR: Martin found
them easier to understand than "context" and "users".

## Decision
- **llama.cpp gives each user their own cache of the full context.** OrbitalWindow starts it
  without `--kv-unified` and with `--ctx-size <context> × <users>`. llama.cpp then gives each slot
  `ctx-size / parallel` tokens. The context is rounded up to whole 256-token blocks first, so the
  division is exact.
- **The context in the AI form, on the dashboard and in the help pages is for each user.**
- **The fit check counts the cache of the full-attention layers once for each user**
  (`fit.estimate(..., contexts=users)`). The suggested context and the longest context that fits
  are for each user. The estimate shows "cache … for N tokens × U users".
- vLLM does not change. It shares one cache too, but when the cache is full it makes a request
  wait (or computes it again later) instead of stopping it.

Measured on the office server with this change (`--ctx-size 256512 --parallel 2`, so 128,256
tokens per session, 2 sessions): llama.cpp reported `n_ctx_slot = 128256, kv_unified = 'false'`,
the same two 103K prompts both answered correctly, with no "Context size has been exceeded" error,
next to a running OpenCode session. The GPU used 27.3 GB of 34.2 GB, 2.7 GB more than with the
shared cache.

## Consequences
- One user's long request never makes another user's request fail. Each client has the context
  it was told, so OpenCode's compaction works as it should.
- A request that is longer than the context fails at once with llama.cpp's clear
  "exceeds the available context size" error, which OpenCode answers with compaction.
- The context costs more GPU memory: it is multiplied by the users at the same time. For
  hybrid models with few full-attention layers this is small (Qwen3.6-35B-A3B: about 1.25 GiB for
  each user at 64K, 2.5 GiB for 2 users). For dense models it is large (Qwen3-8B: 144 KiB a token,
  so 4 users × 40K need about 22 GiB). On a small GPU the page then suggests a shorter context, or
  the admin chooses fewer users.
- On amdai with 10 users and Qwen4-35B-A3B, the longest context that fits for each user may be
  shorter than 64K. The "users at the same time" setting is the way to choose between more people
  and a longer context for each.
- llama.cpp can no longer share the cache of a prompt between slots (the same system prompt
  from two clients is computed twice). Each slot keeps its own prompt cache, so a user's next
  request still uses the cache of their last one.

## Alternatives considered
- **Keep `--kv-unified`, with `--ctx-size <context> × <users>`:** more room in total, and one user
  could use more when the others are idle. But a slot can still grow to the whole cache, and two
  long sessions can still fill it and fail together. The failure is rarer but not gone.
- **Keep the shared cache and tell clients a shorter context:** clients cannot know how many
  other people use the model, so no number is safe.
- **Retry or queue in the LLM gateway:** the gateway cannot make room in llama.cpp's cache; the
  retries fail in the same way, as OpenCode's did.

## Stakeholders consulted
Martin (on #120, 2026-12-21: "fix OrbitalWindow so that it makes local AI with an Agent usable for
our clients").

## Links
#120, ADR 0039 (llama.cpp), ADR 0042 (the fit check), ADR 0050 (users at the same time).
