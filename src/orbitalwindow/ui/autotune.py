# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The autotune page: plan, approve, follow and use autotune runs (#122, ADR 0053)."""

import math
from typing import Any

from fastapi import Request
from fastapi.responses import RedirectResponse
from nicegui import run, ui

from ..autotune import BACKEND_LABELS, MEMORIES, PRIORITIES, TASK_TYPES
from ..users import ValidationError
from .benchmarks import drafting_text, memory_text, percent
from .common import authenticate, frame, guarded, local_time, service

EXPLANATION = (
    "Autotune finds the engine, backend and quant that work best on this server for a task type. "
    "Give the task type, the sessions at the same time, the model, the priority and the memory "
    "that the model may use. OrbitalWindow makes a plan "
    "from the GPU, the memory and the disk, and shows its steps with a rough size and time. "
    "Nothing runs before you approve the plan. While it runs, the AI model is not available to "
    "users. At the end, the quants that did not win are deleted and the best option starts."
)
STEP_COLUMNS = [
    {"name": "step", "label": "Step", "field": "step", "align": "left"},
    {"name": "status", "label": "Status", "field": "status", "align": "left"},
    {"name": "note", "label": "", "field": "note", "align": "left"},
]
RESULT_COLUMNS = [
    {"name": "best", "label": "", "field": "best", "align": "center"},
    {"name": "option", "label": "Option", "field": "option", "align": "left"},
    {"name": "status", "label": "Status", "field": "status", "align": "left"},
    {"name": "tokens", "label": "Tokens per session", "field": "tokens", "align": "right"},
    {"name": "first", "label": "First word", "field": "first", "align": "right"},
    {"name": "session", "label": "Tokens/s per session", "field": "session", "align": "right"},
    {"name": "total", "label": "Tokens/s total", "field": "total", "align": "right"},
    {"name": "plus", "label": "HumanEval+", "field": "plus", "align": "right"},
    {"name": "memory", "label": "Memory used", "field": "memory", "align": "right"},
    {"name": "use", "label": "", "field": "use", "align": "right"},
]
RUN_COLUMNS = [
    {"name": "id", "label": "Run", "field": "id", "align": "left"},
    {"name": "repo", "label": "Model", "field": "repo", "align": "left"},
    {"name": "task", "label": "Task type", "field": "task", "align": "left"},
    {"name": "sessions", "label": "Sessions", "field": "sessions", "align": "right"},
    {"name": "status", "label": "Status", "field": "status", "align": "left"},
    {"name": "when", "label": "Made", "field": "when", "align": "left"},
]
STATUS_TEXT = {
    "planned": "Plan: waiting for approval",
    "queued": "Approved: waiting to start",
    "running": "Running",
    "cancelling": "Stopping",
    "done": "Done",
    "cancelled": "Cancelled",
    "failed": "Failed",
}
PHASE_TEXT = {"starting": "starting the model", "tests": "tests", "humaneval": "HumanEval+"}


def option_text(step: dict[str, Any]) -> str:
    """Name a run step's option in one line.

    Args:
        step: A row of ``autotune_steps``.

    Returns:
        For example ``llama.cpp Vulkan, Q4_K_M, 131,072 tokens per session, 2 sessions``.
    """
    backend = BACKEND_LABELS.get("" if step["engine"] == "vllm" else step["backend"], "")
    return (
        f"{backend}, {step['quant']}, {step['tokens'] or 0:,} tokens per session, "
        f"{step['sessions']} sessions, {drafting_text(step['mtp'])}"
    )


def number(value: float | None, unit: str = "", digits: int = 1) -> str:
    """Format a result, or ``–`` when it is missing.

    Args:
        value: The value.
        unit: Added after the value.
        digits: Digits after the point.

    Returns:
        For example ``3.9 s``.
    """
    return "–" if value is None else f"{value:.{digits}f}{unit}"


def run_summary_text(run_row: dict[str, Any]) -> str:
    """Say where a run is: its plan, what is left, or how long it took and what won.

    Args:
        run_row: The run, from ``Service.get_autotune``.

    Returns:
        For example ``4 runs, 25 GB download, >100 min``, ``To do: 2 runs, >60 min`` or
        ``Took 95 min. Best: llama.cpp Vulkan, Q4_K_M, …``.
    """
    if not run_row["steps"]:
        return "No option can be tested."
    status = run_row["status"]
    if status in ("planned", "queued"):
        return run_row["summary"]
    if status in ("running", "cancelling"):
        return f"To do: {run_row['summary']}"
    text = ""
    if run_row["took_seconds"] is not None:
        text = f"Took {math.ceil(run_row['took_seconds'] / 60)} min."
    best = next((s for s in run_row["steps"] if s["id"] == run_row["best_step"]), None)
    if best is not None:
        text += f" Best: {option_text(best)}."
    return text.strip()


def choice_text(run_row: dict[str, Any]) -> str:
    """Say the priority and the memory that the admin chose for a run.

    Args:
        run_row: The run, from ``Service.get_autotune``.

    Returns:
        For example ``Quality: …. GPU memory only.``; empty for an old run that only
        started a benchmark's model (#130).
    """
    if run_row["benchmark_id"]:
        return ""
    drafting = "Drafting (MTP) where the engine and the model can" if run_row["mtp"] else ""
    texts = (PRIORITIES.get(run_row["priority"]), MEMORIES.get(run_row["memory"]), drafting)
    return " ".join(f"{text}." for text in texts if text)


def more_tokens_text(run_row: dict[str, Any]) -> str:
    """Name the tested option with more tokens per session than the best one, if there is one.

    Autotune does not weigh the tokens above the task type's minimum, but an admin can want a
    longer context more than speed or a point of HumanEval+ (Martin, on #129).

    Args:
        run_row: The run, from ``Service.get_autotune``.

    Returns:
        A sentence with the option and its results; empty without such an option.
    """
    best = next((s for s in run_row["steps"] if s["id"] == run_row["best_step"]), None)
    if best is None:
        return ""
    longer = [
        s
        for s in run_row["steps"]
        if s["kind"] == "run" and s["status"] == "done" and (s["tokens"] or 0) > best["tokens"]
    ]
    if not longer:
        return ""
    step = max(longer, key=lambda s: (s["tokens"], s["plus_score"] or 0))
    return (
        f"More tokens per session: {option_text(step)} (HumanEval+ {percent(step['plus_score'])}, "
        f"{number(step['session_tokens_per_second'])} tokens/s per session). The best option has "
        f"HumanEval+ {percent(best['plus_score'])} and "
        f"{number(best['session_tokens_per_second'])} tokens/s. To take the longer context, press "
        "Use these settings on that option."
    )


def step_rows(run_row: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the rows of the steps table.

    Args:
        run_row: The run, from ``Service.get_autotune``.

    Returns:
        One row a step.
    """
    rows = []
    for step in run_row["steps"]:
        status = step["status"]
        if status == "running" and step["phase"]:
            status = f"running: {PHASE_TEXT.get(step['phase'], step['phase'])}"
        rows.append(
            {"id": step["id"], "step": step["text"], "status": status, "note": step["error"]}
        )
    return rows


def result_rows(run_row: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the rows of the results table: one for each run step.

    Args:
        run_row: The run, from ``Service.get_autotune``.

    Returns:
        The rows; ``can_use`` for an option that passed its tests.
    """
    rows = []
    for step in run_row["steps"]:
        if step["kind"] != "run":
            continue
        rows.append(
            {
                "id": step["id"],
                "best": "★" if step["id"] == run_row["best_step"] else "",
                "option": option_text(step),
                "status": step["status"],
                "tokens": f"{step['tokens'] or 0:,}",
                "first": number(step["first_word_seconds"], " s"),
                "session": number(step["session_tokens_per_second"]),
                "total": number(step["total_tokens_per_second"]),
                "plus": percent(step["plus_score"]),
                "memory": memory_text(step["gpu_bytes"], step["host_used_bytes"]),
                "can_use": step["status"] == "done" and run_row["status"] in ("done", "cancelled"),
            }
        )
    return rows


@ui.page("/ai/autotune")
def autotune_page(request: Request) -> RedirectResponse | None:
    """Render the autotune page for AI managers and admins.

    Args:
        request: The incoming page request.

    Returns:
        A redirect if not logged in as an AI manager or admin, else None (the page is rendered).
    """
    auth = authenticate(request, ai=True)
    if isinstance(auth, RedirectResponse):
        return auth
    svc = service()
    actor = auth.user.name
    shown: dict[str, int | None] = {"run": None}
    with frame(auth, "Autotune"):
        with ui.column().classes("w-full p-4 gap-4"):
            with ui.row().classes("w-full items-center"):
                ui.label("Autotune").classes("text-h5")
                ui.space()
                ui.link("Back to AI", "/ai")
            ui.label(EXPLANATION).classes("text-grey-8")

            with ui.card().classes("w-full"):
                ui.label("New plan").classes("text-h6")
                with ui.row().classes("items-end gap-4 w-full"):
                    task_in = ui.select(
                        {key: task.label for key, task in TASK_TYPES.items()},
                        value="coding",
                        label="Task type",
                    ).classes("min-w-[12rem]")
                    sessions_in = ui.number(
                        "Sessions at the same time", value=svc.ai_users(), min=2, max=20, step=1
                    ).classes("w-44")
                    model_in = ui.input(
                        "Model (Hugging Face repository)",
                        placeholder="unsloth/Qwen3.6-35B-A3B-GGUF",
                    ).classes("min-w-[24rem]")
                    priority_in = ui.select(PRIORITIES, value="quick", label="Priority").classes(
                        "min-w-[22rem]"
                    )
                    memory_in = ui.select(MEMORIES, value="gpu", label="Memory").classes(
                        "min-w-[22rem]"
                    )
                    mtp_in = ui.switch("Drafting (MTP)", value=svc.ai_mtp())
                    plan_btn = ui.button("Make a plan", icon="checklist").props("no-caps")
                task_note = ui.label().classes("text-caption text-grey-7")
                ui.label(
                    "Drafting (MTP): the model guesses some tokens before it calculates them. When "
                    "it is on, each option whose engine and model can draft is tested with it. The "
                    "other options are tested without it."
                ).classes("text-caption text-grey-7")

            with ui.card().classes("w-full gap-2") as run_card:
                with ui.row().classes("w-full items-center"):
                    run_title = ui.label().classes("text-h6")
                    ui.space()
                    run_status = ui.badge()
                run_summary = ui.label().classes("text-body1")
                run_notes = ui.column().classes("gap-0")
                with ui.row().classes("gap-2"):
                    approve_btn = ui.button("Approve and run", icon="play_arrow").props(
                        "no-caps color=positive"
                    )
                    cancel_btn = ui.button("Cancel", icon="stop").props("no-caps flat")
                steps = ui.table(columns=STEP_COLUMNS, rows=[], row_key="id").classes("w-full")
                results_label = ui.label("Results").classes("text-subtitle1")
                results = ui.table(columns=RESULT_COLUMNS, rows=[], row_key="id").classes("w-full")
                results.add_slot(
                    "body-cell-use",
                    """
                    <q-td :props="props">
                      <q-btn v-if="props.row.can_use" flat dense no-caps color="primary"
                        label="Use these settings" @click="$parent.$emit('use', props.row.id)" />
                    </q-td>
                    """,
                )
                with ui.expansion("Options not tested", icon="info").classes("w-full") as skipped:
                    skipped_list = ui.column().classes("gap-0")
            run_card.set_visibility(False)

            ui.label("Earlier runs").classes("text-h6")
            runs = ui.table(columns=RUN_COLUMNS, rows=[], row_key="id").classes("w-full")

            def show_task() -> None:
                task = TASK_TYPES[task_in.value]
                task_note.set_text(
                    f"{task.label}: at least {task.min_tokens:,} tokens per session; autotune "
                    f"tries to get to {task.target_tokens:,}."
                )

            task_in.on_value_change(lambda _: show_task())
            show_task()

            def show_run(run_row: dict[str, Any] | None) -> None:
                run_card.set_visibility(run_row is not None)
                if run_row is None:
                    return
                status = run_row["status"]
                run_title.set_text(
                    f"Run {run_row['id']}: {run_row['repo']}, {run_row['task_label']}, "
                    f"{run_row['sessions']} sessions"
                )
                run_status.set_text(STATUS_TEXT.get(status, status))
                run_status.props(
                    "color=" + {"done": "positive", "planned": "orange"}.get(status, "primary")
                )
                text = run_summary_text(run_row)
                if run_row["error"]:
                    text += f" {run_row['error']}"
                run_summary.set_text(text)
                run_notes.clear()
                with run_notes:
                    for note in (choice_text(run_row), more_tokens_text(run_row)):
                        if note:
                            ui.label(note).classes("text-body2")
                    if status == "planned" and run_row["steps"]:
                        ui.label(
                            "The AI model is not available to users while autotune runs."
                        ).classes("text-orange-9")
                    if run_row["approved_by"]:
                        ui.label(
                            f"Made by {run_row['created_by']}, approved by "
                            f"{run_row['approved_by']}."
                        ).classes("text-caption text-grey-7")
                approve_btn.set_visibility(status == "planned" and bool(run_row["runs"]))
                cancel_btn.set_visibility(status in ("planned", "queued", "running"))
                steps.rows = step_rows(run_row)
                steps.update()
                rows = result_rows(run_row)
                started = status not in ("planned", "queued")
                results_label.set_visibility(started and bool(rows))
                results.set_visibility(started and bool(rows))
                results.rows = rows
                results.update()
                skipped.set_visibility(bool(run_row["skipped"]))
                skipped_list.clear()
                with skipped_list:
                    for line in run_row["skipped"]:
                        ui.label(line).classes("text-body2")

            async def refresh() -> None:
                rows = await run.io_bound(svc.list_autotunes)
                if rows is None:  # the page closed or the app is stopping
                    return
                runs.rows = [
                    {
                        "id": row["id"],
                        "repo": row["repo"],
                        "task": TASK_TYPES[row["task_type"]].label,
                        "sessions": row["sessions"],
                        "status": STATUS_TEXT.get(row["status"], row["status"]),
                        "when": local_time(row["created_at"]),
                    }
                    for row in rows
                ]
                runs.update()
                if shown["run"] is None and rows:
                    shown["run"] = rows[0]["id"]
                if not model_in.value:
                    state = await run.io_bound(svc.ai.state)
                    if state is not None and state.repo:
                        model_in.set_value(state.repo)
                run_row = (
                    await run.io_bound(svc.get_autotune, shown["run"]) if shown["run"] else None
                )
                show_run(run_row)

            async def act(fn, *args, done: str = "") -> Any:
                try:
                    result = await run.io_bound(fn, actor, *args)
                except ValidationError as exc:
                    ui.notify(str(exc), type="negative", multi_line=True)
                    return None
                if done:
                    ui.notify(done, type="positive")
                return True if result is None else result

            async def on_plan() -> None:
                plan_btn.props("loading")
                try:
                    run_id = await act(
                        svc.plan_autotune,
                        task_in.value,
                        sessions_in.value,
                        (model_in.value or "").strip(),
                        priority_in.value,
                        memory_in.value,
                        bool(mtp_in.value),
                    )
                finally:
                    plan_btn.props(remove="loading")
                if run_id:
                    shown["run"] = run_id
                    await refresh()

            async def on_approve() -> None:
                if shown["run"] and await act(
                    svc.approve_autotune, shown["run"], done="Approved. Autotune starts."
                ):
                    await refresh()

            async def on_cancel() -> None:
                if shown["run"]:
                    await act(svc.cancel_autotune, shown["run"], done="Cancelled.")
                    await refresh()

            async def on_use(event) -> None:
                run_id = await act(svc.plan_use_settings, int(event.args))
                if run_id:
                    shown["run"] = run_id
                    await refresh()
                    ui.notify(
                        "A plan to use these settings is ready. Check it, then approve it.",
                        type="info",
                    )

            def on_pick(event) -> None:
                shown["run"] = int(event.args[1]["id"])
                ui.timer(0.01, guarded(auth, refresh), once=True)

            plan_btn.on_click(guarded(auth, on_plan))
            approve_btn.on_click(guarded(auth, on_approve))
            cancel_btn.on_click(guarded(auth, on_cancel))
            results.on("use", guarded(auth, on_use))
            runs.on("rowClick", guarded(auth, on_pick))
            ui.timer(5.0, guarded(auth, refresh))
            ui.timer(0.1, guarded(auth, refresh), once=True)
        return None
