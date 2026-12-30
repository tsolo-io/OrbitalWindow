<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0053 AI autotune: task types, a plan to approve, and steps that download and run

- Status: proposed
- Date: 2026-12-21

## Context
Which engine, backend and quant work best depends on the server, the model and the work. In #98
and #120 we found this by hand: ROCm against Vulkan, 1 to 10 sessions, a shared cache against
tokens per session. Each answer took hours of tests, and the results were only in the tickets.
Admins of client servers cannot do this. Martin asked for a feature that finds the best settings
for a task type and keeps the results, so that an admin can go back to tested settings (#122).

## Decision
- **Task types** say what the work needs from the engine: tokens per session, sessions, and the
  tests. They are data (`autotune.TASK_TYPES`), not code paths. The first version has **coding**
  only: at least 65,536 tokens per session, and autotune tries to get to 131,072. Data analysis,
  research reading, chat, documents and extraction come later (the table in #122). Mixed task
  types are not in scope.
- **The admin gives the minimum:** task type, sessions at the same time, and a model (Hugging Face
  repository). OrbitalWindow chooses everything else from the facts of the server: GPU vendor
  and memory, host memory, free disk, and the fit check (ADR 0042, ADR 0052).
- **The options** are the engines and backends for the GPU vendor (AMD: llama.cpp ROCm and Vulkan;
  NVIDIA: llama.cpp CUDA, and vLLM when the repository has safetensors weights; Intel: llama.cpp
  SYCL, as vLLM hangs the A770, ADR 0038) × at most **two quants**: the largest that fits on the
  GPU with the minimum tokens per session (quality), and the smallest of 4 bits or more (speed).
  A quant that is already on the server and fits takes the place of the speed quant: it needs no
  download. Quants below 4 bits are not tried. Each option gets the most tokens per session that
  fit, up to the task type's target and the model's maximum. An option with fewer than the
  minimum is not tried; the plan says why.
- **A plan that the admin approves.** The plan is made and saved first (status `planned`). It
  lists the steps: **download** (size and time) and **run** (time), then **finish**: delete the
  quants that do not win and start the best option, so that users have the model again. The estimates are rough on purpose: downloads in whole GB rounded up,
  times rounded up to 10 minutes (">20 min"). The download time comes from this server's past
  downloads. The plan says that the AI model is not available while autotune runs. Only an
  approved plan runs.
- **The best option**, from Martin on #122: the hard limits first (no errors, the minimum tokens
  per session fit, HumanEval+ not more than 1 point below the best option), then the most
  tokens/s for each session at the given sessions.
- **Quants that do not win are deleted**, but only the quants that the run downloaded. A quant
  that was on the server before the run always stays, tested or not: the first real run (run 1,
  Qwen4-35B-A3B) planned to delete a 48 GB Q6_K that it did not test, which is not what #122 asked.
  A folder can then hold more than one quant. The file `.ow-quant` in the folder names the quant
  that autotune chose, and `LocalModel.gguf` gives that one, so a start from the AI page loads it.
  Without the file (or when its quant is gone), it gives the smallest quant, as before.
- **Storage:** `autotune_runs` (one row for each plan) and `autotune_steps` (one row for each step,
  with the settings and results of a run step). The HumanEval+ result of a run step is a normal
  benchmark row, so it shows on the benchmarks page.
- The work comes in three PRs: the plan (this ADR), the runner, and the page.

- **Priority and memory (#129, added 2026-12-24):** the admin chooses both with the plan.
  - *Quick* keeps the rule above. *Quality* takes the highest HumanEval+, also when it is slow, and
    the most tokens/s only when it is equal. There is no minimum speed (Martin, on #129).
  - *GPU memory only* tests only quants that fit on the GPU. *GPU and system memory* also tests the
    largest quant whose experts fit in the free system memory, less 8 GB for the desktops and
    services. When that is too little, it tries fewer tokens per session. The memory of the
    running model counts as free, because autotune stops that model. In run 1 it did not, and the
    larger quants were left out for that reason.
  - *Quality* leaves out the speed quant when there are two larger ones. A plan has at most three
    quants.
  - Tokens per session above the minimum still do not count. The page names a tested option with
    more tokens than the best one, so the admin can take it.
  - Each run step and benchmark stores the GPU and system memory that the model really used.
- **Load a benchmark's settings (#130, added 2026-12-25):** each session and benchmark keeps its full
  settings: engine, backend, GGUF file, sessions, engine image and the model's commit. The Load
  button on a benchmark report makes them the AI settings and fills in the form of the AI page. It
  starts nothing. The first version (2026-12-24) was a Run button that started the model with the
  recorded engine image. Martin preferred Load (on PR #135): the model then gets the current engine
  version, and the button does not promise the same result. The column `autotune_runs.benchmark_id`
  of the first version stays in the database, but new runs do not use it.
- **No list of tested recipes (#99, added 2026-12-25):** OrbitalWindow ships the tools and not the
  results, because models change too fast to keep a list correct. Each server keeps its own results
  in its benchmarks.
- **Drafting with MTP (#141, added 2026-12-26, changed 2026-12-30):** an engine can guess tokens with
  the MTP layers that some models have. It was faster on some servers and slower on others (#95,
  #98), so it is a setting (`ai_mtp`), off by default, and not a rule.
  - It is a request, not a requirement (Martin, on #141). A model or an engine that cannot draft
    starts without it, and the start does not fail. The AI page then shows the switch in grey.
  - llama.cpp (`--spec-type draft-mtp`) drafts with each GGUF file that has `nextn` tensors. The
    metadata key is not sufficient: a quant can leave the layers out.
  - vLLM (`--speculative-config`) drafts only with the model families that it has code for. The list
    is in `mtp.py`; compare it with vLLM's `config/speculative.py` when the vLLM version changes. The
    weights must also have the tensors of the layers. Only on NVIDIA: MTP on the Intel version of
    vLLM is not tested.
  - The fit check adds 2 GiB for llama.cpp, the largest value that was measured (10 users; the
    average was 1.3 GiB). For vLLM it adds nothing: the layers are part of the weights, and vLLM
    takes its share of the GPU at the start.
  - Autotune has the switch too. When it is on, each option whose engine and model can draft is tested
    with it, and the other options without it. An option also runs without it when the 2 GiB would
    push the model out of the GPU memory. The first version tested only the best option again, with
    drafting: that did not find an option that is the best only with drafting.
  - The disadvantage: one run does not show if drafting helps. For that, make a second plan with the
    switch off, and compare the two on the Benchmarks page.
  - Each benchmark and each result shows if drafting was on or off. Older benchmarks show off, which is
    correct: there was no MTP switch before #141. **Load** puts the value back.
  - The value is that of our switch. Basalt and Radiance have a drafter in the model file, which the
    switch does not control, so they show off.

## Consequences
- An admin gets tested settings for their own server without knowing about engines and quants.
- A run takes long: each option loads the model and runs the tests. With 2 quants × 2 AMD
  backends it is about 1–2 hours. The plan shows this before anything starts.
- Autotune downloads files that it then deletes. This costs time and bandwidth, but no disk space
  after the run.
- The first version compares engines only within the chosen repository: a GGUF repository gives
  llama.cpp options, a safetensors repository gives vLLM options. To compare vLLM with llama.cpp
  on NVIDIA, the planner must later find the GGUF repository of a model (the Hugging Face
  `base_model` link).
- The estimates of the run time are rough. They come from the model size, the tests and the
  past HumanEval+ runs on this server.

## Alternatives considered
- **Try every quant:** a GGUF repository has 10–25 quants. Most are too big or below 4 bits, and
  the ones in between differ little. Two quants show the trade-off between quality and speed.
- **Let the admin choose the quants:** Martin asked that OrbitalWindow chooses from the facts.
- **Keep every downloaded quant:** Martin chose to delete them (#122). "Use these settings"
  downloads a deleted quant again.
- **More than one GGUF file in a model folder at all times:** this changes the model library, the
  session form and the benchmarks. It is not needed when the losers are deleted.

## Stakeholders consulted
Martin (on #122, 2026-12-21).

## Links
#122, #98, #120, ADR 0029 (benchmarks), ADR 0038 (vLLM on the A770), ADR 0042 (the fit check),
ADR 0050 (sessions at the same time), ADR 0052 (tokens per session).
