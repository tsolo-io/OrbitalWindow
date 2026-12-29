# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""AI managers: the AI session, and the model library (disk space, models, downloads)."""

import contextlib

from fastapi import Request
from fastapi.responses import RedirectResponse
from nicegui import run, ui

from .. import basalt
from ..aisession import FILE_ENGINES
from ..benchmarks import BenchmarkSettings
from ..fit import CODING_CONTEXT, Estimate, Gpu, Verdict
from ..gguf import preferred
from ..models import PACK_MODULES, pack_engine
from ..service import ENGINE_NAMES
from ..users import ValidationError
from .ai_session import session_card
from .common import authenticate, frame, guarded, local_time, power_saving_text, service

MODEL_COLUMNS = [
    {"name": "repo", "label": "Model", "field": "repo", "align": "left"},
    {"name": "format", "label": "Format", "field": "format", "align": "left"},
    {"name": "size", "label": "Size", "field": "size", "align": "right"},
    {"name": "modified", "label": "Downloaded", "field": "modified", "align": "left"},
    {"name": "fit", "label": "GPU fit", "field": "fit", "align": "left"},
    {"name": "fim", "label": "Code completion", "field": "fim", "align": "left"},
    {"name": "bench", "label": "Benchmark", "field": "bench", "align": "left"},
    {"name": "path", "label": "Folder", "field": "path", "align": "left"},
    {"name": "actions", "label": "", "field": "actions", "align": "right"},
]
# Code completion (FIM) states (#79): label, colour, tooltip.
FIM_LABELS = {
    "coder": ("Coder", "positive", "A coder model with fill-in-the-middle tokens: editors such as "
              "Zed and Continue can complete code with it."),
    "tokens": ("Possible", "orange", "It has fill-in-the-middle tokens, but it is not a coder "
               "model: code completion works, the suggestions may be poor."),
    "none": ("No", "grey", "No fill-in-the-middle tokens: editors can't complete code with it."),
}  # fmt: skip
SUGGESTION_COLUMNS = [
    {"name": "repo", "label": "Model", "field": "repo", "align": "left"},
    {"name": "params", "label": "Parameters", "field": "params", "align": "right"},
    {"name": "category", "label": "Kind", "field": "category", "align": "left"},
    {"name": "license", "label": "Licence", "field": "license", "align": "left"},
    {"name": "score", "label": "llmfit score", "field": "score", "align": "right"},
    {"name": "actions", "label": "", "field": "actions", "align": "right"},
]
BENCH_PHASES = {
    "queued": "waiting",
    "starting": "starting the model",
    "generating": "the model is answering",
    "evaluating": "testing the answers",
    "cancelling": "cancelling",
}
FIT_COLORS = (
    "{fits: 'positive', busy: 'orange', host: 'orange', tight: 'orange', 'too-big': 'negative'}"
)
FIT_LABELS = {
    "fits": "fits",
    "busy": "fits (GPU busy)",
    "host": "fits with host memory",
    "tight": "tight",
    "too-big": "too big",
    "unknown": "unknown",
}
DOWNLOAD_COLUMNS = [
    {"name": "repo", "label": "Model", "field": "repo", "align": "left"},
    {"name": "status", "label": "Status", "field": "status", "align": "left"},
    {"name": "progress", "label": "Progress", "field": "progress", "align": "left"},
    {"name": "requested_by", "label": "By", "field": "requested_by", "align": "left"},
    {"name": "when", "label": "Started", "field": "when", "align": "left"},
    {"name": "actions", "label": "", "field": "actions", "align": "right"},
]
STATUS_COLORS = (
    "{done: 'positive', running: 'primary', queued: 'grey', cancelling: 'orange', "
    "cancelled: 'grey', failed: 'negative'}"
)


def fit_details(estimate: Estimate, verdict: Verdict, gpu: Gpu | None) -> None:
    """Add the GPU memory estimate and the verdict to the current container.

    Args:
        estimate: The memory estimate.
        verdict: How it compares with the GPU.
        gpu: The GPU, for the longest context that fits; None without GPU information.
    """
    parts = f"weights {gb(estimate.weights)}"
    if estimate.kv_cache is not None:
        parts += f" + cache {gb(estimate.kv_cache)} for {estimate.context:,} tokens"
        if estimate.contexts > 1:
            parts += f" per session × {estimate.contexts} sessions"
    parts += f" + overhead {gb(estimate.overhead)}"
    if estimate.mtp:
        parts += f", of which drafting (MTP) {gb(estimate.mtp)}"
    ui.label(f"GPU memory needed: about {gb(estimate.total)} ({parts})")
    if estimate.experts:
        ui.label(
            f"{gb(estimate.experts)} of the weights are experts, which the engine keeps in host "
            "memory when the rest does not fit on the GPU (slower)."
        ).classes("text-caption text-grey-7")
    if estimate.lazy:
        ui.label(
            f"Not counted: {gb(estimate.lazy)} that the engine reads from disk when needed."
        ).classes("text-caption text-grey-7")
    colors = {"fits": "text-positive", "too-big": "text-negative"}
    color = colors.get(verdict.level, "text-orange-9")
    ui.label(verdict.text).classes(color)
    if estimate.shape is None:
        ui.label(
            "The model's configuration couldn't be read, so the cache isn't included."
        ).classes("text-caption text-grey-7")
    elif gpu:
        longest = estimate.max_context(gpu.total, gpu.kv_limit)
        if estimate.experts and (longest or 0) < CODING_CONTEXT:
            longest = estimate.max_context(gpu.total, gpu.kv_limit, host=True)
        if longest:
            ui.label(f"Longest context that fits: {longest:,} tokens.").classes(
                "text-caption text-grey-7"
            )
        if longest and longest < CODING_CONTEXT:  # 0: nothing fits, and the verdict says so
            ui.label(
                f"Too short for coding tools such as OpenCode (they need {CODING_CONTEXT:,})."
            ).classes("text-caption text-orange-9")


def model_format(model) -> str:
    """Name the formats a downloaded model has.

    Args:
        model: The downloaded model (``LocalModel``).

    Returns:
        For example ``safetensors`` or ``GGUF Q4_K_M``.
    """
    parts = ["safetensors"] if model.has_safetensors else []
    found = model.gguf
    if found is not None:
        parts.append(f"GGUF {found.quant or found.name}")
    for engine in PACK_MODULES:
        pack = model.pack(engine)
        if pack is not None:
            parts.append(f"{ENGINE_NAMES[engine]} {pack.quant or pack.name}")
    return " + ".join(parts)


def gb(size: int | None) -> str:
    """Format a byte count in GB for the page.

    Args:
        size: Bytes, or None.

    Returns:
        For example ``15.2 GB``; ``–`` for None.
    """
    if size is None:
        return "–"
    return f"{size / 1024**3:.1f} GB" if size >= 1024**3 / 10 else f"{size / 1024**2:.0f} MB"


def loaded_text(loaded: BenchmarkSettings, bench_id: int | None) -> str:
    """Say what to do after the Load button of a benchmark.

    Args:
        loaded: The benchmark's settings.
        bench_id: The benchmark.

    Returns:
        One or two sentences.
    """
    if loaded.on_server:
        return (
            f"The settings of benchmark {bench_id} are loaded. Press Start to use them. If a "
            "model is running, stop it first."
        )
    return (
        f"The model of benchmark {bench_id} is not on the server. Download it below "
        f"({loaded.quant}), then load the benchmark again."
    )


@ui.page("/ai")
def ai_page(request: Request, benchmark: int | None = None) -> RedirectResponse | None:
    """Render the AI page (session and model library) for AI managers and admins.

    Args:
        request: The incoming page request.
        benchmark: Fill in the forms with the settings of this benchmark (its Load button).

    Returns:
        A redirect if not logged in as an AI manager or admin, else None (the page is rendered).
    """
    auth = authenticate(request, ai=True)
    if isinstance(auth, RedirectResponse):
        return auth
    svc = service()
    actor = auth.user.name
    loaded = None
    if benchmark is not None:
        with contextlib.suppress(ValidationError):  # an old link: show the page as usual
            loaded = svc.benchmark_settings(benchmark)
    with frame(auth, "AI"):
        with ui.column().classes("w-full p-4 gap-4"):
            with (
                ui.card().classes("w-full border-l-4 border-warning") as power_card,
                ui.row().classes("items-center gap-2 no-wrap"),
            ):
                ui.icon("power_off", color="warning")
                power_text = ui.label()
            power_card.set_visibility(False)

            async def show_power_saving() -> None:
                gpus = await run.io_bound(svc.gpus.stats)
                text = power_saving_text(gpus or [])
                power_text.set_text(text)
                power_card.set_visibility(bool(text))

            ui.timer(0.1, guarded(auth, show_power_saving), once=True)
            if loaded is not None:
                ui.label(loaded_text(loaded, benchmark)).classes("text-body1")
            refresh_session = session_card(
                auth, svc, loaded if loaded and loaded.on_server else None
            )
            with ui.row().classes("items-center gap-2"):
                ui.icon("insights").classes("text-grey-8")
                ui.link("AI usage: requests and tokens per user, model and day", "/ai/usage")
            with ui.row().classes("items-center gap-2"):
                ui.icon("tune").classes("text-grey-8")
                ui.link(
                    "Autotune: find the best engine, backend and quant for a task type",
                    "/ai/autotune",
                )
            ui.label("AI models").classes("text-h5")
            ui.label(
                "Models are downloaded from Hugging Face into a shared folder on the server. "
                "Downloads run in the background, one at a time; you can leave this page."
            ).classes("text-grey-8")

            with ui.card().classes("w-full"):
                ui.label("Storage").classes("text-h6")
                space_label = ui.label().classes("text-body1")
                space_bar = ui.linear_progress(value=0, show_value=False).props("size=12px rounded")

            with ui.card().classes("w-full"):
                ui.label("Download a model").classes("text-h6")
                ui.label(
                    "Enter the model id from its Hugging Face page, for example Qwen/Qwen3-8B "
                    "(safetensors, for vLLM) or Qwen/Qwen3-8B-GGUF (GGUF, for llama.cpp). Inspect "
                    "shows its size before you download it."
                ).classes("text-caption text-grey-7")
                with ui.row().classes("items-end gap-2 w-full"):
                    repo_in = (
                        ui.input("Model id", placeholder="Qwen/Qwen3-8B")
                        .props("dense outlined")
                        .classes("min-w-[18rem]")
                    )
                    rev_in = ui.input("Revision (optional)", placeholder="main").props(
                        "dense outlined"
                    )
                    inspect_btn = ui.button("Inspect", icon="search").props("no-caps outline")
                    download_btn = ui.button("Download", icon="download").props("no-caps")
                info_box = ui.column().classes("gap-1")
                # The weights to download: "" for safetensors, else a GGUF file (set by Inspect).
                choice = {"gguf": ""}
                if loaded is not None and not loaded.on_server:
                    repo_in.set_value(loaded.repo)
                    rev_in.set_value("" if loaded.revision == "main" else loaded.revision)

            ui.label("Downloads").classes("text-h6")
            downloads = ui.table(columns=DOWNLOAD_COLUMNS, rows=[], row_key="id").classes("w-full")
            downloads.add_slot(
                "body-cell-status",
                f"""
                <q-td :props="props">
                  <q-badge :color="{STATUS_COLORS}[props.row.status] || 'grey'"
                           :label="props.row.status" />
                  <div v-if="props.row.error" class="text-negative text-caption"
                       style="white-space: pre-wrap; max-width: 32rem"
                  >{{{{ props.row.error }}}}</div>
                </q-td>
                """,
            )
            downloads.add_slot(
                "body-cell-progress",
                """
                <q-td :props="props">
                  <q-linear-progress :value="props.row.fraction" size="10px" rounded
                                     style="min-width: 10rem" />
                  <div class="text-caption">{{ props.row.progress }}</div>
                </q-td>
                """,
            )
            downloads.add_slot(
                "body-cell-actions",
                """
                <q-td :props="props">
                  <q-btn v-if="['queued', 'running'].includes(props.row.status)" flat dense no-caps
                         icon="close" label="Cancel" @click="$parent.$emit('cancel', props.row)" />
                  <q-btn v-if="['failed', 'cancelled'].includes(props.row.status)" flat dense
                         no-caps icon="replay" label="Resume"
                         @click="$parent.$emit('resume', props.row)" />
                </q-td>
                """,
            )

            with ui.card().classes("w-full gap-2") as bench_card:
                with ui.row().classes("w-full items-center justify-between"):
                    ui.label("Benchmarks running").classes("text-h6")
                    ui.link("All benchmarks", "/benchmarks").classes("text-sm")
                bench_box = ui.column().classes("w-full gap-2")
            bench_card.set_visibility(False)

            ui.label("Downloaded models").classes("text-h6")
            models = ui.table(columns=MODEL_COLUMNS, rows=[], row_key="repo").classes("w-full")
            models.add_slot(
                "body-cell-actions",
                """
                <q-td :props="props">
                  <q-btn flat dense no-caps icon="delete" label="Delete" color="negative"
                         @click="$parent.$emit('delete', props.row)" />
                </q-td>
                """,
            )
            models.add_slot(
                "body-cell-bench",
                """
                <q-td :props="props">
                  <div v-for="h in props.row.headlines" :key="h.id">
                    <a :href="'/benchmarks/' + h.id">{{ h.text }}</a></div>
                  <q-btn-dropdown flat dense no-caps icon="speed" label="Benchmark" size="sm">
                    <q-list dense>
                      <q-item clickable v-close-popup @click="$parent.$emit('bench',
                              {repo: props.row.repo, suite: 'humaneval'})">
                    <q-item-section>HumanEval+ (164 tasks, a few minutes)</q-item-section></q-item>
                      <q-item clickable v-close-popup @click="$parent.$emit('bench',
                              {repo: props.row.repo, suite: 'mbpp'})">
                        <q-item-section>MBPP+ (378 tasks)</q-item-section></q-item>
                    </q-list>
                  </q-btn-dropdown>
                </q-td>
                """,
            )
            models.add_slot(
                "body-cell-fim",
                """
                <q-td :props="props">
                  <q-badge :color="props.row.fim_color" :label="props.row.fim_label">
                    <q-tooltip>{{ props.row.fim_text }}</q-tooltip>
                  </q-badge>
                  <q-btn-dropdown flat dense no-caps size="sm"
                                  :label="props.row.fim_manual ? 'set by hand' : ''">
                    <q-list dense>
                      <q-item v-for="o in ['auto', 'coder', 'tokens', 'none']" :key="o" clickable
                              v-close-popup
                              @click="$parent.$emit('fim', {repo: props.row.repo, state: o})">
                        <q-item-section>{{ {auto: 'Automatic (from the files)', coder: 'Coder',
                          tokens: 'Possible', none: 'No'}[o] }}</q-item-section></q-item>
                    </q-list>
                  </q-btn-dropdown>
                </q-td>
                """,
            )
            models.add_slot(
                "body-cell-fit",
                f"""
                <q-td :props="props">
                  <q-badge :color="{FIT_COLORS}[props.row.fit_level] || 'grey'"
                           :label="props.row.fit">
                    <q-tooltip>{{{{ props.row.fit_text }}}}</q-tooltip>
                  </q-badge>
                </q-td>
                """,
            )

            with ui.expansion("Suggestions from llmfit", icon="lightbulb").classes("w-full"):
                ui.label(
                    "Ideas for models that suit this server's GPU, from llmfit's catalogue (only "
                    "well-known publishers). llmfit scores compressed models for llama.cpp, so use "
                    "Inspect for the real size and fit with vLLM. Finding them takes a few seconds."
                ).classes("text-caption text-grey-7")
                suggest_btn = ui.button("Show suggestions", icon="lightbulb").props(
                    "no-caps outline"
                )
                suggestions = ui.table(columns=SUGGESTION_COLUMNS, rows=[], row_key="repo").classes(
                    "w-full"
                )
                suggestions.set_visibility(False)
                suggestions.add_slot(
                    "body-cell-actions",
                    """
                    <q-td :props="props">
                      <q-btn flat dense no-caps icon="search" label="Inspect"
                             @click="$parent.$emit('pick', props.row)" />
                    </q-td>
                    """,
                )

            with ui.expansion("Hugging Face token", icon="key").classes("w-full"):
                ui.label(
                    "Needed only for gated models such as Llama: accept the model's licence on its "
                    "Hugging Face page with your account, then create a read token under Settings "
                    "→ "
                    "Access Tokens. It is kept on the server and only used for downloads."
                ).classes("text-caption text-grey-7")
                token_state = ui.label().classes("text-body2")
                with ui.row().classes("items-end gap-2"):
                    token_in = (
                        ui.input("Token", password=True, placeholder="hf_…")
                        .props("dense outlined")
                        .classes("min-w-[18rem]")
                    )
                    token_save = ui.button("Save token", icon="save").props("no-caps")
                    token_clear = ui.button("Remove token", icon="delete").props("no-caps flat")

            def show_token_state() -> None:
                """Show whether a Hugging Face token is stored (never the token itself)."""
                token_state.set_text(
                    "A token is stored."
                    if svc.hf_token()
                    else "No token stored (public models only)."
                )

            async def refresh() -> None:
                """Reload storage, downloads and the model list."""
                result = await run.io_bound(svc.model_library)
                if result is None:  # None: the page closed or the app is stopping
                    return
                library, space, rows = result
                fits = await run.io_bound(lambda: [svc.fit_for_local(model) for model in library])
                fims = await run.io_bound(
                    lambda: [svc.fim_support(model.repo) for model in library]
                )
                latest = await run.io_bound(svc.latest_benchmarks) or {}
                benches = await run.io_bound(svc.list_benchmarks, 50) or []
                show_benchmarks([row for row in benches if row["status"] in BENCH_PHASES])
                space_label.set_text(
                    f"{gb(space.free)} free of {gb(space.total)} "
                    f"· models use {gb(sum(m.bytes for m in library))}"
                )
                space_bar.set_value(space.used / space.total if space.total else 0)
                models.rows = [
                    {
                        "repo": model.repo,
                        "format": model_format(model),
                        "size": gb(model.bytes),
                        "modified": local_time(model.modified),
                        "fit": f"{FIT_LABELS[verdict.level]} · {gb(estimate.total)}",
                        "fit_level": verdict.level,
                        "fit_text": verdict.text,
                        "fim_label": FIM_LABELS[support.state][0],
                        "fim_color": FIM_LABELS[support.state][1],
                        "fim_text": FIM_LABELS[support.state][2],
                        "fim_manual": support.manual,
                        "headlines": [
                            {
                                "id": row["id"],
                                "text": f"{row['suite_label']} {row['plus_score']:.1%}",
                            }
                            for row in latest.get(model.repo, [])
                        ],
                        "path": str(model.path),
                    }
                    for model, (estimate, verdict), support in zip(library, fits, fims, strict=True)
                ]
                models.update()
                downloads.rows = [
                    {
                        "id": row["id"],
                        "repo": row["repo"],
                        "revision": row["revision"],
                        "gguf": (row.get("files") or "").split(" ")[0],
                        "status": row["status"],
                        "error": row["error"] if row["status"] == "failed" else "",
                        "fraction": row["bytes_done"] / row["bytes_total"]
                        if row["bytes_total"]
                        else 0,
                        "progress": f"{gb(row['bytes_done'])} of {gb(row['bytes_total'])}",
                        "requested_by": row["requested_by"],
                        "when": local_time(row["started_at"] or row["created_at"]),
                    }
                    for row in rows
                ]
                downloads.update()

            def show_benchmarks(active: list[dict]) -> None:
                """Show the waiting and running benchmarks with their progress.

                Args:
                    active: Benchmark rows that are waiting or running.
                """
                bench_card.set_visibility(bool(active))
                bench_box.clear()
                with bench_box:
                    for row in active:
                        with ui.row().classes("w-full items-center gap-4"):
                            ui.label(f"{row['suite_label']}: {row['repo']}").classes("font-medium")
                            ui.label(BENCH_PHASES[row["status"]]).classes("text-grey-8")
                            fraction = row["done"] / row["total"] if row["total"] else 0
                            ui.linear_progress(value=fraction, show_value=False).classes("w-48")
                            ui.label(f"{row['done']} of {row['total']} tasks").classes(
                                "text-caption"
                            )
                            if row["status"] != "cancelling":
                                ui.button(
                                    "Cancel",
                                    icon="close",
                                    on_click=guarded(
                                        auth, lambda _, i=row["id"]: on_bench_cancel(i)
                                    ),
                                ).props("flat dense no-caps")

            async def on_bench(event) -> None:
                """Start a benchmark of a model, asking first if it would replace a running model.

                Args:
                    event: Table event with the model ``repo`` and the ``suite``.
                """
                repo, suite = event.args["repo"], event.args["suite"]
                try:
                    await run.io_bound(svc.queue_benchmark, actor, repo, suite)
                except ValidationError as exc:
                    if "would replace it" not in str(exc):
                        ui.notify(str(exc), type="negative", multi_line=True)
                        return
                    with ui.dialog() as dialog, ui.card():
                        ui.label("Replace the running model?").classes("text-h6")
                        ui.label(
                            str(exc) + " Everyone using it loses it until it is started again."
                        )
                        with ui.row():
                            ui.button("Replace and benchmark", on_click=lambda: dialog.submit(True)
                                      ).props("no-caps")  # fmt: skip
                            ui.button("Cancel", on_click=lambda: dialog.submit(False)).props(
                                "no-caps flat"
                            )
                    if not await dialog:
                        return
                    if not await act(svc.queue_benchmark, repo, suite, True):
                        return
                ui.notify("Benchmark queued. It starts the model if needed.", type="positive")
                await refresh()

            async def on_bench_cancel(bench_id: int) -> None:
                """Cancel a benchmark.

                Args:
                    bench_id: The benchmark.
                """
                await act(svc.cancel_benchmark, bench_id, done="Benchmark cancelled.")

            async def act(fn, *args, done: str | None = None) -> bool:
                """Run a service call as this user, show errors or ``done``, then refresh.

                Args:
                    fn: Service function called as ``fn(actor, *args)``.
                    *args: Further arguments for ``fn``.
                    done: Message to show on success; nothing if None.

                Returns:
                    True if the call succeeded.
                """
                try:
                    await run.io_bound(fn, actor, *args)
                except ValidationError as exc:
                    ui.notify(str(exc), type="negative", multi_line=True)
                    return False
                if done:
                    ui.notify(done, type="positive")
                await refresh()
                return True

            async def on_inspect() -> None:
                """Look the model up on Hugging Face and show its size, licence and files."""
                info_box.clear()
                try:
                    info = await run.io_bound(
                        svc.inspect_model, repo_in.value or "", rev_in.value or ""
                    )
                except ValidationError as exc:
                    ui.notify(str(exc), type="negative", multi_line=True)
                    return
                with info_box:
                    ui.label(info.repo).classes("text-subtitle1 font-medium")
                    params = (
                        f"{info.parameters / 1e9:.1f} B parameters · " if info.parameters else ""
                    )
                    ui.label(
                        f"{params}{info.architecture or 'unknown architecture'}"
                        f"{' · licence ' + info.license if info.license else ''}"
                    )
                    if info.gated:
                        ui.label(
                            "Gated model: accept its licence on Hugging Face and store a token "
                            "below."
                        ).classes("text-orange-9")
                    if not (info.has_safetensors or info.gguf or info.packs):
                        ui.label(
                            "This model has no safetensors weights (vLLM), no GGUF file "
                            "(llama.cpp, Magnitude), no .basalt file (Basalt) and no .rad file "
                            "(Radiance), so the AI session can't use it."
                        ).classes("text-negative")
                        return
                    options = {}
                    if info.has_safetensors:
                        options[""] = (
                            f"safetensors, {gb(info.total_bytes)} in {len(info.files)} files (vLLM)"
                        )
                    for model in info.gguf:
                        label = model.quant or model.name
                        options[model.name] = (
                            f"GGUF {label}, {gb(model.bytes)} (llama.cpp, Magnitude)"
                        )
                    engine = await run.io_bound(svc.ai_engine)
                    for model in info.packs:
                        label = model.quant or model.name
                        name = ENGINE_NAMES[pack_engine(model.name)]
                        options[model.name] = f"{name} {label}, {gb(model.bytes)} ({name})"
                    best = preferred(list(info.gguf))
                    packs = [p for p in info.packs if pack_engine(p.name) == engine]
                    if packs or best is None:
                        # The smallest of 4 bits or more, else the smallest.
                        packs = packs or list(info.packs)
                        good = [p for p in packs if (basalt.bits(p.quant) or 8) >= 4]
                        best = next(iter(good or packs), None)
                    first = (
                        best.name if best and (engine in FILE_ENGINES or "" not in options) else ""
                    )
                    if (
                        loaded is not None
                        and loaded.repo == info.repo
                        and loaded.choice.model_file in options
                    ):
                        first = loaded.choice.model_file
                    choice["gguf"] = first
                    weights = ui.select(options, label="Weights to download", value=first).classes(
                        "min-w-[24rem]"
                    )
                    fit_box = ui.column().classes("gap-1")

                async def show_fit() -> None:
                    """Show the GPU memory estimate of the chosen weights."""
                    choice["gguf"] = weights.value or ""
                    fit_box.clear()
                    with fit_box:
                        spinner = ui.spinner()
                    estimate, verdict = await run.io_bound(
                        svc.fit_for_download, info, choice["gguf"]
                    )
                    gpu = await run.io_bound(svc.model_gpu)
                    spinner.delete()
                    with fit_box:
                        fit_details(estimate, verdict, gpu)

                weights.on_value_change(guarded(auth, show_fit))
                await show_fit()

            async def on_suggest() -> None:
                """Run llmfit (or use its recent answer) and show the suggestions."""
                suggest_btn.props("loading")
                try:
                    picked = await run.io_bound(svc.model_suggestions)
                except ValidationError as exc:
                    ui.notify(str(exc), type="negative", multi_line=True)
                    return
                finally:
                    suggest_btn.props(remove="loading")
                suggestions.rows = [
                    {
                        "repo": item.repo,
                        "params": f"{item.params_b:.1f} B" if item.params_b else "–",
                        "category": item.category,
                        "license": item.license,
                        "score": f"{item.score:.0f}",
                    }
                    for item in picked
                ]
                suggestions.set_visibility(True)
                suggestions.update()

            async def on_pick(event) -> None:
                """Put a suggested model in the download form and inspect it.

                Args:
                    event: Table event with the suggestion row.
                """
                repo_in.set_value(event.args["repo"])
                rev_in.set_value("")
                await on_inspect()

            async def on_download() -> None:
                """Queue the download of the model in the form."""
                ok = await act(
                    svc.download_model,
                    repo_in.value or "",
                    rev_in.value or "",
                    choice["gguf"],
                    done="Download queued. It runs in the background.",
                )
                if ok:
                    info_box.clear()
                    choice["gguf"] = ""

            async def on_cancel(event) -> None:
                """Cancel a download.

                Args:
                    event: Table event with the download row.
                """
                await act(svc.cancel_download, event.args["id"], done="Download cancelled.")

            async def on_resume(event) -> None:
                """Queue a failed or cancelled download again (same commit); it resumes.

                Args:
                    event: Table event with the download row.
                """
                await act(
                    svc.download_model,
                    event.args["repo"],
                    event.args["revision"],
                    event.args.get("gguf") or "",
                    done="Download queued again.",
                )

            async def on_delete(event) -> None:
                """Ask for confirmation, then delete a downloaded model.

                Args:
                    event: Table event with the model row.
                """
                row = event.args
                with ui.dialog() as dialog, ui.card():
                    ui.label(f"Delete {row['repo']} ({row['size']})?")
                    ui.label("It can be downloaded again later.").classes("text-grey-8")
                    with ui.row():
                        ui.button("Delete", color="negative", on_click=lambda: dialog.submit(True)
                                  ).props("no-caps")  # fmt: skip
                        ui.button("Cancel", on_click=lambda: dialog.submit(False)).props(
                            "no-caps flat"
                        )
                if await dialog:
                    await act(svc.delete_model, row["repo"], done="Deleted.")

            async def on_token_save() -> None:
                """Store the token from the form, then clear the field."""
                if await act(svc.set_hf_token, token_in.value or "", done="Token saved."):
                    token_in.set_value("")
                    show_token_state()

            async def on_token_clear() -> None:
                """Remove the stored token."""
                if await act(svc.set_hf_token, "", done="Token removed."):
                    show_token_state()

            inspect_btn.on_click(guarded(auth, on_inspect))
            suggest_btn.on_click(guarded(auth, on_suggest))
            suggestions.on("pick", guarded(auth, on_pick))
            download_btn.on_click(guarded(auth, on_download))
            downloads.on("cancel", guarded(auth, on_cancel))
            downloads.on("resume", guarded(auth, on_resume))

            async def on_fim(event) -> None:
                """Set a model's code completion support by hand, or back to automatic.

                Args:
                    event: The table event with the model and the state.
                """
                await act(svc.set_fim_support, event.args["repo"], event.args["state"])

            models.on("fim", guarded(auth, on_fim))
            models.on("delete", guarded(auth, on_delete))
            models.on("bench", guarded(auth, on_bench))
            token_save.on_click(guarded(auth, on_token_save))
            token_clear.on_click(guarded(auth, on_token_clear))
            show_token_state()
            ui.timer(3.0, guarded(auth, refresh))
            ui.timer(3.0, guarded(auth, refresh_session))
            ui.timer(0.1, guarded(auth, refresh), once=True)
            ui.timer(0.1, guarded(auth, refresh_session), once=True)
        return None
