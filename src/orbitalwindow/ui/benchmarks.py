# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Benchmarks for every user: all results, and the full report of one benchmark."""

from typing import Any

from fastapi import Request
from fastapi.responses import RedirectResponse
from nicegui import run, ui

from ..aisession import FILE_ENGINES
from ..autotune import BACKEND_LABELS
from ..benchmarks import BenchmarkSettings, quant_of, task_results
from ..users import ValidationError
from .common import PageAuth, authenticate, frame, guarded, local_time, service

COLUMNS = [
    {"name": "repo", "label": "Model", "field": "repo", "align": "left", "sortable": True},
    {"name": "suite", "label": "Benchmark", "field": "suite", "align": "left", "sortable": True},
    {"name": "plus", "label": "Score (plus)", "field": "plus", "align": "right", "sortable": True},
    {"name": "base", "label": "Score (base)", "field": "base", "align": "right", "sortable": True},
    {"name": "status", "label": "Status", "field": "status", "align": "left"},
    {"name": "when", "label": "Run", "field": "when", "align": "left", "sortable": True},
    {"name": "duration", "label": "Took", "field": "duration", "align": "right"},
    {"name": "memory", "label": "Memory used", "field": "memory", "align": "left"},
    {"name": "settings", "label": "Settings", "field": "settings", "align": "left"},
    {"name": "report", "label": "", "field": "report", "align": "right"},
]
EXPLANATION = (
    "Coding benchmarks from EvalPlus: the model writes a Python function for each task, and the "
    "function is run against tests. Base uses the original tests (HumanEval, MBPP); plus adds "
    "many more tests (HumanEval+, MBPP+) and is the stricter, more reliable score. One greedy "
    "answer per task, thinking switched off. Repeated runs can differ by a few points, because "
    "the server answers many tasks at once."
)


def percent(value: float | None) -> str:
    """Format a score.

    Args:
        value: Share from 0 to 1, or None.

    Returns:
        For example ``36.6 %``; ``–`` for None.
    """
    return f"{value * 100:.1f} %" if value is not None else "–"


def duration(seconds: float | None) -> str:
    """Format a run time.

    Args:
        seconds: Seconds, or None.

    Returns:
        For example ``3 min 12 s``; ``–`` for None.
    """
    if seconds is None:
        return "–"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes} min {rest} s" if minutes else f"{rest} s"


def memory_text(gpu_bytes: int | None, host_bytes: int | None) -> str:
    """Say how much memory a model used.

    Args:
        gpu_bytes: GPU memory in use while it ran, or None.
        host_bytes: System memory of the model's container, or None.

    Returns:
        For example ``29.1 GB GPU + 12.0 GB system``; ``–`` when nothing was measured.
    """
    parts = [
        f"{size / 1024**3:.1f} GB {name}"
        for size, name in ((gpu_bytes, "GPU"), (host_bytes, "system"))
        if size is not None
    ]
    return " + ".join(parts) or "–"


def drafting_text(mtp: bool | None) -> str:
    """Say whether a model drafted with its MTP layers (#141).

    Args:
        mtp: The value; None for a benchmark from before #141, when it was always off.

    Returns:
        ``drafting (MTP) on`` or ``drafting (MTP) off``.
    """
    return f"drafting (MTP) {'on' if mtp else 'off'}"


def settings_text(row: dict[str, Any]) -> str:
    """Describe the session settings a benchmark ran with.

    Args:
        row: The benchmark.

    Returns:
        For example ``llama.cpp Vulkan · Q4_K_M · 16,384 tokens per session · 2 sessions``, or
        ``GPU 0 · 8,192 tokens · 35 %`` for an older benchmark. llama.cpp has no GPU share.
    """
    if row["gpu_index"] is None:
        return "–"
    share = f" · {row['gpu_share']:.0%}" if row["gpu_share"] else ""
    drafting = drafting_text(row.get("mtp"))
    if row.get("engine"):  # not known for older benchmarks (#130)
        quant = quant_of(row["model_file"]) if row["engine"] in FILE_ENGINES else "safetensors"
        run_text = f" · autotune run {row['autotune_run']}" if row.get("autotune_run") else ""
        return (
            f"{BACKEND_LABELS.get(row['backend'], row['backend'])} · {quant} · "
            f"{row['context']:,} tokens per session · {row['sessions']} sessions · "
            f"{drafting}{share}{run_text}"
        )
    return f"GPU {row['gpu_index']} · {row['context']:,} tokens · {drafting}{share}"


def load_text(wanted: BenchmarkSettings) -> list[str]:
    """Say what the Load button does, for its confirmation.

    Args:
        wanted: The benchmark's settings.

    Returns:
        One text a line.
    """
    choice = wanted.choice
    share = f", {wanted.gpu_share:.0%} of the GPU memory" if wanted.gpu_share else ""
    lines = [
        f"{BACKEND_LABELS.get(choice.backend, choice.backend)}, {wanted.quant}, GPU "
        f"{wanted.gpu_index}, {wanted.context:,} tokens per session, {choice.users} sessions"
        f", {drafting_text(choice.mtp)}{share}."
    ]
    if wanted.missing:
        lines.append(
            f"This older benchmark did not keep its {', '.join(wanted.missing)}. The AI settings "
            "of now are used for them."
        )
    if wanted.on_server:
        lines.append(
            "These become the AI settings. A running model keeps running: stop it and press Start "
            "on the AI page to use them."
        )
    else:
        lines.append(
            "The model's files are no longer on the server. The AI page opens with the download "
            "filled in. After the download, load this benchmark again."
        )
    used = f" The benchmark used {choice.image}." if choice.image else ""
    lines.append(
        "The model starts with the engine version of now, so the speed and the answers can differ "
        f"from the benchmark.{used}"
    )
    return lines


def add_load_button(auth: PageAuth, bench_id: int) -> None:
    """Add the button that loads a benchmark's settings into the AI page (#130).

    Args:
        auth: Session of the page (an AI manager or admin).
        bench_id: The benchmark.
    """
    svc = service()

    async def on_load() -> None:
        """Ask for confirmation, save the AI settings and open the AI page."""
        try:
            wanted = await run.io_bound(svc.benchmark_settings, bench_id)
            with ui.dialog() as dialog, ui.card():
                ui.label(f"Load the settings of this benchmark of {wanted.repo}?").classes(
                    "text-h6"
                )
                for line in load_text(wanted):
                    ui.label(line)
                with ui.row():
                    ui.button(
                        "Load" if wanted.on_server else "Open the download",
                        on_click=lambda: dialog.submit(True),
                    ).props("no-caps")
                    ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("no-caps flat")
            if not await dialog:
                return
            user = auth.check()  # the page is for every user, so it does not check this right
            if user is None or not user.can_manage_ai:
                ui.notify("Only AI managers and admins can load settings.", type="negative")
                return
            await run.io_bound(svc.load_benchmark_settings, auth.user.name, bench_id)
        except ValidationError as exc:
            ui.notify(str(exc), type="negative", multi_line=True)
            return
        ui.navigate.to(f"/ai?benchmark={bench_id}")

    ui.button("Load", icon="upload", on_click=guarded(auth, on_load)).props("no-caps").tooltip(
        "Use the settings of this benchmark for the AI model"
    )


@ui.page("/benchmarks")
def benchmarks_page(request: Request) -> RedirectResponse | None:
    """Render the list of all benchmarks.

    Args:
        request: The incoming page request.

    Returns:
        A redirect if not logged in, else None (the page is rendered).
    """
    auth = authenticate(request)
    if isinstance(auth, RedirectResponse):
        return auth
    svc = service()
    with frame(auth, "Benchmarks"):
        with ui.column().classes("w-full p-4 gap-4"):
            ui.label("AI model benchmarks").classes("text-h5")
            ui.label(EXPLANATION).classes("text-grey-8")
            table = ui.table(columns=COLUMNS, rows=[], row_key="id").classes("w-full")
            table.add_slot(
                "body-cell-report",
                """
                <q-td :props="props">
                  <a v-if="props.row.status === 'done'" :href="'/benchmarks/' + props.row.id">
                    Report</a>
                </q-td>
                """,
            )

            async def refresh() -> None:
                """Reload the table."""
                rows = await run.io_bound(svc.list_benchmarks)
                if rows is None:  # the page closed or the app is stopping
                    return
                table.rows = [
                    {
                        "id": row["id"],
                        "repo": row["repo"],
                        "suite": row["suite_label"],
                        "plus": percent(row["plus_score"]),
                        "base": percent(row["base_score"]),
                        "status": row["status"],
                        "when": local_time(row["created_at"]),
                        "duration": duration(row["seconds"]),
                        "memory": memory_text(row["gpu_bytes"], row["host_bytes"]),
                        "settings": settings_text(row),
                    }
                    for row in rows
                ]
                table.update()

            ui.timer(10.0, guarded(auth, refresh))
            ui.timer(0.1, guarded(auth, refresh), once=True)
        return None


@ui.page("/benchmarks/{bench_id}")
def benchmark_report(request: Request, bench_id: int) -> RedirectResponse | None:
    """Render the full report of one benchmark.

    Args:
        request: The incoming page request.
        bench_id: The benchmark.

    Returns:
        A redirect if not logged in, else None (the page is rendered).
    """
    auth = authenticate(request)
    if isinstance(auth, RedirectResponse):
        return auth
    svc = service()
    with frame(auth, "Benchmark report"):
        row = svc.get_benchmark(bench_id)
        with ui.column().classes("w-full p-4 gap-4"):
            ui.link("← All benchmarks", "/benchmarks")
            if row is None:
                ui.label("There is no such benchmark.").classes("text-h6")
                return None
            with ui.row().classes("w-full items-center"):
                ui.label(f"{row['suite_label']}: {row['repo']}").classes("text-h5")
                ui.space()
                if auth.user.can_manage_ai and row["status"] == "done":
                    add_load_button(auth, bench_id)
            with ui.card().classes("w-full"):
                with ui.row().classes("gap-12"):
                    for label, value in (
                        ("Score (plus)", percent(row["plus_score"])),
                        ("Score (base)", percent(row["base_score"])),
                        (
                            "Tasks passed (plus / base / all)",
                            f"{row['plus_pass']} / {row['base_pass']} / {row['tasks']}"
                            if row["tasks"]
                            else "–",
                        ),
                        ("Memory used", memory_text(row["gpu_bytes"], row["host_bytes"])),
                    ):
                        with ui.column().classes("gap-0"):
                            ui.label(label).classes("text-caption text-grey-7")
                            ui.label(value).classes("text-h6")
                ui.label(
                    f"Status {row['status']} · run {local_time(row['created_at'])} by "
                    f"{row['started_by']} · took {duration(row['seconds'])} · {settings_text(row)}"
                ).classes("text-grey-8")
                if row["error"]:
                    ui.code(row["error"]).classes("w-full text-xs")
                ui.label(EXPLANATION).classes("text-caption text-grey-7")
                with ui.row().classes("gap-4"):
                    for name in ("samples.jsonl", "raw.jsonl", "samples_eval_results.json"):
                        ui.link(name, f"/benchmarks/{bench_id}/files/{name}").classes("text-sm")
            tasks = task_results(svc.benchmarks.folder(bench_id))
            if tasks:
                ui.label("Tasks").classes("text-h6")
                columns = [
                    {"name": "task_id", "label": "Task", "field": "task_id", "align": "left"},
                    {"name": "base", "label": "Base tests", "field": "base", "align": "left"},
                    {"name": "plus", "label": "Plus tests", "field": "plus", "align": "left"},
                ]
                table = ui.table(
                    columns=columns, rows=tasks, row_key="task_id", pagination=50
                ).classes("w-full")
                table.add_slot(
                    "body",
                    """
                <q-tr :props="props" @click="props.expand = !props.expand" class="cursor-pointer">
                      <q-td key="task_id" :props="props">{{ props.row.task_id }}</q-td>
                      <q-td key="base" :props="props">
                        <q-badge :color="props.row.base === 'pass' ? 'positive' : 'negative'"
                                 :label="props.row.base" /></q-td>
                      <q-td key="plus" :props="props">
                        <q-badge :color="props.row.plus === 'pass' ? 'positive' : 'negative'"
                                 :label="props.row.plus" /></q-td>
                    </q-tr>
                    <q-tr v-show="props.expand" :props="props">
                      <q-td colspan="100%">
                        <pre style="white-space: pre-wrap; font-size: 12px"
                        >{{ props.row.solution }}</pre>
                      </q-td>
                    </q-tr>
                    """,
                )
                ui.label("Click a task to see the code the model wrote.").classes(
                    "text-caption text-grey-7"
                )
        return None
