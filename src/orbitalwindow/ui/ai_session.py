# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The AI session card on the AI page: start a downloaded model with vLLM, follow it, stop it."""

from collections.abc import Awaitable, Callable
from typing import Any

from nicegui import run, ui

from ..aisession import FILE_ENGINES, MAX_USERS, MIN_USERS, SessionState
from ..benchmarks import BenchmarkSettings
from ..fit import CODING_CONTEXT, GIB, LLAMACPP_MTP_BYTES, SUGGESTED_CONTEXT
from ..service import Service
from ..users import ValidationError
from .common import PageAuth, guarded, local_time

STATUS_COLORS = {"running": "positive", "starting": "orange", "failed": "negative"}
LOADING = " · loading, this can take several minutes"
SHORT_FOR_CODING = (
    f"Coding tools such as OpenCode need a context of at least {CODING_CONTEXT:,} tokens; "
    "choose a smaller model for them."
)
NO_DRAFTING = "This model or the AI engine can't draft, so the model runs without it."


def show_drafting(switch: ui.switch, note: ui.label, can_draft: bool, model: str) -> None:
    """Make the drafting switch grey when the model or the engine can't draft (#141).

    Args:
        switch: The switch; its value (the setting) stays.
        note: The label that says why it is grey.
        can_draft: The engine can draft with the model.
        model: The chosen model; empty without one.
    """
    switch.set_enabled(can_draft)
    note.set_visibility(bool(model) and not can_draft)


def session_card(
    auth: PageAuth, svc: Service, loaded: BenchmarkSettings | None = None
) -> Callable[[], Awaitable[None]]:
    """Add the AI session card to the current container.

    Args:
        auth: Session of the page.
        svc: The application service.
        loaded: Settings of a benchmark to fill in the form with, one time (its Load button).

    Returns:
        A coroutine function that refreshes the card (the page calls it on its timer).
    """
    actor = auth.user.name
    with ui.card().classes("w-full gap-2"):
        with ui.row().classes("w-full items-center justify-between"):
            ui.label("AI session").classes("text-h6")
            badge = ui.badge("stopped", color="grey")
        status = ui.label().classes("text-body1")
        chat_link = ui.link("Open the chat", svc.chat_url(), new_tab=True).classes("text-body1")
        chat_link.set_visibility(False)
        log_view = ui.code("").classes("w-full text-xs")
        log_view.set_visibility(False)
        stop_btn = ui.button("Stop the session", icon="stop", color="negative").props("no-caps")

        form = ui.column().classes("w-full gap-2")
        with form:
            ui.label(
                "Start a downloaded model. Everyone can then use it, and it keeps running until it "
                "is stopped. One model runs at a time."
            ).classes("text-caption text-grey-7")
            engine_label = ui.label().classes("text-caption text-grey-7")
            with ui.row().classes("items-end gap-4 w-full"):
                model_in = ui.select([], label="Model").classes("min-w-[20rem]")
                gpu_in = ui.select({}, label="GPU").classes("min-w-[16rem]")
                context_in = ui.number(
                    "Tokens per session", value=SUGGESTED_CONTEXT, min=256, step=1024
                ).classes("w-40")
                users_in = ui.number(
                    "Sessions at the same time",
                    value=svc.ai_users(),
                    min=MIN_USERS,
                    max=MAX_USERS,
                    step=1,
                    precision=0,
                ).classes("w-44")
            ui.label(
                "How many requests the model answers at the same time. More requests are "
                "accepted, but they wait in a queue. Fewer is better: each answer comes faster, "
                "and the model needs less GPU memory. Set it to the number of people who use the "
                "model at the same time. With llama.cpp, each session has its own tokens: the "
                "GPU memory for the tokens is multiplied by the sessions."
            ).classes("text-caption text-grey-7")
            with ui.column().classes("gap-0"):
                mtp_in = ui.switch("Drafting (MTP)", value=svc.ai_mtp())
                ui.label(
                    "The model guesses some tokens before it calculates them. The answers can come "
                    "faster, or slower: it depends on the server and on the number of sessions. "
                    f"llama.cpp needs about {LLAMACPP_MTP_BYTES / GIB:.0f} GB more GPU memory for "
                    "it. Autotune can test it."
                ).classes("text-caption text-grey-7")
                mtp_note = ui.label(NO_DRAFTING).classes("text-caption text-grey-7")
                show_drafting(mtp_in, mtp_note, False, "")
            with ui.row().classes("items-center gap-2 w-full") as share_row:
                ui.label("GPU memory for the model:")
                share_in = ui.slider(min=0.1, max=0.95, step=0.05, value=0.9).classes("w-64")
                share_label = ui.label()
            estimate_label = ui.label().classes("text-body2")
            start_btn = ui.button("Start", icon="play_arrow").props("no-caps")

        with ui.expansion("Use the model from code (OpenAI API)", icon="code").classes("w-full"):
            ui.label(
                "Programs talk to the model with the OpenAI API (for example the openai Python "
                "package). Inside the server, only Open WebUI and OrbitalWindow reach it. Switch "
                "this on to reach it from other computers, such as a desktop or a laptop. This key "
                "is for this address only; users get their own key for the chat's address on the "
                "dashboard (AI model → Use the model from your own code)."
            ).classes("text-caption text-grey-7")
            public_in = ui.switch("Reachable from other computers", value=svc.ai_api_public())
            api_url = ui.label().classes("font-mono")
            key_in = ui.input("API key", password=True, password_toggle_button=True).props(
                "readonly dense outlined"
            )
            key_in.classes("min-w-[28rem]")
            new_key_btn = ui.button("New key", icon="autorenew").props("no-caps flat")
            ui.label("Changes to these settings apply when the session is next started.").classes(
                "text-caption text-grey-7"
            )
            example = ui.code("", language="python").classes("w-full text-xs")

    gpu_total: dict[int, float] = {}
    # The benchmark's settings that the form still has to take over.
    to_fill = [loaded] if loaded else []

    def show_api(state: SessionState) -> None:
        """Show the API address, key and a Python example.

        Args:
            state: The session state (its model goes into the example).
        """
        url = svc.ai_api_url()
        api_url.set_text(url if svc.ai_api_public() else f"{url} (switched off)")
        key_in.set_value(svc.ai_api_key())
        model = state.repo or "<model>"
        limit = (
            f"# Context window: {state.context:,} tokens (question and answer together).\n"
            if state.context
            else ""
        )
        example.set_content(
            "from openai import OpenAI\n\n"
            f'client = OpenAI(base_url="{url}", api_key="<API key>")\n'
            "reply = client.chat.completions.create(\n"
            f'    model="{model}",\n'
            '    messages=[{"role": "user", "content": "Hello!"}],\n'
            ")\nprint(reply.choices[0].message.content)\n"
            f"{limit}"
            "# Self-signed certificate? Pass http_client=httpx.Client(verify=False)."
        )

    async def update_estimate(suggest: bool = False) -> None:
        """Pre-fill the context and GPU share for the chosen model and show its estimate.

        Args:
            suggest: Suggest a context for the model instead of using the one entered.
        """
        if not model_in.value:
            estimate_label.set_text("")
            show_drafting(mtp_in, mtp_note, False, "")
            return
        context = None if suggest or not context_in.value else int(context_in.value)
        wanted = None
        if suggest and to_fill and to_fill[0].repo == model_in.value:
            wanted = to_fill.pop()
            context = wanted.context
        try:
            defaults = await run.io_bound(svc.session_defaults, model_in.value, context)
        except ValidationError as exc:
            estimate_label.set_text(str(exc))
            return
        if defaults["max_context"]:
            context_in.max = defaults["max_context"]  # a number: props() would store a string
        context_in.set_value(defaults["context"])
        share_in.set_value((wanted and wanted.gpu_share) or defaults["gpu_share"])
        estimate = defaults["estimate"]
        show_drafting(mtp_in, mtp_note, defaults["can_draft"], model_in.value)
        text = (
            f"Needs about {estimate.total / GIB:.1f} GB for a {estimate.context:,}-token context. "
            f"{defaults['verdict'].text}"
        )
        if defaults["short_for_coding"]:
            text += f" {SHORT_FOR_CODING}"
        estimate_label.set_text(text)

    def show_share() -> None:
        """Show the GPU share as a percentage and in GB of the chosen GPU."""
        total = gpu_total.get(gpu_in.value)
        amount = f" ({share_in.value * total / GIB:.1f} GB)" if total else ""
        share_label.set_text(f"{share_in.value:.0%}{amount}")

    async def refresh() -> None:
        """Reload the session state, its log, the model and GPU choices."""
        result = await run.io_bound(svc.ai_session)
        if result is None:  # None: the page closed or the app is stopping
            return
        state, log_text = result
        badge.set_text(state.status)
        badge.props(f"color={STATUS_COLORS.get(state.status, 'grey')}")
        if state.status in ("starting", "running"):
            started = local_time(state.started_at)
            share = f"{state.gpu_share:.0%} of the GPU · " if state.gpu_share else ""
            share += "drafting (MTP) · " if state.mtp else ""
            status.set_text(
                f"{state.repo} on GPU {state.gpu_index} · {state.context:,} tokens · "
                f"{share}started by {state.started_by} {started}"
                + (LOADING if state.status == "starting" else "")
            )
        elif state.status == "failed":
            status.set_text(f"{state.repo} failed to run. The end of its log:")
        else:
            status.set_text("No model is running.")
        shown_log = log_text if state.status == "starting" else state.error
        log_view.set_content(shown_log)
        log_view.set_visibility(bool(shown_log))
        active = state.status in ("starting", "running")
        chat_link.set_visibility(state.status == "running" and await run.io_bound(svc.chat_ready))
        stop_btn.set_visibility(active)
        form.set_visibility(not active)
        if not active:
            result = await run.io_bound(svc.model_library)
            if result is None:  # None: the page closed or the app is stopping
                return
            library = result[0]
            engine = await run.io_bound(svc.ai_engine)
            uses_file = engine in FILE_ENGINES
            engine_label.set_text(
                {
                    "vllm": "AI engine: vLLM (safetensors models).",
                    "llamacpp": "AI engine: llama.cpp (GGUF models; its GPU memory follows the "
                    "context).",
                    "magnitude": "AI engine: Magnitude (GGUF models; the context is rounded down "
                    "to a size that Magnitude has, and the first start of a model takes some "
                    "minutes more).",
                    "basalt": "AI engine: Basalt (.basalt models, RTX 50 series). The first start "
                    "builds its image, which can take 30 minutes.",
                    "radiance": "AI engine: Radiance (.rad models, AMD Radeon GPUs).",
                }[engine]
            )
            share_row.set_visibility(not uses_file)
            options = [
                model.repo
                for model in library
                if (model.file_for(engine) is not None if uses_file else model.has_safetensors)
            ]
            fill = to_fill[0] if to_fill and to_fill[0].repo in options else None
            if options != model_in.options:
                keep = model_in.value if model_in.value in options else None
                model_in.set_options(options, value=keep)
            gpus = await run.io_bound(svc.gpus.stats)
            gpu_total.clear()
            gpu_total.update({gpu.index: float(gpu.mem_total) for gpu in gpus})
            gpu_options = {
                gpu.index: f"{gpu.index}: {gpu.name} ({(gpu.mem_total - gpu.mem_used) / GIB:.1f} "
                f"of {gpu.mem_total / GIB:.1f} GB free)"
                for gpu in gpus
            }
            chosen = gpu_in.value if gpu_in.value in gpu_options else next(iter(gpu_options), None)
            if fill is not None and fill.gpu_index in gpu_options:
                chosen = fill.gpu_index
            gpu_in.set_options(gpu_options, value=chosen)
            if fill is not None:
                model_in.set_value(fill.repo)  # its change handler fills in the other values
            show_share()
        show_api(state)

    async def act(fn: Callable[..., Any], *args: Any, done: str) -> None:
        """Run a service call as this user, show the outcome, then refresh.

        Args:
            fn: Service function called as ``fn(actor, *args)``.
            *args: Further arguments.
            done: Message on success.
        """
        try:
            await run.io_bound(fn, actor, *args)
        except ValidationError as exc:
            ui.notify(str(exc), type="negative", multi_line=True)
        else:
            ui.notify(done, type="positive")
        await refresh()

    async def on_users() -> None:
        """Save the "sessions at the same time" setting and update the estimate."""
        try:
            users = await run.io_bound(svc.set_ai_users, actor, users_in.value)
        except ValidationError as exc:
            ui.notify(str(exc), type="warning")
            users_in.set_value(svc.ai_users())
            return
        users_in.set_value(users)
        await update_estimate()

    async def on_mtp(event) -> None:
        """Save the "drafting" setting and update the estimate.

        Args:
            event: The switch's value-change event.
        """
        await run.io_bound(svc.set_ai_mtp, actor, bool(event.value))
        await update_estimate()

    async def on_start() -> None:
        """Start the session, asking first when the estimate says it may not fit."""
        if not model_in.value:
            ui.notify("Choose a model first.", type="warning")
            return
        try:  # the field's value, even if it still has the focus
            await run.io_bound(svc.set_ai_users, actor, users_in.value)
        except ValidationError as exc:
            ui.notify(str(exc), type="warning")
            return
        defaults = await run.io_bound(
            svc.session_defaults, model_in.value, int(context_in.value or SUGGESTED_CONTEXT)
        )
        if defaults["verdict"].level in ("busy", "host", "tight", "too-big"):
            with ui.dialog() as dialog, ui.card():
                ui.label("Start anyway?").classes("text-h6")
                ui.label(defaults["verdict"].text)
                ui.label("If it doesn't fit, the session fails and shows why.").classes(
                    "text-grey-8"
                )
                with ui.row():
                    ui.button("Start", on_click=lambda: dialog.submit(True)).props("no-caps")
                    ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("no-caps flat")
            if not await dialog:
                return
        await act(
            svc.start_ai_session,
            model_in.value,
            gpu_in.value,
            context_in.value,
            share_in.value,
            done="Starting. Loading a model takes a few minutes.",
        )

    async def on_stop() -> None:
        """Ask for confirmation, then stop the session."""
        with ui.dialog() as dialog, ui.card():
            ui.label("Stop the AI session?").classes("text-h6")
            ui.label("Everyone using the model loses it until it is started again.")
            with ui.row():
                ui.button("Stop", color="negative", on_click=lambda: dialog.submit(True)).props(
                    "no-caps"
                )
                ui.button("Cancel", on_click=lambda: dialog.submit(False)).props("no-caps flat")
        if await dialog:
            await act(svc.stop_ai_session, done="Stopped. The GPU memory is free again.")

    async def on_public(event) -> None:
        """Save the "reachable from other computers" switch.

        Args:
            event: The switch's value-change event.
        """
        await act(svc.set_ai_api_public, bool(event.value), done="Saved.")

    async def on_new_key() -> None:
        """Replace the API key."""
        await act(svc.new_ai_api_key, done="New key made. It applies at the next start.")

    model_in.on_value_change(guarded(auth, lambda: update_estimate(suggest=True)))
    context_in.on("blur", guarded(auth, lambda: update_estimate()))
    users_in.on("blur", guarded(auth, on_users))
    mtp_in.on_value_change(guarded(auth, on_mtp))
    share_in.on_value_change(lambda _: show_share())
    gpu_in.on_value_change(lambda _: show_share())
    start_btn.on_click(guarded(auth, on_start))
    stop_btn.on_click(guarded(auth, on_stop))
    public_in.on_value_change(guarded(auth, on_public))
    new_key_btn.on_click(guarded(auth, on_new_key))
    return refresh
