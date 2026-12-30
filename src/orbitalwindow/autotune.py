# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""AI autotune: find the engine, backend and quant that work best for a task type (#122, ADR 0053).

The admin gives a task type, the sessions at the same time and a model. ``make_plan`` chooses the
options from the facts of the server and lists the steps: **download** a quant, **run** an option
(start the model and test it), and **finish**: delete the quants that do not win, then start the
best option. The admin
approves the plan before anything runs. The estimates are rough on purpose: downloads in whole GB
rounded up, times rounded up to 10 minutes.

This module only plans. It has no Docker, database or network access: the service gives it the
facts and a function that estimates the GPU memory of a quant.
"""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from . import basalt, fit, magnitude, radiance
from . import mtp as mtp_mod

GIB = 1024**3


@dataclass(frozen=True)
class TaskType:
    """What a kind of work needs from the engine."""

    key: str
    label: str
    min_tokens: int  # tokens per session an option must have
    target_tokens: int  # tokens per session autotune tries to get to
    tests: tuple[str, ...]  # the tests of a run step, in order


# Only coding for now. Data analysis, research reading, chat, documents and extraction are the
# next task types (#122); each brings its own tests.
TASK_TYPES = {
    "coding": TaskType("coding", "Coding agent", 65_536, 131_072, ("load", "speed", "humaneval")),
}

# The engines and backends to try on each GPU vendor. vLLM is not tried on Intel: it hangs the
# Arc A770 (ADR 0038). OrbitalWindow has no vLLM session for AMD.
LLAMACPP_BACKENDS = {"amd": ("rocm", "vulkan"), "nvidia": ("cuda",), "intel": ("intel",)}
VLLM_VENDORS = ("nvidia",)
# Magnitude loads the same GGUF files. It is made for models that are larger than the GPU memory, so
# it is tested with the largest quant of the plan only: each option takes a long time (#131).
MAGNITUDE_VENDORS = ("nvidia", "amd")
# Basalt and Radiance have their own files, so each needs a download: one file is tested (#95).
PACK_NAMES = {"basalt": "Basalt", "radiance": "Radiance"}
BACKEND_LABELS = {
    "rocm": "llama.cpp ROCm",
    "vulkan": "llama.cpp Vulkan",
    "cuda": "llama.cpp CUDA",
    "intel": "llama.cpp SYCL",
    "magnitude": "Magnitude",
    **PACK_NAMES,
    "": "vLLM",
}
SAFETENSORS = "safetensors"  # the "quant" of an option that runs the safetensors weights
TOKEN_STEP = 8192  # try this many tokens per session less when the system memory is too small
MIN_BITS = 4  # quants below this lose too much quality to be worth a test

# What the admin chooses with the plan (#129). Priority: how the best option is chosen. Memory:
# where the model may go.
PRIORITIES = {
    "quick": "Quick: the fastest of the good options",
    "quality": "Quality: the most capable option, also when it is slower",
}
MEMORIES = {
    "gpu": "GPU memory only",
    "system": "GPU and system memory (larger quants, slower)",
}

# Rough times of the parts of a run step, in seconds. They only need to be right within the
# 10-minute steps that the plan shows.
LOAD_SECONDS = 60.0  # start the container, before the weights are read
LOAD_BYTES_PER_SECOND = 400e6  # weights read from disk into the GPU (cold cache)
VLLM_EXTRA_SECONDS = 240.0  # vLLM compiles and captures CUDA graphs at the first start
BASALT_EXTRA_SECONDS = 600.0  # the server builds the image of Basalt the first time
MAGNITUDE_EXTRA_SECONDS = 300.0  # Magnitude measures the GPU and prepares the model the first time
PROMPT_TOKENS_PER_SECOND = 1500.0  # prompt processing of all sessions together (R9700: 3,000+)
LOAD_TEST_SHARE = 0.9  # the load test fills each session to this share of its tokens
SPEED_SECONDS = 120.0
HUMANEVAL_SECONDS = 15 * 60.0  # when this server has run no HumanEval+ yet
DOWNLOAD_BYTES_PER_SECOND = 50e6  # when this server has downloaded no model yet
FINISH_SECONDS = 120.0  # delete the losers and start the best option

_BITS_RE = re.compile(r"^I?Q(\d)")


def quant_bits(quant: str) -> int | None:
    """Return the bits per weight a quant name says.

    Args:
        quant: For example ``Q4_K_M``, ``IQ3_XXS``, ``Q8_0`` or ``BF16``.

    Returns:
        The bits, or None when the name does not say.
    """
    quant = quant.upper()
    if quant in ("BF16", "F16"):
        return 16
    if quant == "F32":
        return 32
    match = _BITS_RE.match(quant)
    return int(match.group(1)) if match else None


def gb_text(size: float) -> str:
    """Say a download size: whole GB, rounded up.

    Args:
        size: Bytes.

    Returns:
        For example ``29 GB``.
    """
    return f"{max(math.ceil(size / GIB), 1)} GB"


def time_text(seconds: float) -> str:
    """Say a duration: rounded up to 10 minutes.

    Args:
        seconds: The estimate.

    Returns:
        For example ``>20 min``.
    """
    return f">{max(math.ceil(seconds / 600), 1) * 10} min"


@dataclass(frozen=True)
class Candidate:
    """A file an engine can load: a GGUF quant, a Basalt or Radiance file, or safetensors."""

    quant: str  # e.g. ``Q4_K_M``, or ``SAFETENSORS``
    name: str  # the file to load (the first part of a split model); "" for safetensors
    bytes: int
    local: bool = False  # already on the server: no download
    repo: str = ""  # packs: the repository, when it is not the plan's
    revision: str = ""

    @property
    def engine(self) -> str:
        """Return the engine that loads this file.

        Returns:
            ``vllm``, ``basalt``, ``radiance`` or ``llamacpp`` (Magnitude can load the same file).
        """
        if self.name.endswith(basalt.SUFFIX):
            return "basalt"
        if self.name.endswith(radiance.SUFFIX):
            return "radiance"
        return "vllm" if self.quant == SAFETENSORS else "llamacpp"


@dataclass(frozen=True)
class Facts:
    """What the plan depends on, read from the server."""

    vendor: str  # nvidia | intel | amd
    gpu: fit.Gpu | None
    host_free: float | None
    disk_free: float
    download_speed: float = DOWNLOAD_BYTES_PER_SECOND  # bytes/s, from this server's downloads
    humaneval_seconds: float = HUMANEVAL_SECONDS  # from this server's HumanEval+ runs
    gpu_target: str = ""  # the architecture of an AMD GPU, e.g. ``gfx1201``


@dataclass(frozen=True)
class Option:
    """Settings that a run step tests."""

    engine: str  # vllm | llamacpp | magnitude | basalt | radiance
    # llama.cpp: rocm | vulkan | cuda | intel; magnitude | basalt | radiance; "" for vLLM
    backend: str
    quant: str
    model_file: str  # the GGUF file or the pack; "" for vLLM
    model_bytes: int
    tokens: int  # tokens per session
    sessions: int
    host_bytes: int = 0  # experts of a MoE model in host memory (slower)
    mtp: bool = False  # draft with the model's MTP layers

    @property
    def label(self) -> str:
        """Name the option in one line.

        Returns:
            For example ``llama.cpp Vulkan, Q6_K, 131,072 tokens per session, 2 sessions``.
        """
        text = f"{BACKEND_LABELS.get(self.backend, self.backend)}, {self.quant}, "
        text += f"{self.tokens:,} tokens per session, {self.sessions} sessions"
        if self.host_bytes:
            text += f", {gb_text(self.host_bytes)} of experts in system memory"
        if self.mtp:
            text += ", drafting (MTP)"
        return text


@dataclass(frozen=True)
class Step:
    kind: str  # download | run | finish (delete the losers, start the best)
    text: str
    seconds: float = 0.0
    bytes: int = 0  # download: its size
    quant: str = ""
    model_file: str = ""
    option: Option | None = None  # run: what it tests
    repo: str = ""  # the model, when it is not the plan's
    revision: str = ""


@dataclass(frozen=True)
class Plan:
    task_type: str
    sessions: int
    repo: str
    revision: str
    steps: tuple[Step, ...]
    skipped: tuple[str, ...] = ()  # options not tried, and why
    notes: tuple[str, ...] = field(default=())  # warnings for the admin

    @property
    def download_bytes(self) -> int:
        """Return the bytes the plan downloads.

        Returns:
            The sum of the download steps.
        """
        return sum(step.bytes for step in self.steps if step.kind == "download")

    @property
    def seconds(self) -> float:
        """Return the estimated time of the whole plan.

        Returns:
            Seconds.
        """
        return sum(step.seconds for step in self.steps)

    @property
    def runs(self) -> int:
        """Return how many options the plan tests.

        Returns:
            The number of run steps.
        """
        return sum(1 for step in self.steps if step.kind == "run")

    @property
    def summary(self) -> str:
        """Say the size of the whole plan in one line.

        Returns:
            For example ``4 runs, 52 GB download, >90 min``.
        """
        return summary_text(self.runs, self.download_bytes, self.seconds)


def summary_text(runs: int, download_bytes: float, seconds: float) -> str:
    """Say the size of a plan in one line.

    Args:
        runs: Run steps.
        download_bytes: Bytes of the download steps.
        seconds: The estimated time of all steps.

    Returns:
        For example ``4 runs, 48 GB download, >90 min``; without runs ``27 GB download, >10 min``.
    """
    parts = [f"{runs} run" + ("s" if runs != 1 else "")] if runs else []
    if download_bytes:
        parts.append(f"{gb_text(download_bytes)} download")
    parts.append(time_text(seconds))
    return ", ".join(parts)


Estimator = Callable[[Candidate, int], fit.Estimate]


@dataclass(frozen=True)
class _Fit:
    candidate: Candidate
    tokens: int
    host_bytes: int
    on_gpu: bool
    has_mtp: bool = False  # the engine can draft with it
    mtp: bool = False  # draft with it


def _fit(
    candidate: Candidate, task: TaskType, facts: Facts, estimate: Estimator, memory: str
) -> _Fit | str:
    """Find the most tokens per session that fit for a candidate, up to the task's target.

    A model that fits on the GPU stays there. With system memory, the experts of a larger one go
    there; fewer tokens leave more room for them on the GPU.

    Args:
        candidate: The file.
        task: The task type.
        facts: The server.
        estimate: Estimates the candidate at a number of tokens per session.
        memory: A key of ``MEMORIES``.

    Returns:
        The fit, or why the candidate is not tried.
    """
    gpu = facts.gpu
    planned = estimate(candidate, task.target_tokens)
    if planned.shape is None:
        return "the size of its cache is not known"
    if gpu is None:
        return "the GPU memory is not known"
    longest = planned.max_context(gpu.total, gpu.kv_limit) or 0
    on_gpu = longest >= task.min_tokens
    if not on_gpu and planned.experts:
        longest = planned.max_context(gpu.total, gpu.kv_limit, host=True) or 0
    tokens = min(longest, task.target_tokens) // 1024 * 1024
    if tokens < task.min_tokens:
        found = f"only {tokens:,} tokens per session fit" if tokens else "it does not fit"
        return f"{found}; {task.label} needs {task.min_tokens:,}"
    if on_gpu:
        return _Fit(candidate, tokens, 0, True, planned.has_mtp)

    def in_system(tokens: int) -> float:
        """Return the bytes of experts in system memory at a number of tokens per session."""
        return estimate(candidate, tokens).placement(gpu.total, fit.LLAMACPP_MOE_CACHE_BYTES)[1]

    if memory != "system":
        needed = gb_text(in_system(task.min_tokens))
        return f"it needs {needed} of system memory, and the plan uses GPU memory only"
    if facts.host_free is None:
        return _Fit(candidate, tokens, int(in_system(tokens)), False, planned.has_mtp)
    room = facts.host_free - fit.HOST_MARGIN_BYTES
    while in_system(tokens) > room:
        if tokens == task.min_tokens:
            free = gb_text(room) if room > 0 else "nothing"
            return (
                f"{gb_text(in_system(tokens))} of experts must go in system memory, {free} can "
                "be used"
            )
        tokens = max(tokens - TOKEN_STEP, task.min_tokens)
    return _Fit(candidate, tokens, int(in_system(tokens)), False, planned.has_mtp)


def _with_mtp(
    found: _Fit, task: TaskType, facts: Facts, estimate: Estimator, memory: str
) -> _Fit | None:
    """Fit a candidate again with drafting (MTP), which needs more GPU memory with llama.cpp.

    Drafting only makes a model faster, so it must not push a model out of the GPU memory.

    Args:
        found: How the candidate fits without drafting.
        task: The task type.
        facts: The server.
        estimate: Estimates the candidate at a number of tokens per session, without drafting.
        memory: A key of ``MEMORIES``.

    Returns:
        The fit, maybe with fewer tokens; None when too little memory is left for drafting.
    """

    def drafting(candidate: Candidate, tokens: int) -> fit.Estimate:
        """Return the estimate with the memory for drafting."""
        planned = estimate(candidate, tokens)
        extra = fit.LLAMACPP_MTP_BYTES if candidate.engine == "llamacpp" else 0.0
        return replace(planned, overhead=planned.overhead + extra, mtp=extra)

    again = _fit(found.candidate, task, facts, drafting, memory)
    if isinstance(again, str) or again.on_gpu != found.on_gpu:
        return None
    return replace(again, mtp=True)


def choose_quants(fits: list[_Fit], priority: str = "quick") -> list[_Fit]:
    """Choose the GGUF quants to test.

    - The largest that fits on the GPU.
    - The largest that needs system memory, when the plan may use it: the most capable one.
    - The speed quant: the smallest of ``MIN_BITS`` or more. With the priority ``quality`` only
      when the rules above give one quant. A quant that is already on the server takes its place:
      it needs no download.

    Args:
        fits: The GGUF quants that fit, any order.
        priority: A key of ``PRIORITIES``.

    Returns:
        At most three, smallest first.
    """
    if not fits:
        return []
    by_size = sorted(fits, key=lambda item: item.candidate.bytes)
    on_gpu = [item for item in by_size if item.on_gpu]
    in_system = [item for item in by_size if not item.on_gpu]
    chosen = on_gpu[-1:] + in_system[-1:]
    if priority == "quick" or len(chosen) == 1:
        local = next((i for i in by_size if i.candidate.local and i not in chosen), None)
        speed = local or by_size[0]
        if speed not in chosen:
            chosen.append(speed)
    return sorted(chosen, key=lambda item: item.candidate.bytes)


def choose_pack(fits: list[_Fit], priority: str = "quick") -> _Fit | None:
    """Choose the one file of Basalt or Radiance to test.

    Args:
        fits: The engine's files that fit, any order.
        priority: A key of ``PRIORITIES``.

    Returns:
        ``quality``: the largest. ``quick``: one that is on the server, else the smallest, which
        has the largest part on the GPU. None for an empty list.
    """
    if not fits:
        return None
    by_size = sorted(fits, key=lambda item: item.candidate.bytes)
    if priority == "quality":
        return by_size[-1]
    return next((item for item in by_size if item.candidate.local), by_size[0])


def pack_refusal(engine: str, facts: Facts) -> str:
    """Say why the GPU can't run an engine that has its own files.

    Args:
        engine: A key of ``PACK_NAMES``.
        facts: The server.

    Returns:
        The reason; "" when the GPU can run it.
    """
    if engine == "basalt":
        suits = facts.gpu is not None and basalt.BLACKWELL_RE.search(facts.gpu.name)
        return "" if suits else "it needs an NVIDIA Blackwell GPU"
    suits = facts.vendor == "amd" and facts.gpu_target in radiance.GPU_TARGETS
    return "" if suits else "it needs an AMD Radeon GPU of the RX 7000 series or later"


def run_seconds(option: Option, facts: Facts, task: TaskType) -> float:
    """Estimate how long a run step takes: start the model, then the task type's tests.

    Args:
        option: What the step tests.
        facts: The server (past HumanEval+ runs).
        task: The task type.

    Returns:
        Seconds.
    """
    seconds = LOAD_SECONDS + option.model_bytes / LOAD_BYTES_PER_SECOND
    if option.engine == "vllm":
        seconds += VLLM_EXTRA_SECONDS
    if option.engine == "basalt":
        seconds += BASALT_EXTRA_SECONDS
    if option.engine == "magnitude":
        seconds += MAGNITUDE_EXTRA_SECONDS
    if "load" in task.tests:
        tokens = option.tokens * option.sessions * LOAD_TEST_SHARE
        seconds += tokens / PROMPT_TOKENS_PER_SECOND
    if "speed" in task.tests:
        seconds += SPEED_SECONDS
    if "humaneval" in task.tests:
        seconds += facts.humaneval_seconds
    return seconds


def make_plan(
    task_type: str,
    sessions: int,
    repo: str,
    revision: str,
    candidates: list[Candidate],
    facts: Facts,
    estimate: Estimator,
    priority: str = "quick",
    memory: str = "gpu",
    mtp: bool = False,
) -> Plan:
    """Choose the options to test and list the steps.

    Args:
        task_type: A key of ``TASK_TYPES``.
        sessions: Sessions at the same time.
        repo: The model (Hugging Face repository).
        revision: The commit the plan was made for.
        candidates: The files of the model that an engine can load.
        facts: The server.
        estimate: Estimates a candidate at a number of tokens per session, with the sessions.
        priority: A key of ``PRIORITIES``.
        memory: A key of ``MEMORIES``.
        mtp: Draft with the MTP layers in each option whose engine and model can (#141).

    Returns:
        The plan; without run steps when no option can be tried (``skipped`` says why).

    Raises:
        KeyError: For an unknown task type.
    """
    task = TASK_TYPES[task_type]
    skipped: list[str] = []
    notes: list[str] = []
    gguf_fits: list[_Fit] = []
    pack_fits: dict[str, list[_Fit]] = {engine: [] for engine in PACK_NAMES}
    vllm_fit: _Fit | None = None
    no_room: list[Candidate] = []  # candidates without the memory for drafting
    for candidate in candidates:
        if candidate.engine == "vllm" and facts.vendor not in VLLM_VENDORS:
            continue
        if candidate.engine == "llamacpp":
            bits = quant_bits(candidate.quant)
            if bits is not None and bits < MIN_BITS:
                continue  # not a choice: too little quality, not worth a line in the plan
            if facts.vendor not in LLAMACPP_BACKENDS:
                continue
        if candidate.engine in PACK_NAMES:
            refusal = pack_refusal(candidate.engine, facts)
            if refusal:
                skipped.append(f"{_file_name(candidate)}: {refusal}.")
                continue
            bits = basalt.bits(candidate.quant)
            if bits is not None and bits < MIN_BITS:
                continue
        found = _fit(candidate, task, facts, estimate, memory)
        if mtp and isinstance(found, _Fit) and found.has_mtp:
            drafting = _with_mtp(found, task, facts, estimate, memory)
            if drafting is None:
                no_room.append(candidate)
            found = drafting or found
        if isinstance(found, str):
            skipped.append(f"{_file_name(candidate)}: {found}.")
        elif candidate.engine == "vllm":
            vllm_fit = found
        elif candidate.engine in PACK_NAMES:
            pack_fits[candidate.engine].append(found)
        else:
            gguf_fits.append(found)
    chosen = choose_quants(gguf_fits, priority)
    others = [i.candidate.quant for i in gguf_fits if i not in chosen]
    if others:
        skipped.append(
            "Not tested, other quants for the same memory are tested: " + ", ".join(others) + "."
        )
    if vllm_fit is not None:
        chosen.append(vllm_fit)
    for engine, fits in pack_fits.items():
        pack = choose_pack(fits, priority)
        if pack is None:
            continue
        chosen.append(pack)
        if len(fits) > 1:
            names = ", ".join(i.candidate.quant for i in fits if i is not pack)
            skipped.append(f"Not tested, one {PACK_NAMES[engine]} file is tested: {names}.")
    # Each download stays on the disk until the end of the run.
    while chosen and sum(i.candidate.bytes for i in chosen if not i.candidate.local) > (
        facts.disk_free
    ):
        dropped = max((i for i in chosen if not i.candidate.local), key=lambda i: i.candidate.bytes)
        chosen.remove(dropped)
        skipped.append(
            f"{dropped.candidate.quant}: {gb_text(dropped.candidate.bytes)} does not fit on "
            f"the disk ({gb_text(facts.disk_free)} free)."
        )
    skipped += [
        f"{_file_name(item.candidate)} is tested without drafting (MTP): too little memory is left "
        "for it."
        for item in chosen
        if item.candidate in no_room
    ]
    if mtp and chosen and not any(item.has_mtp for item in chosen):
        skipped.append(
            "Drafting (MTP) is not used: no engine of the plan can draft with these model files."
        )
    chosen.sort(key=lambda item: (not item.candidate.local, item.candidate.bytes))
    ggufs = [item for item in chosen if item.candidate.engine == "llamacpp"]
    largest = max(ggufs, key=lambda item: item.candidate.bytes, default=None)
    steps: list[Step] = []
    for item in chosen:
        candidate = item.candidate
        if not candidate.local:
            source = candidate.repo or repo
            seconds = candidate.bytes / max(facts.download_speed, 1.0)
            steps.append(
                Step(
                    "download",
                    f"Download {source} {candidate.quant}: {gb_text(candidate.bytes)} download, "
                    f"{time_text(seconds)}",
                    seconds,
                    candidate.bytes,
                    candidate.quant,
                    candidate.name,
                    repo=candidate.repo,
                    revision=candidate.revision,
                )
            )
        backends: tuple[str, ...] = ("",)
        if candidate.engine == "llamacpp":
            backends = LLAMACPP_BACKENDS[facts.vendor]
        elif candidate.engine in PACK_NAMES:
            backends = (candidate.engine,)
        tries = [(candidate.engine, backend, item.tokens) for backend in backends]
        if item is largest and facts.vendor in MAGNITUDE_VENDORS:
            # The load test fills each session, so the tokens must be a size that Magnitude has.
            tokens = magnitude.context_step(item.tokens)
            if tokens >= task.min_tokens:
                tries.append(("magnitude", "magnitude", tokens))
        for engine, backend, tokens in tries:
            option = Option(
                engine,
                backend,
                candidate.quant,
                candidate.name,
                candidate.bytes,
                tokens,
                sessions,
                item.host_bytes,
                item.mtp and engine in mtp_mod.ENGINES,
            )
            seconds = run_seconds(option, facts, task)
            steps.append(
                Step(
                    "run",
                    f"Run {option.label}: run {time_text(seconds)}",
                    seconds,
                    quant=candidate.quant,
                    model_file=candidate.name,
                    option=option,
                    repo=candidate.repo,
                    revision=candidate.revision,
                )
            )
    if steps:
        files = [i.candidate for i in chosen if i.candidate.engine != "vllm"]
        # With one quant there is nothing to choose between: it stays, also when it fails.
        downloads = [_file_name(c) for c in files if not c.local] if len(files) > 1 else []
        on_server = [_file_name(c) for c in candidates if c.local and c.engine != "vllm"]
        text = "Start the best option."
        if downloads:
            text = (
                f"Delete the downloaded quants that do not win ({', '.join(downloads)}). "
                "Then start the best option."
            )
        if on_server:
            text += f" The quants on the server before stay: {', '.join(on_server)}."
        steps.append(Step("finish", text, FINISH_SECONDS))
    if steps:
        notes.append("The AI model is not available to users while autotune runs.")
    return Plan(task_type, sessions, repo, revision, tuple(steps), tuple(skipped), tuple(notes))


def _file_name(candidate: Candidate) -> str:
    """Name a file in the text of the finish step, e.g. ``Q4_K_M`` or ``Basalt NVFP4``."""
    name = PACK_NAMES.get(candidate.engine)
    return f"{name} {candidate.quant}" if name else candidate.quant


QUALITY_MARGIN = 0.01  # HumanEval+ is a share: 1 point


def choose_best(
    steps: list[dict[str, Any]], task: TaskType, priority: str = "quick"
) -> dict[str, Any] | None:
    """Choose the best run step (Martin, on #122 and #129).

    First the hard limits: the step finished, no request failed, and the task type's minimum tokens
    per session. Then the priority:

    - ``quick``: the most tokens/s for each session of the steps with a HumanEval+ not more than
      ``QUALITY_MARGIN`` below the best step.
    - ``quality``: the highest HumanEval+, however slow; the most tokens/s when it is equal.

    Args:
        steps: The steps of a run (rows of ``autotune_steps``).
        task: The task type.
        priority: A key of ``PRIORITIES``.

    Returns:
        The best step, or None when no step passed the hard limits.
    """
    passed = [
        step
        for step in steps
        if step["kind"] == "run"
        and step["status"] == "done"
        and step["errors"] == 0
        and (step["tokens"] or 0) >= task.min_tokens
        and step["plus_score"] is not None
        and step["session_tokens_per_second"]
    ]
    if not passed:
        return None
    if priority == "quality":
        return max(passed, key=lambda s: (s["plus_score"], s["session_tokens_per_second"]))
    top = max(step["plus_score"] for step in passed)
    near = [step for step in passed if step["plus_score"] >= top - QUALITY_MARGIN - 1e-9]
    return max(near, key=lambda step: step["session_tokens_per_second"])
