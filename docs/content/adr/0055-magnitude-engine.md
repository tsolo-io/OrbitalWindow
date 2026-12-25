<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0055 A third AI engine: Magnitude, for models larger than the GPU memory

- Status: proposed
- Date: 2026-12-24

## Context
Many capable models are larger than the GPU memory of our servers. llama.cpp can keep a part of the
experts of a MoE model in the server's memory, but it then reads long prompts slowly. Coding agents
send long prompts all the time.

[Magnitude](https://github.com/magnitudedev/magnitude) (Apache 2.0) spreads the experts over the GPU
memory, the server's memory and the disk. Test on an RTX 5080 (16 GB) with Qwen4-35B-A3B
UD-IQ4_XS (33.7 GB) and 2 sessions (#131):

| | Magnitude 0.3.50 | llama.cpp v1.2.0 |
|---|---|---|
| First word, 32K prompt | 7.2 s | 38.3 s |
| Tokens/s per session, 2 × 64K | 32.5 | 44.0 |
| HumanEval+ | 89.6 % | 90.2 % |

Martin decided on #131 to make it one of the engines.

## Decision
- `ai_engine` can be `magnitude`, on NVIDIA (CUDA) and AMD (Vulkan). Intel is left out until
  somebody tests it. vLLM stays the default.
- The session runs the official image, pinned by its version (`OW_MAGNITUDE_IMAGE`). It uses the
  container name, the internal network, the port and the API key of the other engines.
- Magnitude has no command-line options for the model. The container starts with a small script
  (`magnitude.START`) that writes the settings, starts the server, sets the context and loads the
  model. Only the GGUF file of the session is mounted, read-only, so there is one model to find.
- The session is healthy only when the model is loaded. When Magnitude cannot run the model, the
  container stops, and the AI page shows the reason.
- Its API is under `/inference/v1`. The chat, the gateway and the benchmarks get the address from
  `aisession.api_base`. For the public API, Traefik adds the prefix.
- The context is rounded **down** to a size that Magnitude has. The session then never takes more
  memory than the fit check counted.
- The container runs as root, as the other engines do, without new privileges. The user of the image
  cannot open the render device of an AMD GPU without the number of the host's group.

## Consequences
- The volume `ow-magnitude-data` keeps the measurements and the prepared kernels. Without it, each
  start takes minutes more.
- There is no code completion in editors with Magnitude: it has no `/completions`.
- The fit check uses the numbers of llama.cpp. Magnitude can run some models that the check calls too
  large, because it can also read experts from the disk.
- The model has another name in Magnitude (`local:…`). It answers to every name while one model is
  loaded, so programs keep the name of the repository. The chat shows Magnitude's name.
- Magnitude is young (0.3) and changes quickly. Test a new version before the pin changes: the start
  script reads the output of `magnitude models list --json`.
- Autotune tests Magnitude on NVIDIA and AMD, with the largest quant of the plan only: the quant
  where it can help most. One more option adds about 30 minutes. The plan uses a context that
  Magnitude has, because the load test fills each session. When Magnitude cannot run the model, the
  step fails within a minute or two, and the plan continues.
