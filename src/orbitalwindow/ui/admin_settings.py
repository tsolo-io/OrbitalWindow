# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Admin: settings. Defaults for new users, scratch retention, host name, GPU, AI engine, logo."""

from fastapi import Request
from fastapi.responses import RedirectResponse
from nicegui import run, ui
from nicegui.events import UploadEventArguments

from ..appearance import NAME_MAX, SLOTS
from ..brand.brand_ui import APP_NAME
from ..users import ValidationError
from .common import PageAuth, authenticate, frame, guarded, service

GPU_OPTIONS = {
    "nvidia": "NVIDIA",
    "amd": "AMD",
    "intel": "Intel",
    "none": "None (no GPU, for testing only)",
}
ENGINE_OPTIONS = {
    "vllm": "vLLM",
    "llamacpp": "llama.cpp",
    "magnitude": "Magnitude",
    "basalt": "Basalt (NVIDIA RTX 50 series only)",
    "radiance": "Radiance (AMD Radeon RX 7000 series or later only)",
}
AMD_BACKEND_OPTIONS = {"rocm": "ROCm", "vulkan": "Vulkan"}
SLOT_HINTS = {
    "logo-light": "Shown in place of the Tsolo logo at the top of each page.",
    "logo-dark": "Optional. Without it, the dark mode shows the same logo.",
    "favicon": "The small picture in the browser tab. Use a square picture.",
}


def _picture(auth: PageAuth, slot: str) -> None:
    """One picture of the appearance card: what it is now, an upload, and the way back.

    Args:
        auth: Session of the page.
        slot: A key of ``SLOTS``.
    """
    appearance = service().appearance
    rules = SLOTS[slot]

    @ui.refreshable
    def current() -> None:
        """The present picture and the button that removes it."""
        url = appearance.url(slot)
        with ui.row().classes("items-center gap-4"):
            if not url:
                ui.label("Now: the default").classes("text-caption text-grey-7")
                return
            picture = ui.element("img").style("max-height: 2.5rem; max-width: 12rem")
            picture.props["src"] = url
            picture.props["alt"] = rules.label
            ui.button("Use the default", icon="undo", on_click=guarded(auth, reset)).props(
                "flat no-caps dense"
            )

    async def reset() -> None:
        """Go back to the picture of the brand."""
        await run.io_bound(appearance.reset_file, auth.user.name, slot)
        current.refresh()
        ui.notify(f"{rules.label}: the default is used.", type="positive")

    async def uploaded(event: UploadEventArguments) -> None:
        """Save an uploaded picture and show it.

        Args:
            event: The upload.
        """
        upload.reset()
        try:
            # The limit of the upload box works only in the browser, so check before the read.
            appearance.check_size(slot, event.file.size())
            data = await event.file.read()
            await run.io_bound(appearance.set_file, auth.user.name, slot, data)
        except ValidationError as exc:
            ui.notify(str(exc), type="negative")
            return
        current.refresh()
        ui.notify(f"{rules.label} saved.", type="positive")

    limits = f"{', '.join(rules.types).upper()}, not larger than {rules.size}"
    # The upload box of Quasar is large, so it is hidden and a button opens its file dialog.
    upload = (
        ui.upload(
            max_file_size=rules.max_bytes,
            auto_upload=True,
            on_upload=guarded(auth, uploaded),
            on_rejected=lambda: ui.notify(
                f"This file cannot be used. Use {limits}.", type="negative"
            ),
        )
        .props(f'accept="{",".join(f".{kind}" for kind in rules.types)}"')
        .classes("hidden")
    )
    ui.label(rules.label).classes("text-subtitle2")
    with ui.row().classes("items-center gap-4"):
        # In the browser, not on the server: a browser opens the dialog only for a click.
        ui.button("Choose a file", icon="upload").props("outline no-caps dense").classes("px-2").on(
            "click", js_handler=f"() => getHtmlElement({upload.id}).querySelector('input').click()"
        )
        current()
    ui.label(f"{SLOT_HINTS[slot]} {limits}.").classes("text-caption text-grey-7")


def _appearance_card(auth: PageAuth) -> None:
    """The card to replace the header text, the logo and the favicon (#132).

    Each change is saved immediately, so the card has its own buttons.

    Args:
        auth: Session of the page.
    """
    appearance = service().appearance
    with ui.card().classes("w-full"):
        ui.label("Appearance").classes("text-h6")
        ui.label(
            "Show the name and the logo of your organisation at the top of each page, also on the "
            "login page. A change is saved immediately. Reload a page to see it. The bottom of "
            f"each page always shows {APP_NAME} and its version."
        ).classes("text-caption text-grey-7")
        with ui.row().classes("w-full items-center"):
            text = ui.input(
                "Text in the menu bar", value=appearance.name(), placeholder=APP_NAME
            ).props(f"maxlength={NAME_MAX} stack-label")

            async def save_name() -> None:
                """Save the text in the menu bar."""
                try:
                    await run.io_bound(appearance.set_name, auth.user.name, text.value or "")
                except ValidationError as exc:
                    ui.notify(str(exc), type="negative")
                    return
                text.value = appearance.name()
                ui.notify("Text saved.", type="positive")

            async def reset_name() -> None:
                """Go back to the name of the app."""
                text.value = ""
                await save_name()

            ui.button("Save text", icon="save", on_click=guarded(auth, save_name)).props("no-caps")
            ui.button("Use the default", icon="undo", on_click=guarded(auth, reset_name)).props(
                "flat no-caps"
            )
        for slot in SLOTS:
            _picture(auth, slot)


@ui.page("/admin/settings")
def admin_settings(request: Request) -> RedirectResponse | None:
    """Render the admin settings page.

    Args:
        request: The incoming page request.

    Returns:
        A redirect if not logged in as an admin, else None (the page is rendered).
    """
    auth = authenticate(request, admin=True)
    if isinstance(auth, RedirectResponse):
        return auth
    svc = service()
    current = svc.get_settings()
    with frame(auth, "Settings"):
        with ui.column().classes("w-full brand-content--narrow p-4 gap-4"):
            ui.label("Settings").classes("text-h5")
            with ui.card().classes("w-full"):
                ui.label("Defaults for new users").classes("text-h6")
                ui.label("Leave CPU or RAM empty for unlimited. Existing users keep their limits.")\
                    .classes("text-caption text-grey-7")  # fmt: skip
                with ui.row().classes("w-full"):
                    cpus = ui.input("CPUs", value=current.get("default_cpus", ""))
                    mem = ui.input("RAM (GB)", value=current.get("default_mem_gb", ""))
                    quota = ui.input("Disk quota (GB)", value=current.get("default_quota_gb", ""))
            with ui.card().classes("w-full"):
                ui.label("Server").classes("text-h6")
                host = ui.input("Host name users connect to", value=current.get("hostname", ""))
                ui.label(
                    "Shown on the dashboard, for example in \\\\host\\user for Windows Explorer."
                ).classes("text-caption text-grey-7")
                gpu = ui.select(GPU_OPTIONS, label="GPU", value=current.get("gpu_vendor", "nvidia"))
                ui.label(
                    "Applies to desktops started after the change. A change rebuilds every desktop "
                    "image (Intel images get Intel's GPU computing packages)."
                ).classes("text-caption text-grey-7")
            with ui.card().classes("w-full"):
                ui.label("AI").classes("text-h6")
                engine = ui.select(
                    ENGINE_OPTIONS, label="AI engine", value=current.get("ai_engine", "vllm")
                )
                ui.label(
                    "The program that runs the AI session. vLLM loads safetensors models and "
                    "serves "
                    "many people fast on NVIDIA GPUs. llama.cpp loads GGUF models (compressed, so "
                    "larger models fit) and runs on NVIDIA, Intel and AMD GPUs. Magnitude also "
                    "loads GGUF models. It is made for models that are larger than the GPU memory, "
                    "and reads long prompts faster there. It runs on NVIDIA and AMD GPUs, and it "
                    "has no code completion for editors. Basalt is fast on NVIDIA Blackwell GPUs "
                    "(RTX 50 series), also for models that are larger than the GPU memory. "
                    "It loads only .basalt models. Radiance is made for AMD Radeon GPUs (RX 7000 "
                    "series or later, Radeon AI PRO). It loads only .rad models."
                ).classes("text-caption text-grey-7")
                ui.label(
                    "vLLM does not work on Intel GPUs: on an Arc A770 a longer chat hangs the GPU. "
                    "Use llama.cpp on Intel."
                ).classes("text-caption text-orange-9")
                ui.label(
                    "Applies when the AI session is next started. Each engine needs its own model "
                    "format: download a GGUF version of a model for llama.cpp or Magnitude."
                ).classes("text-caption text-grey-7")
                amd_backend = ui.select(
                    AMD_BACKEND_OPTIONS,
                    label="llama.cpp on AMD GPUs",
                    value=current.get("amd_backend", "rocm"),
                )
                ui.label(
                    "How llama.cpp uses an AMD GPU: ROCm or Vulkan. Tests by others found Vulkan "
                    "faster for writing on some GPUs. Applies when the AI session is next started."
                ).classes("text-caption text-grey-7")
            with ui.card().classes("w-full"):
                ui.label("Shared scratch folder").classes("text-h6")
                scratch = ui.input(
                    "Delete files untouched for (days)",
                    value=current.get("scratch_retention_days", ""),
                )

            async def save() -> None:
                """Save all settings from the form and report the outcome."""
                values = {
                    "default_cpus": cpus.value,
                    "default_mem_gb": mem.value,
                    "default_quota_gb": quota.value,
                    "hostname": host.value,
                    "gpu_vendor": gpu.value,
                    "ai_engine": engine.value,
                    "amd_backend": amd_backend.value,
                    "scratch_retention_days": scratch.value,
                }
                try:
                    await run.io_bound(svc.update_settings, auth.user.name, values)
                except ValidationError as exc:
                    ui.notify(str(exc), type="negative")
                    return
                ui.notify("Settings saved.", type="positive")

            ui.button("Save settings", icon="save", on_click=guarded(auth, save)).props("no-caps")
            _appearance_card(auth)
        return None
