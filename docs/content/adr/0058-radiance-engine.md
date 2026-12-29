<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0058 A fifth AI engine: Radiance, for AMD Radeon GPUs

- Status: proposed
- Date: 2026-12-29

## Context
[Radiance](https://hub.docker.com/r/stilldeadcode/radiance) (Apache-2.0) is an engine for AMD Radeon
GPUs: RDNA 3, 3.5 and 4 (RX 7000 and 9000 series, Radeon AI PRO R9700, Ryzen AI). It keeps the
experts of a MoE model that do not fit on the GPU in the server's memory. Martin asked on #115 to
add it as an option in the same way as Basalt (ADR 0056), only for Radeon cards.

Two things are different from Basalt:

- The project publishes a container image (0.5 GB to download).
- The source code was on Codeberg, but its page did not exist on 2026-12-29. Thus we cannot build the
  image ourselves, and we cannot read the code of a new version.

## Decision
- `ai_engine` can be `radiance`. A start on another GPU is refused at once. OrbitalWindow reads the
  architecture of the GPU (for example `gfx1201`) from the kernel and compares it with the list of
  the image. The names of the cards do not show the architecture reliably.
- The session runs the published image, pinned by its version **and its digest**
  (`OW_RADIANCE_IMAGE`). A tag can move, and we have no source to compare it with.
- The container gets few rights, because we cannot examine the program: only its model file
  (read-only), the internal network without internet access, one GPU and no Linux capabilities. It
  runs as root in the container, as the other engines do, because the group of the GPU devices has a
  different number on each server.
- `.rad` files are a fourth model format in the model library. They are handled by the same code as
  `.basalt` files: the ending of the name tells the engine.
- The fit check reads the start of the file (some MB), on the server or from Hugging Face. It has
  the exact sizes of the weights and of the experts. The metadata has the keys of `config.json`, so
  the memory for the context is calculated by the same code as for vLLM.
- **The n-gram table of Qwen4 stays on the disk** (`ngram-placement: disk`). In memory, it would lock
  19 GB of the server's memory for Qwen4-35B-A3B.
- The context is kept with 8 bits for each value (`kv-cache-dtype: i8`), as the author of the models
  recommends. A context then needs half of the memory.
- **OrbitalWindow calculates how much system memory the experts need** (`host-pool-mib`), from the fit
  check and with 1 GB more. Radiance does not do this itself: in a test it refused to start when the
  experts did not fit on the GPU.
- Radiance leaves 8 GB of the server's memory free, the same margin as the fit check uses.
- **Docker's standard system call filter stays on.** It blocks `io_uring`, so Radiance reads the n-gram
  table in a slower way. The project recommends to switch the filter off, but we do not do that for
  a program that we cannot examine.

## Test
On `amdai` (Radeon AI PRO R9700, 32 GB) with Radiance 2.14.0 and Qwen4-35B-A3B in 4 bits (`iq4r-v4`),
4 sessions of 65,536 tokens each:

| | All experts on the GPU | GPU memory limited to 18 GB |
|---|---|---|
| Ready after the start | 6 s | 7 s |
| GPU memory, measured | 23.5 GB | 17.6 GB |
| GPU memory, calculated by the fit check | 24.3 GB | - |
| Locked system memory | 3.1 GB | 11.4 GB |
| First word of a 33,650-token prompt | 3.2 s | 3.3 s |
| 4 answers at the same time | 238 tokens/s in total | 238 tokens/s in total |

Tool calls worked, and a request with a wrong key was refused. The model file was in the disk cache
in part, so a start after a restart of the server takes longer. The prompt was very regular text.

## Consequences
- The program is a binary from one author without public source. An AI manager must choose it: it is
  never the default.
- A new version appears every few days. A person must test a new version before the pin changes.
- Code completion in editors is off, because OrbitalWindow does not read the vocabulary in a `.rad`
  file. An AI manager can set it by hand for a model.
- Radiance also has models for images, video and sound in the same format. The AI session is made
  for chat models only.
- Autotune tests Radiance on a GPU that it supports, with one file, as it does for Basalt. The
  repositories are a list in the code (`radiance.KNOWN`), only of the author of Radiance. A new
  model needs a new line there.
