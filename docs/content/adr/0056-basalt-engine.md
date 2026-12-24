<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0056 A fourth AI engine: Basalt, for NVIDIA Blackwell GPUs

- Status: proposed
- Date: 2026-12-24

## Context
[Basalt](https://github.com/jesdga95/basalt) (MIT) is an engine for a small number of models, written
for the NVIDIA Blackwell GPUs (RTX 50 series). It keeps the experts of a MoE model that do not fit on
the GPU in the server's memory. Its project says that it is faster than the other engines on these
GPUs. Martin asked on #95 to make it an option, so that autotune can compare it on an RTX 5080.

Two things are different from the other engines:

- It loads only its own model format, `.basalt`. The project publishes these files on Hugging Face
  for some models.
- The project publishes no container image, only a Dockerfile.

## Decision
- `ai_engine` can be `basalt`. A start on a GPU that is not Blackwell is refused at once. vLLM stays
  the default.
- **The server builds the image** from the source of a pinned release (`OW_BASALT_VERSION`), with the
  Dockerfile of the project, at the first start of a session. We considered these alternatives:
    - *An image that we build in CI and publish.* The start is faster, but we must then publish and
      update an image of many GB with NVIDIA's libraries for a small number of servers. We can change
      to this later: only the name of the image changes.
    - *Wait until the project publishes an image.* Then nobody can compare the engine now.
- `.basalt` files are a third model format in the model library, next to safetensors and GGUF. The
  download page offers them, and a folder can hold one.
- The fit check reads the table at the start of the file, on the server or with two small requests to
  Hugging Face. It has the exact sizes of the weights, of the experts and of the tables that stay on
  the disk. The metadata has the keys of a GGUF file, so the memory for the context is calculated by
  the same code. The other values (overhead, share of the GPU) are those of llama.cpp.
- The session uses the container name, the internal network, the port, the key and the API path (`/v1`)
  of vLLM. The key is in a file in the container: Basalt does not accept it in its settings file.
- The session is healthy only when the model is loaded (`--health-loading 503`).

## Consequences
- The first start needs internet access to GitHub, Docker Hub and the package servers, and takes much
  longer: 10 minutes in a test with 24 CPUs. The build uses one CPU for each 4 GB of memory, at most all of them.
- The source comes from a Git tag. A tag can move, so a person must examine a new version before the
  pin changes.
- Code completion in editors is off, because OrbitalWindow does not read the vocabulary in a `.basalt`
  file. An AI manager can set it by hand for a model.
- Basalt is young (0.9) and has a small number of models.
- Autotune tests Basalt on a Blackwell GPU, with one file, because each option adds a download and
  about 30 minutes. A step of a plan can have its own repository, because Basalt's files are not in
  the repository of the model. The repositories are a list in the code (`basalt.KNOWN`): a search on
  Hugging Face could bring in the files of an unknown author. A new model needs a new line there.
- A Basalt file can be made from another version of the weights than the GGUF quants (Qwen3.8-27B:
  QUASAR). HumanEval+ then compares the models too, not only the engines.
