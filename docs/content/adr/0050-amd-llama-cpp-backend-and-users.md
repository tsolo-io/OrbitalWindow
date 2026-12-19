<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0050 llama.cpp on AMD: ROCm by default, and a setting for the users at the same time

- Status: proposed
- Date: 2026-12-19

## Context
On AMD, OrbitalWindow always ran the ROCm image of llama.cpp. This was never tested (ADR 0039).
Published tests of Qwen4-35B-A3B on a Radeon AI PRO R9700 found Vulkan faster than ROCm for
writing, and one llama.cpp issue reports wrong output with ROCm and long prompts on this GPU (#98).
llama.cpp also served a fixed 4 requests at once (`--parallel 4`), and Martin expects about 10
people to use the model at the same time.

#98 measured both backends on amdai (R9700, 32 GB), llama.cpp `v1.2.0`, the same GGUF file
(Qwen4-35B-A3B UD-Q6_K), 64K context, thinking off. Tokens per second; "1 user" ran with
`--parallel 1`, the others with `--parallel 10`:

| Backend | 1 user | 4 users, total | 10 users, total | First word, 35K prompt |
|---|---|---|---|---|
| ROCm | 68 | 189 | **259** | 13.5 s |
| Vulkan | 92 | 209 | 231 | **12.2 s** |
| Vulkan, graphics queue (1 user also with `--parallel 10`) | **107** | **231** | 228 | 12.6 s |

Every run answered all six fact questions, and found a code hidden at 5 %, 50 % and 95 % of
prompts of 80K and 118K tokens. HumanEval+ was 89.0 (ROCm) and 90.2 (Vulkan). So the wrong output
of the llama.cpp issue did not happen here. With `--parallel 1`, 10 people waited 39–54 s for the
first word (Q4_K_M). Other results are in #98: other files (Q4_K_M, Q8_0, UD-Q6_K_XL) and MTP
drafting.

## Decision
- **ROCm stays the default on AMD.** It is the faster backend for many users at the same time,
  and much faster when the experts of a model do not fit on the GPU. **Settings → AI → llama.cpp
  on AMD GPUs** can choose Vulkan (#104), which is better for a server with one to four users and
  for long prompts. With Vulkan, OrbitalWindow sets `GGML_VK_ALLOW_GRAPHICS_QUEUE=1`: it was
  faster for one user and did not change the output.
- **"Users at the same time"** is a setting in the AI session form, 2 to 20, default 4 (Martin,
  on #98: "a sane minimum of 2 or 4 and a sane max like 20", with "a small message that less is
  better"). It is llama.cpp's `--parallel` and vLLM's `--max-num-seqs`. More requests wait in the
  engine's queue. The form says that fewer is better. The value is kept as the setting `ai_users`.
- **The fit check counts the users.** Each request keeps its own sliding window (vLLM and
  llama.cpp), and, in hybrid models, its own state of the linear-attention layers: llama.cpp's
  conv and SSM state, `(conv_kernel − 1) × (inner_size + 2 × group_count × state_size) +
  state_size × inner_size` values per layer, counted as float32. For Qwen4-35B-A3B this is about
  63 MiB per request. With 10 users the estimate is 29.8 GiB; amdai measured 29.3 GiB.

## Consequences
- An admin can fit the server to its people: 10 for a team as on amdai, fewer for a server with
  one or two people, which gives them more GPU memory and faster answers.
- vLLM now serves 4 requests at once by default instead of 16. For the 2–3 users of the
  production server this is enough; an admin with more users raises the setting.
- The minimum of 2 means that a second person never waits for the whole answer of the first.
- The recurrent-state size follows llama.cpp's Mamba formula. Other recurrent layer types (RWKV,
  Kimi KDA, MiniMax) have other formulas and are not counted; none of them is in the model library
  now.
- MTP drafting is not turned on here. It was faster for one user and slower for many, and it needs
  about 1.3 GiB more GPU memory in the fit check. It is a separate change.

## Alternatives considered
- **Vulkan by default on AMD:** faster for one to four users and for long prompts, but slower for
  10 users and when experts are in host memory, which are the cases that matter for a shared
  server.
- **A fixed 10 slots for everyone** (suggested first on #98): it is best for amdai, but it costs
  GPU memory and speed on a server with only a few users. Martin chose a setting.
- **A maximum above 20:** each user then gets fewer than 15 tokens/s on the R9700, and the shared
  cache of the context fills sooner.

## Stakeholders consulted
Martin (on #98, 2026-12-18 and 2026-12-19).

## Links
#98, #104 (the backend setting), ADR 0039 (llama.cpp), ADR 0042 (the fit check), #115 (Radiance).
