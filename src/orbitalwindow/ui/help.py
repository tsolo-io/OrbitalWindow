# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Built-in user guide at /help, with the user's host, name, paths and SSH command filled in."""

from fastapi import Request
from fastapi.responses import RedirectResponse
from nicegui import ui

from ..help import list_pages, render
from .common import authenticate, frame, service


@ui.page("/help")
@ui.page("/help/{slug}")
def help_page(request: Request, slug: str = "") -> RedirectResponse | None:
    """Render a user guide page with a list of all pages on the side.

    Args:
        request: The incoming page request.
        slug: Slug of the page to show; the first page if empty or unknown.

    Returns:
        A redirect to the login page if not logged in, else None (the page is rendered).
    """
    auth = authenticate(request)
    if isinstance(auth, RedirectResponse):
        return auth
    svc = service()
    pages = list_pages(svc.settings.help_dir)
    if not pages:
        with frame(auth, "Help"):
            ui.label("The user guide is not installed.").classes("p-4")
            return None
    page = next((p for p in pages if p.slug == slug), pages[0])
    host = svc.public_hostname()
    name = auth.user.name
    groups = [g["name"] for g in svc.groups_of(auth.user.id)]
    values = {
        "host": host,
        "user": name,
        "samba_path": f"\\\\{host}\\{name}",
        "ssh_cmd": svc.ssh_command(name),
        "groups": ", ".join(f"**{g}**" for g in groups) if groups else "none yet",
    }
    # The AI examples show the running model; without one, what to put there.
    state = svc.ai.state()
    running = state.status == "running"
    values |= {
        "api_url": svc.api_url(),
        "model": state.repo if running else "<the model name on the dashboard>",
        "context": str(state.context) if running and state.context else "32768",
    }
    with frame(auth, page.title):
        with ui.row().classes("w-full p-4 no-wrap items-start gap-6"):
            with ui.column().classes("w-56 shrink-0 gap-1"):
                ui.label("User guide").classes("text-subtitle1 font-medium")
                for entry in pages:
                    link = ui.link(entry.title, f"/help/{entry.slug}").classes("no-underline")
                    if entry is page:
                        link.classes("font-bold")
            # Text lines across a wide screen are hard to read: the narrow brand width, next to
            # the menu (not in the centre).
            with ui.card().classes("grow brand-content--narrow").style("margin-left: 0"):
                ui.markdown(render(page, values)).classes("w-full")
        return None
