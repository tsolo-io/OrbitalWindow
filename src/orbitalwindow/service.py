# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The application core: one object holding the DB, Docker and helpers, and every user action.

Every state-changing action is recorded in ``audit``. UI and HTTP handlers call these methods
and never touch Docker or the DB directly.
"""

import contextlib
import logging
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import docker
import psycopg

from . import aisession, basalt, disk, fim, magnitude, radiance, usage, userenv
from . import autotune as autotune_mod
from . import fit as fit_mod
from . import gguf as gguf_mod
from . import groups as groups_mod
from . import models as models_mod
from . import mtp as mtp_mod
from . import ssh as ssh_mod
from . import terminal as terminal_mod
from . import users as users_mod
from .aisession import (
    AMD_BACKENDS,
    DEFAULT_USERS,
    FILE_ENGINES,
    LLAMACPP_BACKENDS,
    LLAMACPP_MOE_CACHE_MIB,
    MAX_USERS,
    MIN_CONTEXT,
    MIN_USERS,
    XE_HPG_KV_BYTES,
    AiSessions,
    SessionChoice,
    SessionRequest,
    SessionState,
    engine_image,
    is_xe_hpg,
    reasoning_parser,
    tool_parser,
)
from .appearance import Appearance
from .auth import LoginRateLimiter, Sessions, generate_password, load_or_create_secret
from .auth import authenticate as auth_authenticate
from .autotune_ops import AutotuneOps
from .autotune_runner import Autotuner
from .backups import Backups
from .benchmarks import ACTIVE as BENCH_ACTIVE
from .benchmarks import CONTEXT as BENCH_CONTEXT
from .benchmarks import SUITES, Benchmarker, BenchmarkSettings
from .builds import TAG_RE, Builder, desktop_image_ref, terminal_image_ref
from .catalog import Catalog
from .chat import Chat
from .codeserver import CodeServers, CodeState, code_path
from .config import Settings
from .db import Database, open_database
from .desktops import (
    DesktopError,
    Desktops,
    DesktopState,
    GpuVendor,
    SshAccess,
    container_name,
    desktop_shell,
)
from .disk import HostSpace
from .disk import Usage as DiskUsage
from .dockerstate import LOST_CONTACT, lost_contact
from .downloads import Downloader
from .files import FileManagers, files_container_name
from .fim import FimSupport
from .gateway import Gateway, GatewayError, new_key, session_model
from .gguf import GgufModel
from .hostops import HostOps
from .hoststats import NodeExporter, NodeExporterError
from .metrics import ContainerMetrics, GpuMetrics, GpuStat, Usage
from .models import HubClient, LocalModel, ModelLibrary, RepoInfo, Space
from .reconcile import reconcile
from .samba import Samba, SambaError
from .software import Software
from .suggestions import LlmFit, Suggestion, SuggestionError
from .terminal import SessionStart, Terminal
from .users import ValidationError, validate_password

log = logging.getLogger(__name__)

DEFAULT_SETTINGS = {
    "default_cpus": "",
    "default_mem_gb": "",
    "default_quota_gb": "50",
    "scratch_retention_days": "30",
}
GPU_VENDORS = tuple(v.value for v in GpuVendor)
AI_ENGINES = ("vllm", "llamacpp", "magnitude", "basalt", "radiance")
ENGINE_NAMES = {
    "vllm": "vLLM",
    "llamacpp": "llama.cpp",
    "magnitude": "Magnitude",
    "basalt": "Basalt",
    "radiance": "Radiance",
}
HOST_FREE_SECONDS = 10  # how long the host memory reading of the fit check is kept
# GPU vendors each AI engine runs on. vLLM's Intel image hangs Arc A-series GPUs on long
# contexts (ADR 0038), so Intel hosts should use llama.cpp; it is allowed for newer Intel GPUs.
ENGINE_VENDORS = {
    "vllm": ("nvidia", "intel"),
    "llamacpp": ("nvidia", "intel", "amd"),
    "magnitude": ("nvidia", "amd"),
    "basalt": ("nvidia",),  # and only Blackwell: see start_ai_session
    "radiance": ("amd",),  # and only RDNA 3 or later: see start_ai_session
}
# A benchmark with its run time, and the first autotune run that has it ("Use these settings"
# copies the step to a new run).
BENCHMARK_SQL = (
    "SELECT b.*, "
    "extract(epoch FROM coalesce(b.finished_at, localtimestamp) - b.started_at) AS seconds, "
    "(SELECT min(s.run_id) FROM autotune_steps s JOIN autotune_runs r ON r.id = s.run_id "
    "WHERE s.benchmark_id = b.id AND r.benchmark_id IS NULL) AS autotune_run "
    "FROM benchmarks b"
)


def _pack_estimate(
    size: int, pack: basalt.Pack | None, context: int, users: int
) -> fit_mod.Estimate:
    """Estimate the GPU memory of a session with Basalt or Radiance.

    Their memory follows the context as llama.cpp's does, so its overhead and share are used.

    Args:
        size: Bytes of the file.
        pack: Its facts, or None when they could not be read.
        context: Tokens per session.
        users: Requests at the same time.

    Returns:
        The estimate; without the facts, the size of the file only.
    """
    return fit_mod.estimate(
        pack.weights if pack else size,
        None,
        context,
        pack.shape if pack else None,
        "llamacpp",
        pack.experts if pack else 0,
        pack.lazy if pack else 0,
        contexts=users,
    )


@dataclass
class Result:
    """Outcome of an action: problems that didn't stop it are listed in ``warnings``."""

    warnings: list[str] = field(default_factory=list)
    password: str | None = None  # a generated password, to show once


class Service:
    def __init__(
        self,
        settings: Settings,
        client: docker.DockerClient,
        db: Database | None = None,
        prepare_layout: bool = True,
    ) -> None:
        """Wire up the database, Docker helpers and background workers.

        Args:
            settings: Application settings.
            client: Docker client used for every container and image operation.
            db: Database to use; OrbitalWindow's database on the server when None.
            prepare_layout: Create the host folder layout under the root before anything else.
        """
        self.settings = settings
        self.client = client
        self.hostops = HostOps(client, str(settings.root))
        if prepare_layout:
            self.hostops.prepare_layout(os.getuid())
        self.db = db or open_database(settings)
        self.sessions = Sessions(
            self.db, load_or_create_secret(settings.secret_path), settings.session_hours * 3600
        )
        self.limiter = LoginRateLimiter(settings.login_max_failures, settings.login_window_seconds)
        self._login_slots = threading.BoundedSemaphore(4)
        self.desktops = Desktops(client, self.db, settings)
        self.files = FileManagers(client, settings)
        self.code = CodeServers(client, settings)
        self.samba = Samba(client, settings.samba_container, settings.samba_state_dir)
        self.software = Software(self.db, settings.addons_dir)
        self.builder = Builder(
            client, self.db, self.software, settings.image_context, settings.webtop_repo
        )
        self.builder.on_base_ready = self._rebuild_users_of
        self.metrics = ContainerMetrics(settings.cadvisor_url)
        self.catalog = Catalog()
        self.gpus = GpuMetrics(
            settings.gpu_stats_url, vendor=lambda: self.desktops.gpu_vendor().value
        )
        self.node_exporter = NodeExporter(settings.node_exporter_url)
        self._host_free: tuple[float, float | None] = (-HOST_FREE_SECONDS - 1, None)
        self.models = ModelLibrary(settings.models_dir)
        self.hub = HubClient()
        self.llmfit = LlmFit(client, settings.llmfit_image)
        self.ai = AiSessions(client, self.db, settings)
        self.chat = Chat(client, settings)
        self.gateway = Gateway(client, settings)
        # repo -> ((file, mtime), FimSupport): reading a vocabulary takes a moment
        self._fim_cache: dict[str, tuple[tuple[str, int], FimSupport]] = {}
        self.benchmarks = Benchmarker(
            client,
            self.db,
            settings.state_dir / "benchmarks",
            os.getuid(),
            session=lambda: self.ai.state(),
            start_session=self._start_session_for_benchmark,
            api_key=self.ai_api_key,
            memory=self.ai_session_memory,
        )
        self.downloads = Downloader(client, self.db, self.models, os.getuid(), self.hf_token)
        self.autotune = Autotuner(self.db, AutotuneOps(self, client))
        self.backups = Backups(client, settings, self.db)
        self.appearance = Appearance(self.db, settings.state_dir)
        self._reconcile_stop = threading.Event()
        self.docker_lost_contact = False  # found by the reconcile loop (#133)

    # --- startup -----------------------------------------------------------------------------

    def bootstrap(self) -> None:
        """Prepare a fresh or restarted installation.

        Stores default settings that are missing, rewrites the scratch README, starts the builder,
        adds the default desktop and the first admin when there are none yet, and syncs Samba.
        Problems are logged rather than raised.
        """
        for key, value in DEFAULT_SETTINGS.items():
            if self.db.get_setting(key) is None:
                self.db.set_setting(key, value)
        if self.db.get_setting("gpu_vendor") is None:
            self.db.set_setting("gpu_vendor", os.environ.get("OW_GPU_VENDOR", GpuVendor.NVIDIA))
        if self.db.get_setting("ai_engine") is None:
            engine = os.environ.get("OW_AI_ENGINE", "vllm")
            self.db.set_setting("ai_engine", engine if engine in AI_ENGINES else "vllm")
        if self.db.get_setting("hostname") is None:
            self.db.set_setting("hostname", self.settings.hostname)
        # The layout was prepared before the DB was open; write the scratch README with the
        # configured retention now.
        try:
            days = int(self.db.get_setting("scratch_retention_days") or 30)
            self.hostops.prepare_layout(os.getuid(), days)
        except docker.errors.DockerException as exc:
            log.warning("could not update the scratch README: %s", exc)
        self.builder.start()
        self.downloads.start()
        self.benchmarks.start()
        self.autotune.start()
        self.backups.start()
        # The gateway image may need pulling: don't hold up the start.
        threading.Thread(target=self.sync_gateway, name="ow-gateway", daemon=True).start()
        if not self.db.scalar("SELECT count(*) FROM images"):
            try:
                self.add_image("system", self.settings.default_desktop)
            except ValidationError as exc:
                log.error("default desktop %r: %s", self.settings.default_desktop, exc)
        if not self.db.scalar("SELECT count(*) FROM users"):
            self._create_first_admin()
        try:
            self.samba.sync(self.db)
        except (SambaError, docker.errors.DockerException) as exc:
            log.warning("Samba sync at startup failed: %s", exc)

    def _create_first_admin(self) -> None:
        """Create the first administrator from ``CONTROL_ADMIN_PASSWORD``.

        Logs a warning and does nothing when no password is configured.
        """
        secret = self.settings.admin_password
        if secret is None or not secret.get_secret_value():
            log.warning("No users yet and CONTROL_ADMIN_PASSWORD is not set: nobody can log in.")
            return
        result = self.create_user(
            actor="system",
            name=self.settings.admin_name,
            display_name="Administrator",
            password=secret.get_secret_value(),
            is_admin=True,
            allow_reserved=True,
        )
        for warning in result.warnings:
            log.warning("first admin: %s", warning)
        log.info("Created the first admin %r from CONTROL_ADMIN_PASSWORD", self.settings.admin_name)

    def start_reconcile(self) -> None:
        """Start the reconcile loop in a daemon thread."""
        threading.Thread(target=self._reconcile_loop, name="ow-reconcile", daemon=True).start()

    def stop(self) -> None:
        """Stop the reconcile loop, the image builder and the download worker."""
        self._reconcile_stop.set()
        self.builder.stop()
        self.downloads.stop()
        self.benchmarks.stop()
        self.autotune.stop()
        self.backups.stop()

    def _reconcile_loop(self) -> None:
        """Run ``reconcile`` every ``reconcile_seconds`` until ``stop`` is called.

        Errors are logged and the loop carries on.
        """
        while True:
            try:
                self.check_docker_contact()
                reconcile(self)
            except Exception:
                log.exception("reconcile failed")
            if self._reconcile_stop.wait(self.settings.reconcile_seconds):
                return

    def check_docker_contact(self) -> None:
        """Check that Docker still reaches the running containers; the status page shows it."""
        lost = lost_contact(self.client, self.settings.service_container)
        if lost and not self.docker_lost_contact:
            log.error(LOST_CONTACT)
        self.docker_lost_contact = lost

    # --- login -------------------------------------------------------------------------------

    def login(self, name: str, password: str, client_ip: str) -> str | None:
        """Return a session token, or None.

        Failed and successful attempts are audited and counted by the rate limiter.

        Args:
            name: Login name as typed.
            password: Password as typed.
            client_ip: Address of the client, used for rate limiting and the audit log.

        Returns:
            A session token, or None when the name or password is wrong.

        Raises:
            PermissionError: When the IP or user is rate limited.
        """
        keys = (f"ip:{client_ip}", f"user:{name.strip().lower()}")
        if self.limiter.blocked(*keys):
            raise PermissionError("Too many failed attempts. Please wait a few minutes.")
        # argon2 needs 64 MB per check; cap how many run at once so a login flood can't exhaust RAM.
        with self._login_slots:
            row = auth_authenticate(self.db, name, password)
        if row is None:
            self.limiter.failure(*keys)
            self.db.audit(name.strip().lower()[:64] or "?", "login.failed", detail=client_ip)
            return None
        self.limiter.success(*keys)
        self.db.audit(row["name"], "login", detail=client_ip)
        return self.sessions.issue(row["id"], row["session_ver"])

    def logout(self, user_id: int) -> None:
        """End all sessions of a user by bumping their session version.

        Args:
            user_id: Id of the user logging out.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        self.db.execute("UPDATE users SET session_ver = session_ver + 1 WHERE id = ?", [user_id])
        self.db.audit(user["name"], "logout", user["name"])

    # --- accounts ----------------------------------------------------------------------------

    def _defaults(self) -> dict[str, float | None]:
        """Return the default limits for new users from the settings.

        Returns:
            ``cpus``, ``mem_gb`` and ``quota_gb``; None means unlimited/none.
        """
        return {
            "cpus": users_mod.parse_limit(self.db.get_setting("default_cpus")),
            "mem_gb": users_mod.parse_limit(self.db.get_setting("default_mem_gb")),
            "quota_gb": users_mod.parse_limit(self.db.get_setting("default_quota_gb")),
        }

    def create_user(
        self,
        *,
        actor: str,
        name: str,
        display_name: str,
        password: str | None = None,
        is_admin: bool = False,
        image_id: int | None = None,
        cpus: float | None | str = "default",
        mem_gb: float | None | str = "default",
        allow_reserved: bool = False,
    ) -> Result:
        """Create a user with home folder, Samba account and file manager.

        Problems after the user row is stored are returned as warnings.

        Args:
            actor: Name recorded in the audit log.
            name: Login name of the new user.
            display_name: Human-readable name.
            password: Initial password; a generated one is used (and returned) when None.
            is_admin: Make the user an administrator.
            image_id: Desktop image; the first enabled one when None.
            cpus: CPU limit, or ``"default"`` for the configured default.
            mem_gb: RAM limit in GB, or ``"default"`` for the configured default.
            allow_reserved: Allow names that are normally reserved.

        Returns:
            The warnings and, if generated, the password to show once.

        Raises:
            ValidationError: When the password, limits or user details are not valid.
        """
        result = Result()
        if password is None:
            password = result.password = generate_password()
        validate_password(password, self.settings.min_password_length)
        defaults = self._defaults()
        if cpus == "default" and mem_gb == "default":
            cpus_v, mem_v = defaults["cpus"], defaults["mem_gb"]
        else:
            cpus_v, mem_v = _validate_limits(
                defaults["cpus"] if cpus == "default" else cpus,
                defaults["mem_gb"] if mem_gb == "default" else mem_gb,
            )
        if image_id is None:
            image_id = self.db.scalar("SELECT id FROM images WHERE enabled ORDER BY id LIMIT 1")
        row = users_mod.insert_user(
            self.db,
            name=name,
            display_name=display_name,
            password=password,
            is_admin=is_admin,
            image_id=image_id,
            cpus=cpus_v,
            mem_gb=mem_v,
            quota_gb=defaults["quota_gb"],
            allow_reserved=allow_reserved,
        )
        self.db.audit(actor, "user.create", row["name"], "admin" if is_admin else "")
        try:
            self.hostops.create_home(row["name"], row["uid_gid"])
        except docker.errors.DockerException as exc:
            log.exception("create home for %s", row["name"])
            result.warnings.append(f"The home folder could not be created: {exc}")
        try:
            self.samba.sync(self.db)
            self.samba.set_password(row["name"], password)
        except (SambaError, docker.errors.DockerException) as exc:
            log.exception("samba for %s", row["name"])
            result.warnings.append(f"Windows file sharing (Samba) was not updated: {exc}")
        result.warnings += self.ensure_files(row["id"])
        return result

    def change_own_password(self, user_id: int, current: str, new: str) -> tuple[int, Result]:
        """Change a user's own password after checking the current one.

        Args:
            user_id: Id of the user changing their password.
            current: The current password.
            new: The new password.

        Returns:
            The new session version (so the caller can re-issue its cookie) and the result of
            updating the Samba password.

        Raises:
            ValidationError: When the current password is wrong or the new one is not acceptable.
        """
        user = users_mod.get_user(self.db, user_id)
        if user is None or auth_authenticate(self.db, user["name"], current) is None:
            raise ValidationError("The current password is not correct.")
        validate_password(new, self.settings.min_password_length)
        if new == current:
            raise ValidationError("The new password must be different from the current one.")
        ver = users_mod.set_password_hash(self.db, user_id, new)
        self.db.audit(user["name"], "password.change", user["name"])
        return ver, self._samba_password(user["name"], new)

    def admin_set_password(self, actor: str, user_id: int, new: str | None) -> Result:
        """Set or reset a user's password as an administrator.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user whose password is set.
            new: The new password; a generated one is used (and returned) when None.

        Returns:
            Warnings and, if generated, the password to show once.

        Raises:
            ValidationError: When the user no longer exists or the password is not acceptable.
        """
        user = self._require_user(user_id)
        result = Result()
        if new is None:
            new = result.password = generate_password()
        validate_password(new, self.settings.min_password_length)
        users_mod.set_password_hash(self.db, user_id, new)
        self.db.audit(actor, "password.reset", user["name"])
        result.warnings += self._samba_password(user["name"], new).warnings
        return result

    def recover_admin(self, name: str) -> Result:
        """Get a locked-out administrator back in (``make reset-admin-password``, #42).

        Gives the user a new generated password, enables the account and makes it an
        administrator; a user that was deleted is created again. Samba is updated too, but a
        Samba problem is only a warning: the reset itself must not fail in an emergency.

        Args:
            name: The user to recover; usually ``admin``.

        Returns:
            Warnings and the new password (to show once).

        Raises:
            ValidationError: When the name is not a valid user name.
        """
        user = users_mod.get_user_by_name(self.db, name)
        if user is None:
            result = self.create_user(
                actor="system",
                name=name,
                display_name="Administrator",
                is_admin=True,
                allow_reserved=True,
            )
            self.db.audit("system", "user.recover", name, "created again")
            return result
        result = Result(password=generate_password())
        with self.db.transaction():
            self.db.execute(
                "UPDATE users SET disabled = false, is_admin = true, gpu_access = true "
                "WHERE id = ?",
                [user["id"]],
            )
            users_mod.set_password_hash(self.db, user["id"], result.password)
        changes = (("enabled", user["disabled"]), ("made admin", not user["is_admin"]))
        detail = ", ".join(part for part, changed in changes if changed)
        self.db.audit("system", "user.recover", name, detail)
        # Any Samba problem (Samba or the socket proxy down) is a warning: the reset stands.
        try:
            if user["disabled"]:
                self.samba.set_enabled(name, True)
            self.samba.set_password(name, result.password)
        except Exception as exc:  # noqa: BLE001
            log.warning("samba during recovery of %s: %s", name, exc)
            result.warnings.append(
                f"Windows file sharing (Samba) was not updated: {exc}. The new password works "
                "for OrbitalWindow; set it again on the Users page to fix Samba."
            )
        return result

    def _samba_password(self, name: str, password: str) -> Result:
        """Set the Samba password of a user, turning failures into warnings.

        Args:
            name: User name.
            password: The new password.

        Returns:
            A result with a warning when Samba was not updated.
        """
        result = Result()
        try:
            self.samba.set_password(name, password)
        except (SambaError, docker.errors.DockerException) as exc:
            log.exception("samba password for %s", name)
            result.warnings.append(f"Windows file sharing (Samba) password was not updated: {exc}")
        return result

    def _require_user(self, user_id: int) -> dict[str, Any]:
        """Return a user row or fail.

        Args:
            user_id: Id of the user.

        Returns:
            The user row.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = users_mod.get_user(self.db, user_id)
        if user is None:
            raise ValidationError("That user no longer exists.")
        return user

    def list_users(self) -> list[dict[str, Any]]:
        """Return all users, sorted by name.

        Returns:
            User rows with the ``image_label`` of their desktop added.
        """
        return self.db.all(
            "SELECT u.*, i.label AS image_label FROM users u "
            "LEFT JOIN images i ON i.id = u.image_id ORDER BY u.name"
        )

    def _admins_left_without(self, user_id: int) -> int:
        """Count the enabled administrators other than the given user.

        Args:
            user_id: Id of the user to leave out.

        Returns:
            The number of other enabled administrators.
        """
        return self.db.scalar(
            "SELECT count(*) FROM users WHERE is_admin AND NOT disabled AND id <> ?", [user_id]
        )

    def _guard_admin_change(self, actor_id: int | None, user: dict[str, Any], what: str) -> None:
        """Check that a change does not lock an admin out.

        Admins may not lock themselves out, and there must always be an enabled admin.

        Args:
            actor_id: Id of the acting user, or None for the system.
            user: The user being changed.
            what: Verb for the error message, e.g. ``"disable"``.

        Raises:
            ValidationError: When the change targets the actor or the last enabled administrator.
        """
        if actor_id is not None and user["id"] == actor_id:
            raise ValidationError(f"You cannot {what} your own account.")
        if user["is_admin"] and not user["disabled"] and not self._admins_left_without(user["id"]):
            raise ValidationError(f"You cannot {what} the last administrator.")

    def set_disabled(
        self, actor: str, actor_id: int | None, user_id: int, disabled: bool
    ) -> Result:
        """Disable or enable a user.

        Disable: block login, desktop and Samba, end sessions. Enable: reverse (no desktop).

        Args:
            actor: Name recorded in the audit log.
            actor_id: Id of the acting user, or None for the system.
            user_id: Id of the user to change.
            disabled: True to disable, False to enable.

        Returns:
            Warnings about the desktop, file manager or Samba.

        Raises:
            ValidationError: When the user no longer exists or the change would lock an admin out.
        """
        user = self._require_user(user_id)
        result = Result()
        if disabled:
            self._guard_admin_change(actor_id, user, "disable")
            self.db.execute(
                "UPDATE users SET disabled = true, session_ver = session_ver + 1 WHERE id = ?",
                [user_id],
            )
            try:
                self.desktops.stop(user)
                self.files.stop(user["name"])
                self.code.stop(user["name"])
            except docker.errors.DockerException as exc:
                result.warnings.append(f"The desktop could not be stopped: {exc}")
        else:
            self.db.execute("UPDATE users SET disabled = false WHERE id = ?", [user_id])
            result.warnings += self.ensure_files(user_id)
        try:
            self.samba.set_enabled(user["name"], not disabled)
        except (SambaError, docker.errors.DockerException) as exc:
            result.warnings.append(f"Windows file sharing (Samba) was not updated: {exc}")
        key = self.db.scalar("SELECT key FROM llm_keys WHERE user_id = ?", [user_id])
        if key:
            try:
                self.gateway.set_blocked(key, disabled)
            except GatewayError as exc:
                # The reconcile loop blocks or unblocks it when the gateway is back.
                result.warnings.append(f"The API key was not updated yet: {exc}")
        self.db.audit(actor, "user.disable" if disabled else "user.enable", user["name"])
        return result

    def delete_user(
        self, actor: str, actor_id: int | None, user_id: int, delete_home: bool = False
    ) -> Result:
        """Remove the user and everything OrbitalWindow made for them.

        The home folder is kept unless ``delete_home``. UID and MAC are never reused. Audit rows
        are kept.

        Args:
            actor: Name recorded in the audit log.
            actor_id: Id of the acting user, or None for the system.
            user_id: Id of the user to delete.
            delete_home: Also remove the home folder.

        Returns:
            Warnings, including where the home folder was kept.

        Raises:
            ValidationError: When the user no longer exists or the change would lock an admin out.
        """
        user = self._require_user(user_id)
        self._guard_admin_change(actor_id, user, "delete")
        name = user["name"]
        result = Result()
        try:
            self.desktops.stop(user)
            self.files.remove(name)
            self.code.remove(name)
            self.hostops.remove_files_data(name)
        except docker.errors.DockerException as exc:
            result.warnings.append(f"The desktop or file manager could not be removed: {exc}")
        self.builder.remove_user_image(name)
        ssh_mod.remove_upstream_key(self.settings.state_dir, name)
        with self.db.transaction():
            self.db.execute("DELETE FROM disk_usage WHERE subject = 'user' AND name = ?", [name])
            for table in (
                "user_packages",
                "user_addons",
                "addon_grants",
                "user_image",
                "group_members",
                "ssh_keys",
                "user_env",
                "llm_keys",
            ):
                self.db.execute(f"DELETE FROM {table} WHERE user_id = ?", [user_id])
            self.db.execute("DELETE FROM users WHERE id = ?", [user_id])
        try:
            self.samba.remove_user(name, self.db)
        except (SambaError, docker.errors.DockerException) as exc:
            result.warnings.append(f"Windows file sharing (Samba) was not updated: {exc}")
        try:
            self.gateway.delete_key(name)
        except GatewayError as exc:
            # The reconcile loop deletes it when the gateway is back.
            result.warnings.append(f"The API key was not deleted yet: {exc}")
        home = self.settings.users_dir / name
        if delete_home:
            try:
                self.hostops.remove_home(name)
            except docker.errors.DockerException as exc:
                result.warnings.append(f"The home folder {home} could not be removed: {exc}")
        else:
            result.warnings.append(f"The home folder was kept: {home}")
        self.db.audit(actor, "user.delete", name, "home deleted" if delete_home else "home kept")
        return result

    def set_admin(self, actor: str, actor_id: int | None, user_id: int, is_admin: bool) -> None:
        """Grant or remove administrator rights.

        Args:
            actor: Name recorded in the audit log.
            actor_id: Id of the acting user, or None for the system.
            user_id: Id of the user to change.
            is_admin: True to grant, False to remove administrator rights.

        Raises:
            ValidationError: When the user no longer exists or the change would lock an admin out.
        """
        user = self._require_user(user_id)
        if not is_admin:
            self._guard_admin_change(actor_id, user, "remove administrator rights from")
            self.db.execute("UPDATE users SET is_admin = false WHERE id = ?", [user_id])
        else:
            # Administrators always have GPU access (#67).
            self.db.execute(
                "UPDATE users SET is_admin = true, gpu_access = true WHERE id = ?", [user_id]
            )
        self.db.audit(actor, "user.admin" if is_admin else "user.unadmin", user["name"])

    def set_ai_manager(self, actor: str, user_id: int, on: bool) -> None:
        """Grant or remove the AI manager role (manage models and the AI session).

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user to change.
            on: True to grant, False to remove the role.

        Raises:
            ValidationError: When the user no longer exists, or has no GPU access.
        """
        user = self._require_user(user_id)
        if on and not user["gpu_access"]:
            raise ValidationError(
                f"{user['name']} has no GPU access, so they cannot be an AI manager. "
                "Give them GPU access first."
            )
        self.db.execute("UPDATE users SET is_ai_manager = ? WHERE id = ?", [on, user_id])
        self.db.audit(actor, "user.ai_manager" if on else "user.not_ai_manager", user["name"])

    def set_gpu_access(self, actor: str, user_id: int, on: bool) -> None:
        """Give a user access to the GPU in their containers, or take it away (#67).

        Without GPU access the user's desktop (or terminal-only container) gets no GPU devices from
        its next start, and the user cannot be an AI manager: taking it away also removes that
        role. Administrators always have GPU access.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user to change.
            on: True to give, False to take away GPU access.

        Raises:
            ValidationError: When the user no longer exists, or is an administrator and ``on``
                is False.
        """
        user = self._require_user(user_id)
        if on:
            self.db.execute("UPDATE users SET gpu_access = true WHERE id = ?", [user_id])
            self.db.audit(actor, "user.gpu", user["name"])
            return
        if user["is_admin"]:
            raise ValidationError(
                "Administrators always have GPU access. Remove the administrator rights first."
            )
        self.db.execute(
            "UPDATE users SET gpu_access = false, is_ai_manager = false WHERE id = ?", [user_id]
        )
        if user["is_ai_manager"]:
            self.db.audit(actor, "user.not_ai_manager", user["name"], "no GPU access")
        self.db.audit(actor, "user.no_gpu", user["name"])

    # --- AI: models --------------------------------------------------------------------------

    def hf_token(self) -> str | None:
        """Return the stored Hugging Face token.

        Returns:
            The token, or None when none is set.
        """
        try:
            return self.settings.hf_token_path.read_text().strip() or None
        except FileNotFoundError:
            return None

    def set_hf_token(self, actor: str, token: str) -> None:
        """Store or clear the Hugging Face token (a file only the service can read).

        Args:
            actor: Name recorded in the audit log (the token itself is never logged).
            token: The token; empty clears it.

        Raises:
            ValidationError: When it doesn't look like a Hugging Face token.
        """
        token = token.strip()
        path = self.settings.hf_token_path
        if not token:
            path.unlink(missing_ok=True)
            self.db.audit(actor, "ai.hf_token", detail="cleared")
            return
        if not models_mod.TOKEN_RE.fullmatch(token):
            raise ValidationError(
                "A Hugging Face token starts with hf_ followed by letters and digits."
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(token + "\n")
        self.db.audit(actor, "ai.hf_token", detail="set")

    def inspect_model(self, repo: str, revision: str = "") -> RepoInfo:
        """Look up a model on Hugging Face.

        Args:
            repo: Model id as typed.
            revision: Branch, tag or commit; empty means ``main``.

        Returns:
            The model's details and the files a download would fetch.

        Raises:
            ValidationError: When the id is not valid or the model can't be found.
        """
        repo = models_mod.validate_repo(repo)
        revision = models_mod.validate_revision(revision)
        return self.hub.inspect(repo, revision, self.hf_token())

    def download_model(self, actor: str, repo: str, revision: str = "", gguf: str = "") -> int:
        """Inspect a model and queue its download.

        Args:
            actor: Name recorded in the audit log.
            repo: Model id as typed.
            revision: Branch, tag or commit; empty means ``main``.
            gguf: The GGUF file to download (for llama.cpp); empty for the safetensors weights.

        Returns:
            The download id.

        Raises:
            ValidationError: When the model can't be found, has no such weights, already has
                another GGUF file, is already being downloaded or doesn't fit on the disk.
        """
        info = self.inspect_model(repo, revision)
        chosen = info.gguf_model(gguf) if gguf else None
        path = self.models.path_for(info.repo)
        if chosen is not None:
            existing = next((m for m in self.models.models() if m.repo == info.repo), None)
            other = (existing.gguf or existing.pack()) if existing else None
            if other is not None and other.name != chosen.name:
                raise ValidationError(
                    f"{info.repo} already has {other.name}. Delete it first to download another "
                    "file: a model folder holds one."
                )
        have = models_mod.folder_bytes(path)
        needed = max((chosen.bytes if chosen else info.total_bytes) - have, 0)
        free = self.models.space().free
        if needed > free:
            raise ValidationError(
                f"{info.repo} needs {needed / 1024**3:.1f} GB but only {free / 1024**3:.1f} GB "
                "is free."
            )
        download_id = self.downloads.queue(info, actor, chosen)
        detail = f"{info.revision} {chosen.name}" if chosen else info.revision
        self.db.audit(actor, "ai.download", info.repo, detail)
        return download_id

    def cancel_download(self, actor: str, download_id: int) -> None:
        """Cancel a waiting or running download.

        Args:
            actor: Name recorded in the audit log.
            download_id: The download.

        Raises:
            ValidationError: When the download is not waiting or running.
        """
        repo = self.downloads.cancel(download_id)
        self.db.audit(actor, "ai.download.cancel", repo)

    def delete_model(self, actor: str, repo: str) -> None:
        """Delete a downloaded model.

        Args:
            actor: Name recorded in the audit log.
            repo: Model id.

        Raises:
            ValidationError: When the id is not valid or the model is being downloaded.
        """
        repo = models_mod.validate_repo(repo)
        self._refuse_during_autotune()
        if self.downloads.busy(repo):
            raise ValidationError(f"{repo} is being downloaded. Cancel the download first.")
        state = self.ai.state()
        if state.repo == repo and state.status in ("starting", "running"):
            raise ValidationError(f"{repo} is running in the AI session. Stop the session first.")
        if self.db.scalar(
            f"SELECT count(*) FROM benchmarks WHERE repo = ? AND status IN {BENCH_ACTIVE!r}", [repo]
        ):
            raise ValidationError(f"{repo} is being benchmarked. Cancel the benchmark first.")
        self.models.delete(repo)
        self.db.audit(actor, "ai.model.delete", repo)

    def model_gpu(self) -> fit_mod.Gpu | None:
        """Return the GPU a model would run on: the one with the most memory.

        Returns:
            Its name, total and free memory, or None without GPU numbers.
        """
        stats = self.gpus.stats()
        if not stats:
            return None
        best = max(stats, key=lambda gpu: gpu.mem_total)
        xe_hpg = is_xe_hpg(self.desktops.gpu_vendor().value, best.name)
        limit = XE_HPG_KV_BYTES if xe_hpg and self.ai_engine() == "vllm" else None
        return fit_mod.Gpu(
            best.name, float(best.mem_total), float(best.mem_total - best.mem_used), limit
        )

    def host_free(self) -> float | None:
        """Return the host memory available now, for experts that don't fit on the GPU.

        Read again at most every ``HOST_FREE_SECONDS``: the model list checks every model.

        Returns:
            Bytes, or None when node-exporter can't tell.
        """
        now = time.monotonic()
        if now - self._host_free[0] > HOST_FREE_SECONDS:
            try:
                free = self.node_exporter.read().mem_available
            except NodeExporterError:
                free = None
            self._host_free = (now, free)
        return self._host_free[1]

    def fit_for_download(
        self, info: RepoInfo, gguf: str = ""
    ) -> tuple[fit_mod.Estimate, fit_mod.Verdict]:
        """Estimate whether an inspected model fits on the GPU.

        Args:
            info: The inspected model.
            gguf: One of its GGUF files (for llama.cpp); empty for the safetensors weights.

        Returns:
            The memory estimate and the verdict for the GPU.
        """
        if gguf:
            chosen = info.gguf_model(gguf)
            token = self.hf_token()
            if chosen in info.packs:
                pack = self.hub.pack_facts(
                    info.repo, info.revision, chosen.name, token, self.ai_users()
                )
                estimate = _pack_estimate(
                    chosen.bytes, pack, fit_mod.DEFAULT_CONTEXT, self.ai_users()
                )
                return estimate, fit_mod.check(estimate, self.model_gpu(), self.host_free())
            shape = self.hub.gguf_shape(
                info.repo, info.revision, chosen.name, token, self.ai_users()
            )
            # The sizes come from the GGUF model: ``info.files`` lists only what a download of
            # the safetensors weights would fetch, so it has no GGUF files.
            layout = self.hub.gguf_layout(info.repo, info.revision, chosen.parts, token)
            estimate = fit_mod.estimate(
                chosen.bytes,
                None,
                shape=shape,
                engine="llamacpp",
                experts=layout.experts if layout else 0,
                lazy=layout.lazy if layout else 0,
                contexts=self.ai_users(),
                has_mtp=bool(layout) and layout.mtp,
                mtp=self.ai_mtp(),
            )
        else:
            weights = sum(size for path, size in info.files if path.endswith(".safetensors"))
            config = self.hub.config(info.repo, info.revision, self.hf_token())
            estimate = fit_mod.estimate(weights, config, seqs=self.ai_users())
        return estimate, fit_mod.check(estimate, self.model_gpu(), self.host_free())

    def _model_file(self, model: LocalModel) -> GgufModel | None:
        """Return the file that a model runs from: a GGUF file, a pack, or none.

        Args:
            model: The downloaded model.

        Returns:
            The file of the current engine; for a model without one, the file that it has. None for
            safetensors.
        """
        found = model.file_for(self.ai_engine())
        if found is None and not model.has_safetensors:
            found = model.gguf or model.pack()
        return found

    def _estimate(
        self,
        model: LocalModel,
        context: int = fit_mod.DEFAULT_CONTEXT,
        choice: SessionChoice | None = None,
    ) -> fit_mod.Estimate:
        """Estimate the GPU memory for serving a downloaded model with the current engine.

        Args:
            model: The downloaded model.
            context: Context length to plan for.
            choice: Engine, GGUF file and sessions instead of the AI settings (autotune).

        Returns:
            The estimate.
        """
        if choice is not None:
            found = model.gguf_named(choice.model_file) if choice.engine in FILE_ENGINES else None
            users, mtp = choice.users, choice.mtp
        else:
            found = self._model_file(model)
            users, mtp = self.ai_users(), self.ai_mtp()
            mtp = mtp and self.ai_engine() in mtp_mod.ENGINES
        if found is not None and models_mod.pack_engine(found.name):
            pack = models_mod.read_pack_file(model.path / found.name, users)
            return _pack_estimate(found.bytes, pack, context, users)
        if found is not None:
            shape = gguf_mod.shape_of_file(str(model.path / found.name), users)
            layout = gguf_mod.layout_of_files([str(model.path / name) for name in found.files])
            return fit_mod.estimate(
                found.bytes,
                None,
                context,
                shape,
                "llamacpp",
                layout.experts if layout else 0,
                layout.lazy if layout else 0,
                contexts=users,
                has_mtp=bool(layout) and layout.mtp,
                mtp=mtp,
            )
        config = model.config()
        vendor = self.desktops.gpu_vendor().value
        can_draft = mtp_mod.vllm_can_draft(
            vendor, config, lambda: mtp_mod.folder_tensors(model.path)
        )
        return fit_mod.estimate(
            model.weights, config, context, seqs=users, has_mtp=can_draft, mtp=mtp
        )

    def fit_for_local(self, model: LocalModel) -> tuple[fit_mod.Estimate, fit_mod.Verdict]:
        """Estimate whether a downloaded model fits on the GPU.

        Args:
            model: The downloaded model.

        Returns:
            The memory estimate and the verdict for the GPU.
        """
        estimate = self._estimate(model)
        return estimate, fit_mod.check(estimate, self.model_gpu(), self.host_free())

    def ai_engine(self) -> str:
        """Return the AI engine setting.

        Returns:
            ``vllm``, ``llamacpp``, ``magnitude``, ``basalt`` or ``radiance``.
        """
        engine = self.db.get_setting("ai_engine")
        return engine if engine in AI_ENGINES else "vllm"

    def ai_users(self) -> int:
        """Return how many requests the AI session serves at the same time (#98).

        Returns:
            The "sessions at the same time" setting, ``DEFAULT_USERS`` when it is not set.
        """
        try:
            users = int(self.db.get_setting("ai_users") or DEFAULT_USERS)
        except ValueError:
            return DEFAULT_USERS
        return min(max(users, MIN_USERS), MAX_USERS)

    def set_ai_users(self, actor: str, users: Any) -> int:
        """Save how many requests the AI session serves at the same time.

        It applies when the session is next started, and to the fit estimates.

        Args:
            actor: Name recorded in the audit log.
            users: The number as entered.

        Returns:
            The saved number.

        Raises:
            ValidationError: When it is not a whole number from ``MIN_USERS`` to ``MAX_USERS``.
        """
        number = _int_in(users, MIN_USERS, MAX_USERS, "Sessions at the same time")
        if number != self.ai_users():
            self.db.set_setting("ai_users", str(number))
            self.db.audit(actor, "settings.ai_users", "", str(number))
        return number

    def ai_mtp(self) -> bool:
        """Tell whether the engine drafts with the MTP layers of a model that has them (#141).

        It is a request: a model or an engine that can't draft runs without it.

        Returns:
            The "Drafting (MTP)" setting; off when it is not set.
        """
        return self.db.get_setting("ai_mtp") == "1"

    def set_ai_mtp(self, actor: str, on: bool) -> None:
        """Save whether the engine drafts with the MTP layers.

        It applies when the session is next started, and to the fit estimates.

        Args:
            actor: Name recorded in the audit log.
            on: The setting.
        """
        if on != self.ai_mtp():
            self.db.set_setting("ai_mtp", "1" if on else "")
            self.db.audit(actor, "settings.ai_mtp", "", "on" if on else "off")

    def amd_backend(self) -> str:
        """Return the llama.cpp backend for AMD GPUs (#98).

        Returns:
            ``rocm`` (the default) or ``vulkan``.
        """
        backend = self.db.get_setting("amd_backend")
        return backend if backend in AMD_BACKENDS else "rocm"

    def model_suggestions(self) -> list[Suggestion]:
        """Return llmfit's model suggestions for the GPU.

        Returns:
            Suggestions, best first.

        Raises:
            ValidationError: Without GPU information, or when llmfit fails.
        """
        gpu = self.model_gpu()
        if gpu is None:
            raise ValidationError(
                "Suggestions need the GPU's memory, which needs an NVIDIA or Intel GPU."
            )
        try:
            return self.llmfit.suggest(gpu.total)
        except SuggestionError as exc:
            raise ValidationError(str(exc)) from exc

    # --- AI: session ------------------------------------------------------------------------

    def ai_api_key(self) -> str:
        """Return the AI session's API key, creating it on first use.

        Returns:
            The key (``ow-`` and 43 random characters).
        """
        path = self.settings.ai_api_key_path
        try:
            key = path.read_text().strip()
        except FileNotFoundError:
            key = ""
        if not key:
            key = self._write_ai_api_key()
        return key

    def _write_ai_api_key(self) -> str:
        """Generate a new API key and store it (mode 600).

        Returns:
            The new key.
        """
        key = "ow-" + secrets.token_urlsafe(32)
        path = self.settings.ai_api_key_path
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(key + "\n")
        return key

    def new_ai_api_key(self, actor: str) -> None:
        """Replace the AI session's API key (it takes effect at the next session start).

        Args:
            actor: Name recorded in the audit log (the key itself is never logged).
        """
        self._write_ai_api_key()
        self.db.audit(actor, "ai.api_key", detail="replaced")

    def ai_api_public(self) -> bool:
        """Tell whether the session's API is reachable from outside the server (``/v1``).

        Returns:
            The setting; off by default.
        """
        return self.db.get_setting("ai_api_public") == "true"

    def set_ai_api_public(self, actor: str, public: bool) -> None:
        """Make the session's API reachable from outside the server, or not (next start).

        Args:
            actor: Name recorded in the audit log.
            public: True to route ``/v1`` to the session through Traefik.
        """
        self.db.set_setting("ai_api_public", "true" if public else "false")
        self.db.audit(actor, "ai.api_public", detail="on" if public else "off")

    def ai_api_url(self) -> str:
        """Return the address of the session's OpenAI-compatible API.

        Returns:
            ``https://<host>/v1``.
        """
        return f"https://{self.public_hostname()}/v1"

    def ai_session_memory(self) -> tuple[int | None, int | None]:
        """Return the memory that the AI session uses now, for the benchmarks (#129).

        Returns:
            Bytes in use on its GPU (of all programs), and bytes of system memory of the model's
            container; None for what can't be read.
        """
        index = self.ai.state().gpu_index
        gpu = next((g for g in self.gpus.stats() if g.index == index), None)
        return (int(gpu.mem_used) if gpu else None), self.ai.host_memory()

    def ai_session(self) -> tuple[SessionState, str]:
        """Return the AI session's state and, while it starts, the end of its log.

        Returns:
            The state and the log tail (empty unless starting).
        """
        state = self.ai.state()
        return state, self.ai.log_tail() if state.status == "starting" else ""

    def session_defaults(self, repo: str, context: int | None = None) -> dict[str, Any]:
        """Suggest session settings for a downloaded model.

        Without a context, suggests the longest that fits, up to ``fit.SUGGESTED_CONTEXT``. The
        GPU share covers the estimate with a little room to spare (more cache means more people
        can chat at once), between 30 % and 90 %.

        Args:
            repo: Model id.
            context: Context length to plan for; None to suggest one.

        Returns:
            ``context`` (capped at the model's maximum), ``max_context``, ``gpu_share``, the
            ``estimate``, the ``verdict``, ``short_for_coding`` (the context is shorter than
            coding tools need) and ``can_draft`` (the engine can draft with its MTP layers).

        Raises:
            ValidationError: If the model is not downloaded.
        """
        model = self._local_model(repo)
        gpu = self.model_gpu()
        if context is None:
            planned = self._estimate(model)
            context = fit_mod.suggest_context(
                planned, gpu.total if gpu else None, gpu.kv_limit if gpu else None
            )
        estimate = self._estimate(model, context)
        share = 0.9
        if gpu is not None:
            share = min(max(round((estimate.total / gpu.total + 0.1) * 20) / 20, 0.3), 0.9)
        return {
            "context": estimate.context,
            "max_context": estimate.shape.max_context if estimate.shape else None,
            "gpu_share": share,
            "estimate": estimate,
            "verdict": fit_mod.check(estimate, gpu, self.host_free()),
            "short_for_coding": estimate.context < fit_mod.CODING_CONTEXT,
            "can_draft": estimate.has_mtp and self.ai_engine() in mtp_mod.ENGINES,
        }

    def _local_model(self, repo: str) -> LocalModel:
        """Return a downloaded model.

        Args:
            repo: Model id.

        Returns:
            The model.

        Raises:
            ValidationError: If it is not downloaded (or still downloading).
        """
        repo = models_mod.validate_repo(repo)
        model = next((m for m in self.models.models() if m.repo == repo), None)
        if model is None or self.downloads.busy(repo):
            raise ValidationError(f"{repo} is not downloaded.")
        return model

    def fim_support(self, repo: str) -> FimSupport:
        """Return a downloaded model's code completion (FIM) support (#79).

        An admin's choice wins; otherwise it is read from the model's files (cached per file).

        Args:
            repo: Model id.

        Returns:
            The support; ``none`` for a model that isn't downloaded.
        """
        manual = self.db.get_setting(f"fim.{repo}")
        found = next((m for m in self.models.models() if m.repo == repo), None)
        if found is None:
            return FimSupport(manual or "none", manual=bool(manual))
        file = found.gguf
        source = found.path / file.name if file else found.path / "tokenizer_config.json"
        try:
            stamp = source.stat().st_mtime_ns
        except OSError:
            stamp = 0
        cached = self._fim_cache.get(repo)
        if cached is None or cached[0] != (str(source), stamp):
            vocabulary = fim.gguf_vocabulary(source) if file else fim.hf_vocabulary(found.path)
            cached = ((str(source), stamp), fim.detect(repo, vocabulary))
            self._fim_cache[repo] = cached
        detected = cached[1]
        if manual and manual != detected.state:
            return FimSupport(manual, detected.family, manual=True)
        return detected

    def _session_fim(self, state: aisession.SessionState) -> FimSupport:
        """Return the code completion support of the running session.

        Args:
            state: The running session.

        Returns:
            The model's support; ``none`` with Magnitude, whose API has no ``/completions``.
        """
        if state.engine == "magnitude":
            return FimSupport("none")
        return self.fim_support(state.repo)

    def set_fim_support(self, actor: str, repo: str, state: str) -> None:
        """Set a model's code completion support by hand, or go back to what its files say.

        Args:
            actor: Name recorded in the audit log.
            repo: Model id.
            state: ``coder``, ``tokens``, ``none``, or ``auto`` (found in the files).

        Raises:
            ValidationError: For an unknown state.
        """
        repo = models_mod.validate_repo(repo)
        if state == "auto":
            self.db.execute("DELETE FROM settings WHERE key = ?", [f"fim.{repo}"])
        elif state in fim.STATES:
            self.db.set_setting(f"fim.{repo}", state)
        else:
            raise ValidationError("Choose coder, tokens, none or automatic.")
        self.db.audit(actor, "ai.fim", repo, state)

    def _ai_gpus(self, engine: str = "") -> list[GpuStat]:
        """Return the GPUs an AI session can use.

        Args:
            engine: The engine; empty for the AI engine setting.

        Returns:
            The GPUs, at least one.

        Raises:
            ValidationError: On a host whose GPU the engine doesn't support, or without GPU
                numbers.
        """
        engine = engine or self.ai_engine()
        if self.desktops.gpu_vendor().value not in ENGINE_VENDORS[engine]:
            raise ValidationError(
                "The AI session with vLLM needs an NVIDIA or Intel GPU; llama.cpp also runs on AMD."
                if engine == "vllm"
                else "The AI session with Radiance needs an AMD GPU."
                if engine == "radiance"
                else "The AI session with Magnitude needs an NVIDIA or AMD GPU."
                if engine == "magnitude"
                else "The AI session needs a GPU (NVIDIA, Intel or AMD)."
            )
        gpus = self.gpus.stats()
        if not gpus:
            raise ValidationError("The AI session needs the GPU's numbers, which are missing.")
        return gpus

    def start_ai_session(
        self,
        actor: str,
        repo: str,
        gpu_index: Any,
        context: Any,
        gpu_share: Any,
        choice: SessionChoice | None = None,
    ) -> int:
        """Start the AI session with a downloaded model.

        Args:
            actor: Name recorded in the audit log.
            repo: Model id.
            gpu_index: GPU number (as the GPU numbers list it).
            context: Context length in tokens.
            gpu_share: Share of the GPU's memory vLLM may use (0.1–0.95); llama.cpp ignores it
                (its memory follows the context).
            choice: Engine, backend, GGUF file and sessions instead of the AI settings, from
                autotune or from a benchmark; without it, a start is refused while autotune runs.

        Returns:
            The session id.

        Raises:
            ValidationError: For a model that isn't downloaded or doesn't suit the engine, an
                unknown GPU, values out of range, when a session is already running, or while
                autotune runs.
        """
        if choice is None:
            self._refuse_during_autotune()
        model = self._local_model(repo)
        engine = choice.engine if choice else self.ai_engine()
        found = (
            model.gguf_named(choice.model_file)
            if choice and choice.model_file
            else model.file_for(engine)
        )
        if engine == "basalt" and found is None:
            raise ValidationError(
                f"{model.repo} has no .basalt file, which Basalt needs. Download the Basalt "
                "version of the model (often named …-Basalt)."
            )
        if engine == "radiance" and found is None:
            raise ValidationError(
                f"{model.repo} has no .rad file, which Radiance needs. Download a Radiance "
                "version of the model."
            )
        if engine in FILE_ENGINES and found is None:
            raise ValidationError(
                f"{model.repo} has no GGUF file, which {ENGINE_NAMES[engine]} needs. Download a "
                "GGUF version of the model (often named …-GGUF)."
            )
        if engine == "vllm" and not model.has_safetensors:
            engines, pack = "llama.cpp or Magnitude", model.pack()
            if model.gguf is None and pack is None:  # for example only a ``config.json``
                raise ValidationError(
                    f"{model.repo} has no weights on the server. Delete it and download it again."
                )
            if model.gguf is None:
                engines = ENGINE_NAMES[models_mod.pack_engine(pack.name)]
            raise ValidationError(
                f"{model.repo} has no safetensors weights, which vLLM needs. Choose {engines} as "
                "the AI engine (Settings) to run it."
            )
        gpus = self._ai_gpus(engine)
        index = _int_in(gpu_index, 0, max(g.index for g in gpus), "GPU")
        if index not in {g.index for g in gpus}:
            raise ValidationError("Unknown GPU.")
        planned = self._estimate(model, choice=choice)
        shape = planned.shape
        top = shape.max_context if shape and shape.max_context else 1_048_576
        tokens = _int_in(context, MIN_CONTEXT, top, "Context length")
        if engine == "magnitude":
            tokens = magnitude.context_step(tokens, shape.max_context if shape else None)
            if not tokens:
                raise ValidationError(
                    f"Magnitude needs a context of {magnitude.CONTEXT_STEPS[0]:,} tokens or more."
                )
        gpu = next(g for g in gpus if g.index == index)
        if engine == "basalt" and not basalt.BLACKWELL_RE.search(gpu.name):
            raise ValidationError(
                f"Basalt needs an NVIDIA Blackwell GPU (RTX 50 series). This is a {gpu.name}."
            )
        if engine == "radiance" and self.gpus.amd_target(index) not in radiance.GPU_TARGETS:
            raise ValidationError(
                "Radiance needs an AMD Radeon GPU of the RX 7000 series or later (RDNA 3 or 4). "
                f"This is a {gpu.name}."
            )
        vendor = self.desktops.gpu_vendor().value
        xe_hpg = engine == "vllm" and is_xe_hpg(vendor, gpu.name)
        if xe_hpg and shape and tokens * shape.kv_per_token > XE_HPG_KV_BYTES:
            longest = int(XE_HPG_KV_BYTES // shape.kv_per_token)
            raise ValidationError(
                f"On the {gpu.name} the context can be at most {longest:,} tokens for this model."
            )
        share = 0.0
        if engine == "vllm":
            try:
                share = round(float(gpu_share), 2)
            except TypeError, ValueError:
                raise ValidationError("The GPU share must be a number.") from None
            if not 0.1 <= share <= 0.95:
                raise ValidationError("The GPU share must be between 10 % and 95 %.")
        backend, render_node = "", ""
        amd_backend = choice.backend if choice else self.amd_backend()
        if engine in ("magnitude", "basalt", "radiance"):
            backend = engine
        elif engine == "llamacpp" and vendor == "amd" and amd_backend == "vulkan":
            backend = "vulkan"
        if vendor == "amd" and backend:
            render_node = self.gpus.amd_render_node(index) or ""
            if not render_node:
                raise ValidationError(
                    f"The render device of GPU {index} was not found, which the AI engine needs. "
                    "Use llama.cpp with ROCm (Settings)."
                )
        one_slot = False
        if engine == "basalt":
            pack = basalt.read_file(str(model.path / found.name))
            one_slot = bool(pack) and pack.architecture.startswith(basalt.ONE_SLOT_ARCHITECTURES)
        config, template = model.config() or {}, model.chat_template()
        wants_mtp = choice.mtp if choice else self.ai_mtp()
        request = SessionRequest(
            model.repo,
            index,
            tokens,
            share,
            self.ai_api_public(),
            tool_parser(config, model.repo, template),
            reasoning_parser(config, template),
            vendor,
            xe_hpg,
            engine,
            found.name if found and engine in FILE_ENGINES else "",
            self._moe_cache(model, tokens, gpu.mem_total, choice) if engine == "llamacpp" else 0,
            backend,
            render_node,
            choice.users if choice else self.ai_users(),
            choice.image if choice else "",
            model.revision_of(found.name if found and engine in FILE_ENGINES else "config.json"),
            one_slot,
            found.files if found and engine in ("magnitude", "basalt") else (),
            wants_mtp and planned.has_mtp and engine in mtp_mod.ENGINES,
            self._host_pool(model, tokens, gpu.mem_total, choice) if engine == "radiance" else 0,
        )
        session_id = self.ai.start(request, self.ai_api_key(), actor)
        # Open WebUI starts alongside (its image may need pulling: don't hold up the page).
        threading.Thread(target=self.sync_chat, name="ow-chat", daemon=True).start()
        self.db.audit(
            actor,
            "ai.session.start",
            model.repo,
            f"engine={engine} gpu={index} context={tokens} share={share} users={request.users}"
            + (" mtp" if request.mtp else ""),
        )
        return session_id

    def _moe_cache(
        self,
        model: LocalModel,
        context: int,
        gpu_bytes: float,
        choice: SessionChoice | None = None,
    ) -> int:
        """Return the GPU cache for the experts that stay in host memory, in MiB.

        With experts in host memory, a cache of the most used ones on the GPU doubled the speed
        of Qwen4-35B-A3B on an RTX 5080 (#95). Without, the cache only takes GPU memory.

        Args:
            model: The downloaded model.
            context: The session's context length.
            gpu_bytes: Total memory of the GPU.
            choice: Engine, GGUF file and sessions instead of the AI settings (autotune).

        Returns:
            ``aisession.LLAMACPP_MOE_CACHE_MIB``, or 0 when everything fits on the GPU.
        """
        _, in_ram = self._estimate(model, context, choice).placement(gpu_bytes)
        return LLAMACPP_MOE_CACHE_MIB if in_ram else 0

    def _host_pool(
        self,
        model: LocalModel,
        context: int,
        gpu_bytes: float,
        choice: SessionChoice | None = None,
    ) -> int:
        """Return the system memory for the experts that do not fit on the GPU (Radiance), in MiB.

        Args:
            model: The downloaded model.
            context: Tokens per session.
            gpu_bytes: Total memory of the GPU.
            choice: Engine, file and sessions instead of the AI settings (autotune).

        Returns:
            Their size with ``radiance.HOST_POOL_MARGIN``, or 0 when everything fits on the GPU.
        """
        estimate = self._estimate(model, context, choice)
        return int(estimate.placement(gpu_bytes, radiance.HOST_POOL_MARGIN)[1] / 1024**2)

    def stop_ai_session(self, actor: str) -> None:
        """Stop the AI session (frees the GPU memory).

        Args:
            actor: Name recorded in the audit log.

        Raises:
            ValidationError: While autotune runs: it stops and starts the model itself.
        """
        self._refuse_during_autotune()
        repo = self.ai.stop()
        self.sync_chat()
        self.db.audit(actor, "ai.session.stop", repo or "")

    def sync_chat(self) -> None:
        """Run the chat (Open WebUI) while the AI session starts or runs; remove it otherwise.

        Problems are logged, not raised: this also runs from the reconcile loop.
        """
        try:
            state = self.ai.state()
            wanted = state.status in ("starting", "running")
            self.chat.ensure(
                wanted,
                self.ai_api_key(),
                self.public_hostname(),
                self._model_tools(state.repo),
                state.engine,
            )
        except (docker.errors.DockerException, psycopg.Error) as exc:
            log.warning("AI chat: %s", exc)

    def _model_tools(self, repo: str) -> bool:
        """Tell whether the session's model can call tools through vLLM.

        Args:
            repo: Model id, or an empty string without a session.

        Returns:
            True when vLLM has a tool call parser for it.
        """
        model = next((m for m in self.models.models() if m.repo == repo), None) if repo else None
        if model is None:
            return False
        if self.ai_engine() in FILE_ENGINES:
            return True  # --jinja: llama.cpp parses tool calls with the model's own template
        return bool(tool_parser(model.config() or {}, model.repo, model.chat_template()))

    def chat_url(self) -> str:
        """Return the address of the chat.

        Returns:
            ``https://<host>:<chat port>/``.
        """
        return f"https://{self.public_hostname()}:{self.settings.chat_port}/"

    def api_url(self) -> str:
        """Return the address programs use with their API key (the LLM gateway, ADR 0045).

        Returns:
            ``https://<host>:<chat port>/v1``.
        """
        return f"https://{self.public_hostname()}:{self.settings.chat_port}/v1"

    def api_access(self, user_id: int) -> dict[str, Any]:
        """Return what a user needs to call the model from their own code (#61, #79).

        Args:
            user_id: Id of the user.

        Returns:
            ``url``, ``model`` and ``context`` of the running session (empty without one),
            ``fim`` (the model's code completion support, see ``fim_support``; None without a
            session), and ``key``: the user's API key, or None when they have none yet.

        Raises:
            ValidationError: When the user no longer exists.
        """
        self._require_user(user_id)
        state = self.ai.state()
        running = state.status == "running"
        return {
            "url": self.api_url(),
            "model": state.repo if running else "",
            "context": state.context if running else None,
            "sessions": state.sessions if running else None,
            "fim": self._session_fim(state) if running else None,
            "key": self.db.scalar("SELECT key FROM llm_keys WHERE user_id = ?", [user_id]),
            "error": "" if self.gateway.ready() else "The API is starting. Try again soon.",
        }

    def create_api_key(self, actor: str, user_id: int, renew: bool = False) -> str:
        """Create a user's API key, or replace it.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            renew: Replace an existing key (programs with the old one stop working).

        Returns:
            The key.

        Raises:
            ValidationError: When the user no longer exists, already has a key (without
                ``renew``), or the gateway can't be reached.
        """
        user = self._require_user(user_id)
        old = self.db.scalar("SELECT key FROM llm_keys WHERE user_id = ?", [user_id])
        if old and not renew:
            return old
        key = new_key()
        try:
            self.gateway.add_key(user["name"], key, bool(user["disabled"]))
        except GatewayError as exc:
            raise ValidationError(f"{exc} Try again in a minute.") from exc
        self.db.execute(
            "INSERT INTO llm_keys (user_id, key) VALUES (?, ?) ON CONFLICT (user_id) "
            "DO UPDATE SET key = excluded.key, created_at = localtimestamp",
            [user_id, key],
        )
        self.db.audit(actor, "api.key.renew" if old else "api.key.create", user["name"])
        return key

    def sync_gateway(self) -> None:
        """Run the LLM gateway, and give it the session's model and the users' keys.

        Problems are logged, not raised: this runs from the reconcile loop.
        """
        try:
            self.gateway.ensure()
            if not self.gateway.ready():
                return  # just started: the next round gives it the model and keys
            self.gateway.apply_settings()
            state = self.ai.state()
            wanted = (
                [session_model(state.repo, self.ai_api_key(), state.engine)]
                if state.status == "running"
                else []
            )
            self.gateway.sync_models(wanted)
            self.gateway.sync_keys(
                self.db.all(
                    "SELECT u.name, u.disabled, k.key FROM llm_keys k "
                    "JOIN users u ON u.id = k.user_id ORDER BY u.name"
                )
            )
        except (docker.errors.DockerException, psycopg.Error, GatewayError) as exc:
            log.warning("LLM gateway: %s", exc)

    def ai_usage(self, period_days: int) -> tuple[usage.Report | None, list[dict[str, Any]], str]:
        """Return the AI usage report from the LLM gateway (#86).

        Args:
            period_days: Days in the period for the per-user, per-model and per-endpoint tables.

        Returns:
            The report, the failed requests of the period (newest first), and an error text
            ("" when the gateway answered; the report is None then only on an error).
        """
        today = datetime.now(UTC).date()
        start = today - timedelta(days=usage.HISTORY_DAYS - 1)
        try:
            days = self.gateway.daily_activity(start, today)
            since = datetime.now(UTC) - timedelta(days=period_days)
            failed = self.gateway.failed_requests(since, datetime.now(UTC))
        except GatewayError as exc:
            log.warning("AI usage: %s", exc)
            return None, [], "The LLM gateway did not answer. Try again soon."
        return usage.build_report(days, today, period_days), usage.failed_rows(failed), ""

    def chat_ready(self) -> bool:
        """Tell whether the chat can be opened (Open WebUI is up and the model is running).

        Returns:
            True when both are ready.
        """
        try:
            return self.ai.state().status == "running" and self.chat.ready()
        except docker.errors.DockerException:
            return False

    # --- AI: benchmarks -----------------------------------------------------------------------

    def _start_session_for_benchmark(self, repo: str) -> None:
        """Start the AI session for a benchmark, with the suggested settings on the largest GPU.

        Args:
            repo: Model id.

        Raises:
            ValidationError: If the session can't be started.
        """
        gpus = self._ai_gpus()
        defaults = self.session_defaults(repo, BENCH_CONTEXT)
        index = max(gpus, key=lambda gpu: gpu.mem_total).index
        self.start_ai_session("benchmark", repo, index, defaults["context"], defaults["gpu_share"])

    def queue_benchmark(self, actor: str, repo: str, suite: str, replace: bool = False) -> int:
        """Queue a benchmark of a downloaded model; it starts the model if needed.

        Args:
            actor: Name recorded in the audit log.
            repo: Model id.
            suite: ``humaneval`` or ``mbpp``.
            replace: Stop another model that is running in the AI session.

        Returns:
            The benchmark id.

        Raises:
            ValidationError: For a model that isn't downloaded, an unknown suite, a benchmark that
                is already waiting, or another running model when ``replace`` is false.
        """
        self._refuse_during_autotune()
        model = self._local_model(repo)
        state = self.ai.state()
        if state.status in ("starting", "running") and state.repo != model.repo:
            if not replace:
                raise ValidationError(
                    f"{state.repo} is running in the AI session. The benchmark would replace it."
                )
            self.stop_ai_session(actor)
        bench_id = self.benchmarks.queue(model.repo, suite, actor)
        self.db.audit(actor, "ai.benchmark", model.repo, suite)
        return bench_id

    def cancel_benchmark(self, actor: str, bench_id: int) -> None:
        """Cancel a waiting or running benchmark.

        Args:
            actor: Name recorded in the audit log.
            bench_id: The benchmark.

        Raises:
            ValidationError: If it isn't waiting or running.
        """
        repo = self.benchmarks.cancel(bench_id)
        self.db.audit(actor, "ai.benchmark.cancel", repo, str(bench_id))

    def list_benchmarks(self, limit: int = 500) -> list[dict[str, Any]]:
        """Return benchmarks, active ones first, then newest first.

        Args:
            limit: Maximum number of rows.

        Returns:
            Benchmark rows with ``suite_label`` and ``seconds`` (run time) added, and
            ``autotune_run`` when an autotune run made the benchmark (#122).
        """
        rows = self.db.all(
            f"{BENCHMARK_SQL} ORDER BY b.status IN {BENCH_ACTIVE!r} DESC, b.id DESC LIMIT ?",
            [limit],
        )
        return [row | {"suite_label": SUITES[row["suite"]].label} for row in rows]

    def get_benchmark(self, bench_id: int) -> dict[str, Any] | None:
        """Return one benchmark.

        Args:
            bench_id: The benchmark.

        Returns:
            The row, as ``list_benchmarks`` gives it, or None.
        """
        row = self.db.one(f"{BENCHMARK_SQL} WHERE b.id = ?", [bench_id])
        return row | {"suite_label": SUITES[row["suite"]].label} if row else None

    def benchmark_settings(self, bench_id: int) -> BenchmarkSettings:
        """Return the settings that a benchmark's model ran with, for the Load button (#130).

        Older benchmarks did not keep all settings: the AI settings of now replace those.

        Args:
            bench_id: The benchmark.

        Returns:
            The settings, what is not known, and whether the model's files are on the server.

        Raises:
            ValidationError: For an unknown benchmark, or one whose model never ran.
        """
        row = self.get_benchmark(bench_id)
        if row is None or row["gpu_index"] is None:
            raise ValidationError("The model of this benchmark did not run.")
        local = next((m for m in self.models.models() if m.repo == row["repo"]), None)
        engine, backend, model_file = row["engine"], row["backend"], row["model_file"]
        missing = []
        if engine is None:
            engine = self.ai_engine()
            vendor = self.desktops.gpu_vendor().value
            backend = ""
            if engine in ("magnitude", "basalt", "radiance"):
                backend = engine
            elif engine == "llamacpp":
                backend = self.amd_backend() if vendor == "amd" else LLAMACPP_BACKENDS.get(vendor)
            found = local.file_for(engine) if local else None
            model_file = found.name if found else ""
            missing += ["engine", "model file"]
        if row["sessions"] is None:
            missing.append("sessions at the same time")
        if engine in FILE_ENGINES:
            on_server = local is not None and any(
                q.name == model_file for q in local.ggufs + local.packs
            )
        else:
            on_server = local is not None and local.has_safetensors
        return BenchmarkSettings(
            repo=row["repo"],
            revision=row["revision"] or "main",
            gpu_index=row["gpu_index"],
            context=row["context"],
            gpu_share=row["gpu_share"] or 0.0,
            choice=SessionChoice(
                engine,
                backend or "",
                model_file or "",
                row["sessions"] or self.ai_users(),
                row["image"] or "",
                bool(row["mtp"]),  # not kept for older benchmarks: it was off
            ),
            missing=tuple(missing),
            on_server=on_server,
        )

    def save_ai_choice(self, actor: str, repo: str, choice: SessionChoice) -> None:
        """Make the settings of a session the AI settings, so later starts use them too.

        Args:
            actor: Name recorded in the audit log.
            repo: The downloaded model.
            choice: Engine, backend, GGUF file and sessions.

        Raises:
            ValidationError: When the model or its GGUF file is not on the server.
        """
        model = self._local_model(repo)
        if choice.engine in FILE_ENGINES and choice.model_file:
            # The folder can keep other quants: a start from the AI page loads this one.
            model.choose_gguf(model.gguf_named(choice.model_file).name)
        values: dict[str, Any] = {"ai_engine": choice.engine}
        if self.desktops.gpu_vendor().value == "amd" and choice.backend in AMD_BACKENDS:
            values["amd_backend"] = choice.backend
        self.update_settings(actor, values)
        self.db.set_setting("ai_users", str(choice.users))
        self.db.audit(actor, "ai.users", detail=str(choice.users))
        if choice.engine in mtp_mod.ENGINES:
            self.set_ai_mtp(actor, choice.mtp)

    def load_benchmark_settings(self, actor: str, bench_id: int) -> BenchmarkSettings:
        """Make a benchmark's settings the AI settings: the Load button (#130).

        It starts nothing, and a running model keeps running. The AI page then shows the values
        that are not AI settings (model, GPU, tokens, GPU share) in its form. A start uses the
        engine version of now, not the one of the benchmark.

        The GPU and the backend are checked also when the model's files are gone: without the check,
        an admin would download a large model and only then get the refusal. In that case nothing
        changes, so there is no audit entry; the download has its own.

        Args:
            actor: Name recorded in the audit log.
            bench_id: The benchmark.

        Returns:
            The settings. When the model's files are not on the server, nothing was changed.

        Raises:
            ValidationError: While autotune or a benchmark waits or runs, or when the settings
                don't suit this server.
        """
        self._refuse_active_autotune()
        if self.db.scalar(f"SELECT count(*) FROM benchmarks WHERE status IN {BENCH_ACTIVE!r}"):
            raise ValidationError(
                "A benchmark is waiting or running and uses the AI settings. Wait for it, or "
                "cancel it."
            )
        wanted = self.benchmark_settings(bench_id)
        choice = wanted.choice
        if wanted.gpu_index not in {gpu.index for gpu in self._ai_gpus(choice.engine)}:
            raise ValidationError(f"GPU {wanted.gpu_index} of the benchmark is not in this server.")
        vendor = self.desktops.gpu_vendor().value
        if choice.engine == "llamacpp" and choice.backend not in autotune_mod.LLAMACPP_BACKENDS.get(
            vendor, ()
        ):
            raise ValidationError(
                f"The benchmark used {autotune_mod.BACKEND_LABELS.get(choice.backend, 'llama.cpp')}"
                ", which does not work with the GPU of this server."
            )
        if wanted.on_server:
            self.save_ai_choice(actor, wanted.repo, choice)
            self.db.audit(actor, "ai.benchmark.load", wanted.repo, str(bench_id))
        return wanted

    def latest_benchmarks(self) -> dict[str, list[dict[str, Any]]]:
        """Return each model's latest finished result per suite (for the headline).

        Returns:
            Rows by model id, one per suite.
        """
        latest: dict[str, list[dict[str, Any]]] = {}
        rows = self.db.all(
            "SELECT * FROM benchmarks WHERE status = 'done' ORDER BY finished_at DESC"
        )
        for row in rows:
            entries = latest.setdefault(row["repo"], [])
            if all(entry["suite"] != row["suite"] for entry in entries):
                entries.append(row | {"suite_label": SUITES[row["suite"]].label})
        return latest

    # --- AI autotune (#122, ADR 0053) ---------------------------------------------------------

    def autotune_facts(self) -> autotune_mod.Facts:
        """Read what an autotune plan depends on: the GPU, host memory, disk, past speeds.

        The system memory of the model that runs now counts as free: autotune stops it first.

        Returns:
            The facts. The GPU is the one with the most memory, as for the AI session.
        """
        stats = self.gpus.stats()
        best = max(stats, key=lambda gpu: gpu.mem_total) if stats else None
        gpu = (
            fit_mod.Gpu(best.name, float(best.mem_total), float(best.mem_total - best.mem_used))
            if best
            else None
        )
        downloads = self.db.one(
            "SELECT sum(bytes_total) AS bytes, "
            "sum(extract(epoch FROM finished_at - started_at)) AS seconds FROM ("
            "SELECT bytes_total, started_at, finished_at FROM model_downloads "
            "WHERE status = 'done' AND bytes_total > ? AND started_at IS NOT NULL "
            "AND finished_at > started_at ORDER BY id DESC LIMIT 5) AS recent",
            [1024**3],
        )
        speed = autotune_mod.DOWNLOAD_BYTES_PER_SECOND
        if downloads and downloads["bytes"] and downloads["seconds"]:
            speed = float(downloads["bytes"]) / float(downloads["seconds"])
        humaneval = self.db.scalar(
            "SELECT avg(seconds) FROM (SELECT extract(epoch FROM finished_at - started_at) "
            "AS seconds FROM benchmarks WHERE suite = 'humaneval' AND status = 'done' "
            "AND finished_at > started_at ORDER BY id DESC LIMIT 5) AS recent"
        )
        host_free = self.host_free()
        if host_free is not None:
            host_free += self.ai.host_memory() or 0
        vendor = self.desktops.gpu_vendor().value
        return autotune_mod.Facts(
            vendor=vendor,
            gpu=gpu,
            host_free=host_free,
            disk_free=float(self.models.space().free),
            download_speed=speed,
            humaneval_seconds=float(humaneval) if humaneval else autotune_mod.HUMANEVAL_SECONDS,
            gpu_target=self.gpus.amd_target(best.index) if best and vendor == "amd" else "",
        )

    def _autotune_candidates(self, info: RepoInfo) -> list[autotune_mod.Candidate]:
        """List the files of a repository that an engine can load, and which are on the server.

        Args:
            info: The inspected repository.

        Returns:
            One candidate for each GGUF quant, one for the safetensors weights, and one for each
            file of Basalt and Radiance, also from the repositories that we know for this model.
        """
        local = next((m for m in self.models.models() if m.repo == info.repo), None)
        local_names = {model.name for model in local.ggufs} if local else set()
        found = [
            autotune_mod.Candidate(
                model.quant or model.name,
                model.name,
                model.bytes,
                local=model.name in local_names,
            )
            for model in info.gguf
        ]
        if info.has_safetensors:
            weights = sum(size for path, size in info.files if path.endswith(".safetensors"))
            found.append(
                autotune_mod.Candidate(
                    autotune_mod.SAFETENSORS,
                    "",
                    weights,
                    local=bool(local and local.has_safetensors),
                )
            )
        return found + self._autotune_packs(info)

    def _autotune_packs(self, info: RepoInfo) -> list[autotune_mod.Candidate]:
        """List the files of Basalt and Radiance for a model.

        Args:
            info: The inspected repository.

        Returns:
            For each engine: the files of the repository itself, else those of the repository
            that we know for the model, when this server's GPU can run them.
        """
        found = []
        for engine, module in models_mod.PACK_MODULES.items():
            source, prefix = info, ""
            if not any(models_mod.pack_engine(pack.name) == engine for pack in info.packs):
                known = module.known_packs(info.repo)
                if known is None or autotune_mod.pack_refusal(engine, self.autotune_facts()):
                    continue
                repo, prefix = known
                try:
                    source = self.inspect_model(repo)
                except ValidationError as exc:
                    log.warning("autotune plans without %s: %s", ENGINE_NAMES[engine], exc)
                    continue
            local = next((m for m in self.models.models() if m.repo == source.repo), None)
            names = {pack.name for pack in local.packs} if local else set()
            other = source.repo != info.repo
            found += [
                autotune_mod.Candidate(
                    pack.quant or pack.name,
                    pack.name,
                    pack.bytes,
                    local=pack.name in names,
                    repo=source.repo if other else "",
                    revision=source.revision if other else "",
                )
                for pack in source.packs
                if pack.name.startswith(prefix) and models_mod.pack_engine(pack.name) == engine
            ]
        return found

    def _autotune_estimator(self, info: RepoInfo, sessions: int) -> autotune_mod.Estimator:
        """Return a function that estimates a candidate's GPU memory, as the AI session runs it.

        The attention shape is read from the first GGUF file only: every quant of a repository has
        the same layers, and llama.cpp's cache does not depend on the quant. The layout (experts,
        tensors read from disk) is read for each quant, once.

        Args:
            info: The inspected repository.
            sessions: Sessions at the same time.

        Returns:
            The estimator.
        """
        token = self.hf_token()
        shapes: dict[str, fit_mod.Shape | None] = {}
        layouts: dict[str, gguf_mod.Layout | None] = {}
        configs: dict[str, Any] = {}
        packs: dict[str, basalt.Pack | None] = {}

        def estimate(candidate: autotune_mod.Candidate, tokens: int) -> fit_mod.Estimate:
            if candidate.engine == "vllm":
                if "config" not in configs:
                    config = self.hub.config(info.repo, info.revision, token)
                    configs["config"] = config
                    configs["mtp"] = mtp_mod.vllm_can_draft(
                        self.desktops.gpu_vendor().value,
                        config,
                        lambda: self.hub.tensors(info, token),
                    )
                return fit_mod.estimate(
                    candidate.bytes,
                    configs["config"],
                    tokens,
                    seqs=sessions,
                    has_mtp=configs["mtp"],
                )
            if candidate.engine in models_mod.PACK_MODULES:
                if candidate.name not in packs:
                    packs[candidate.name] = self.hub.pack_facts(
                        candidate.repo or info.repo,
                        candidate.revision or info.revision,
                        candidate.name,
                        token,
                        sessions,
                    )
                return _pack_estimate(candidate.bytes, packs[candidate.name], tokens, sessions)
            if "shape" not in shapes:
                shapes["shape"] = self.hub.gguf_shape(
                    info.repo, info.revision, candidate.name, token, sessions
                )
            if candidate.name not in layouts:
                chosen = info.gguf_model(candidate.name)
                layouts[candidate.name] = self.hub.gguf_layout(
                    info.repo, info.revision, chosen.parts, token
                )
            layout = layouts[candidate.name]
            return fit_mod.estimate(
                candidate.bytes,
                None,
                tokens,
                shape=shapes["shape"],
                engine="llamacpp",
                experts=layout.experts if layout else 0,
                lazy=layout.lazy if layout else 0,
                contexts=sessions,
                has_mtp=bool(layout) and layout.mtp,
            )

        return estimate

    def plan_autotune(
        self,
        actor: str,
        task_type: str,
        sessions: Any,
        repo: str,
        priority: str = "quick",
        memory: str = "gpu",
        mtp: bool = False,
    ) -> int:
        """Make and save an autotune plan; it runs only when an admin approves it.

        Args:
            actor: Name recorded in the audit log.
            task_type: A key of ``autotune.TASK_TYPES``.
            sessions: Sessions at the same time.
            repo: The model (Hugging Face repository) as typed.
            priority: A key of ``autotune.PRIORITIES``.
            memory: A key of ``autotune.MEMORIES``.
            mtp: Draft with the MTP layers in each option whose engine and model can (#141).

        Returns:
            The run id. A plan without run steps can be shown, but not approved.

        Raises:
            ValidationError: For an unknown task type, priority or memory, sessions out of range,
                a model that can't be found, or while another autotune run is waiting or running.
        """
        if task_type not in autotune_mod.TASK_TYPES:
            raise ValidationError("Unknown task type.")
        if priority not in autotune_mod.PRIORITIES or memory not in autotune_mod.MEMORIES:
            raise ValidationError("Unknown priority or memory.")
        number = _int_in(sessions, MIN_USERS, MAX_USERS, "Sessions at the same time")
        self._refuse_active_autotune()
        info = self.inspect_model(repo)
        plan = autotune_mod.make_plan(
            task_type,
            number,
            info.repo,
            info.revision,
            self._autotune_candidates(info),
            self.autotune_facts(),
            self._autotune_estimator(info, number),
            priority,
            memory,
            mtp,
        )
        vendor = self.desktops.gpu_vendor().value
        with self.db.transaction():
            run_id = self.db.scalar(
                "INSERT INTO autotune_runs (repo, revision, task_type, sessions, status, skipped, "
                "created_by, priority, memory, mtp) "
                "VALUES (?, ?, ?, ?, 'planned', ?, ?, ?, ?, ?) "
                "RETURNING id",
                [
                    info.repo,
                    info.revision,
                    task_type,
                    number,
                    "\n".join(plan.skipped),
                    actor,
                    priority,
                    memory,
                    mtp,
                ],
            )
            for position, step in enumerate(plan.steps):
                option = step.option
                image = ""
                if option is not None:
                    image = engine_image(self.settings, option.engine, vendor, option.backend)
                self.db.execute(
                    "INSERT INTO autotune_steps (run_id, position, kind, text, seconds, bytes, "
                    "quant, model_file, engine, backend, image, tokens, sessions, host_bytes, "
                    "repo, revision, mtp) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        run_id,
                        position,
                        step.kind,
                        step.text,
                        step.seconds,
                        step.bytes,
                        step.quant,
                        step.model_file,
                        option.engine if option else "",
                        option.backend if option else "",
                        image,
                        option.tokens if option else None,
                        option.sessions if option else None,
                        option.host_bytes if option else 0,
                        step.repo,
                        step.revision,
                        option.mtp if option else False,
                    ],
                )
        detail = f"{task_type} sessions={number} priority={priority} memory={memory}"
        detail += " mtp" if mtp else ""
        self.db.audit(actor, "ai.autotune.plan", info.repo, detail)
        return run_id

    def _refuse_active_autotune(self, other_than: int | None = None) -> None:
        """Refuse while an autotune run is waiting or running: one runs at a time.

        Args:
            other_than: A run that does not count.

        Raises:
            ValidationError: When another run is waiting or running.
        """
        active = self.db.scalar(
            "SELECT id FROM autotune_runs WHERE status IN ('queued', 'running', 'cancelling') "
            "AND id <> ? LIMIT 1",
            [other_than or 0],
        )
        if active:
            raise ValidationError(
                f"Autotune run {active} is waiting or running. Wait for it, or cancel it."
            )

    def autotune_active(self) -> int | None:
        """Return the autotune run that is running now (or stopping), if any.

        Returns:
            Its id, or None.
        """
        return self.db.scalar(
            "SELECT id FROM autotune_runs WHERE status IN ('running', 'cancelling') LIMIT 1"
        )

    def _refuse_during_autotune(self) -> None:
        """Refuse a change of the AI session or the models while autotune runs.

        Raises:
            ValidationError: While a run is running.
        """
        active = self.autotune_active()
        if active:
            raise ValidationError(
                f"Autotune run {active} is running and uses the AI model. Wait for it, or "
                "cancel it."
            )

    def approve_autotune(self, actor: str, run_id: int) -> None:
        """Approve a plan: its steps then run, one after the other.

        Args:
            actor: Name recorded in the audit log.
            run_id: The run.

        Raises:
            ValidationError: For an unknown run, one that is not a plan, one without run steps,
                or while another run is waiting or running.
        """
        run = self.get_autotune(run_id)
        if run is None or run["status"] != "planned":
            raise ValidationError("Only a plan that has not run yet can be approved.")
        if not run["runs"]:
            raise ValidationError("The plan has no options to test.")
        self._refuse_active_autotune(run_id)
        self.db.execute(
            "UPDATE autotune_runs SET status = 'queued', approved_by = ? WHERE id = ? "
            "AND status = 'planned'",
            [actor, run_id],
        )
        self.db.audit(actor, "ai.autotune.approve", run["repo"], f"run={run_id}")
        self.autotune.wake()

    def cancel_autotune(self, actor: str, run_id: int) -> None:
        """Cancel a plan or a run; a running step stops, finished steps keep their results.

        Args:
            actor: Name recorded in the audit log.
            run_id: The run.

        Raises:
            ValidationError: When the run is already finished.
        """
        run = self.get_autotune(run_id)
        if run is None or run["status"] not in ("planned", "queued", "running"):
            raise ValidationError("Only a plan, or a run that is waiting or running, can stop.")
        status = "cancelling" if run["status"] == "running" else "cancelled"
        self.db.execute(
            "UPDATE autotune_runs SET status = ?, finished_at = CASE WHEN ? = 'cancelled' "
            "THEN now() ELSE finished_at END WHERE id = ?",
            [status, status, run_id],
        )
        if status == "cancelled":
            self.db.execute(
                "UPDATE autotune_steps SET status = 'cancelled' WHERE run_id = ? "
                "AND status = 'planned'",
                [run_id],
            )
        self.db.audit(actor, "ai.autotune.cancel", run["repo"], f"run={run_id}")
        self.autotune.wake()

    def get_autotune(self, run_id: int) -> dict[str, Any] | None:
        """Return an autotune run with its steps and the size of its plan.

        Args:
            run_id: The run.

        Returns:
            The run's row, with ``steps`` (rows, in order), ``skipped`` as a list, ``runs``,
            ``download_bytes``, ``seconds`` and ``summary`` (e.g. "4 runs, 48 GB download,
            >90 min"); None for an unknown run.
        """
        run = self.db.one("SELECT * FROM autotune_runs WHERE id = ?", [run_id])
        if run is None:
            return None
        steps = self.db.all(
            "SELECT * FROM autotune_steps WHERE run_id = ? ORDER BY position", [run_id]
        )
        runs = sum(1 for step in steps if step["kind"] == "run")
        to_run = sum(1 for step in steps if step["kind"] == "run" and step["status"] == "planned")
        download = sum(step["bytes"] for step in steps if step["kind"] == "download")
        seconds = sum(step["seconds"] for step in steps)
        return run | {
            "steps": steps,
            "skipped": [line for line in run["skipped"].split("\n") if line],
            "runs": runs,
            "download_bytes": download,
            "seconds": seconds,
            "summary": autotune_mod.summary_text(to_run, download, seconds),
            "took_seconds": (
                (run["finished_at"] - run["started_at"]).total_seconds()
                if run["finished_at"] and run["started_at"]
                else None
            ),
            "task_label": autotune_mod.TASK_TYPES[run["task_type"]].label,
        }

    def _download_step(
        self, repo: str, revision: str, engine: str, model_file: str
    ) -> tuple[dict[str, Any], str]:
        """Plan the download of a model that a run used and that is no longer on the server.

        Args:
            repo: The model.
            revision: The commit it was used at.
            engine: ``vllm`` or ``llamacpp``.
            model_file: The GGUF file; "" for the safetensors weights.

        Returns:
            The step (``kind``, ``text``, ``seconds`` and ``bytes``), and the commit.

        Raises:
            ValidationError: When Hugging Face no longer has the model or the file.
        """
        info = self.hub.inspect(repo, revision, self.hf_token())
        if engine in FILE_ENGINES:
            chosen = info.gguf_model(model_file)
            size, name = chosen.bytes, chosen.quant or chosen.name
        else:
            size, name = info.total_bytes, autotune_mod.SAFETENSORS
        seconds = size / max(self.autotune_facts().download_speed, 1.0)
        text = (
            f"Download {repo} {name}: {autotune_mod.gb_text(size)} download, "
            f"{autotune_mod.time_text(seconds)}"
        )
        return {"kind": "download", "text": text, "seconds": seconds, "bytes": size}, info.revision

    def plan_use_settings(self, actor: str, step_id: int) -> int:
        """Plan to use the settings of a tested option again: "Use these settings".

        The plan is a small autotune run: download the quant when it is no longer on the server,
        then the finish step starts these settings. The tested step is
        copied with its results, so the finish step chooses it. The admin approves it as any plan.

        Args:
            actor: Name recorded in the audit log.
            step_id: A run step that passed its tests.

        Returns:
            The new run's id.

        Raises:
            ValidationError: For a step that did not pass, a model that Hugging Face no longer
                has, or while another run waits or runs.
        """
        step = self.db.one(
            "SELECT * FROM autotune_steps WHERE id = ? AND kind = 'run' AND status = 'done'",
            [step_id],
        )
        if step is None:
            raise ValidationError("Only an option that passed its tests can be used.")
        old = self.db.one("SELECT * FROM autotune_runs WHERE id = ?", [step["run_id"]])
        if step["repo"]:  # a pack's own repository: the new run is for that model
            old = old | {"repo": step["repo"], "revision": step["revision"]}
        self._refuse_active_autotune()
        local = next((m for m in self.models.models() if m.repo == old["repo"]), None)
        steps: list[dict[str, Any]] = []
        on_server = local is not None and (
            any(q.name == step["model_file"] for q in local.ggufs + local.packs)
            if step["engine"] in FILE_ENGINES
            else local.has_safetensors
        )
        if not on_server:
            download, _ = self._download_step(
                old["repo"], old["revision"], step["engine"], step["model_file"]
            )
            steps.append(download)
        steps.append({"kind": "run", "status": "done", "text": step["text"]})
        steps.append(
            {
                "kind": "finish",
                "text": "Start these settings.",
                "seconds": autotune_mod.FINISH_SECONDS,
            }
        )
        copied = (
            "quant, model_file, engine, backend, image, tokens, sessions, host_bytes, errors, "
            "first_word_seconds, session_tokens_per_second, total_tokens_per_second, gpu_bytes, "
            "host_used_bytes, benchmark_id, plus_score, mtp"
        )
        with self.db.transaction():
            run_id = self.db.scalar(
                "INSERT INTO autotune_runs (repo, revision, task_type, sessions, status, "
                "created_by, mtp) VALUES (?, ?, ?, ?, 'planned', ?, ?) RETURNING id",
                [
                    old["repo"],
                    old["revision"],
                    old["task_type"],
                    step["sessions"],
                    actor,
                    step["mtp"],
                ],
            )
            for position, new in enumerate(steps):
                if new["kind"] == "run":
                    self.db.execute(
                        f"INSERT INTO autotune_steps (run_id, position, kind, status, text, "
                        f"{copied}) SELECT ?, ?, 'run', 'done', text, {copied} "
                        "FROM autotune_steps WHERE id = ?",
                        [run_id, position, step_id],
                    )
                else:
                    self.db.execute(
                        "INSERT INTO autotune_steps (run_id, position, kind, text, seconds, bytes, "
                        "quant, model_file) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        [
                            run_id,
                            position,
                            new["kind"],
                            new["text"],
                            new.get("seconds", 0),
                            new.get("bytes", 0),
                            step["quant"] if new["kind"] == "download" else "",
                            step["model_file"] if new["kind"] == "download" else "",
                        ],
                    )
        self.db.audit(actor, "ai.autotune.use", old["repo"], f"step={step_id}")
        return run_id

    def list_autotunes(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return the latest autotune runs, newest first.

        Args:
            limit: How many.

        Returns:
            Their rows.
        """
        return self.db.all("SELECT * FROM autotune_runs ORDER BY id DESC LIMIT ?", [limit])

    def model_library(self) -> tuple[list[LocalModel], Space, list[dict[str, Any]]]:
        """Return what the AI page shows: downloaded models, disk space and downloads.

        Returns:
            The models (without those still downloading), the disk space and recent downloads.
        """
        downloads = self.downloads.recent()
        active = {row["repo"] for row in downloads if row["status"] in ("queued", "running")}
        models = [m for m in self.models.models() if m.repo not in active]
        return models, self.models.space(), downloads

    def set_limits(
        self, actor: str, user_id: int, cpus: float | str | None, mem_gb: float | str | None
    ) -> None:
        """Set a user's CPU and RAM limits.

        None/empty/0 means unlimited. They apply at the next start.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            cpus: CPU limit.
            mem_gb: RAM limit in GB.

        Raises:
            ValidationError: When the user no longer exists or the limits are not valid.
        """
        user = self._require_user(user_id)
        cpus_v, mem_v = _validate_limits(cpus, mem_gb)
        self.db.execute(
            "UPDATE users SET cpus = ?, mem_gb = ? WHERE id = ?", [cpus_v, mem_v, user_id]
        )
        self.db.audit(actor, "user.limits", user["name"], f"cpus={cpus_v} mem_gb={mem_v}")

    def set_quota(self, actor: str, user_id: int, quota_gb: Any) -> None:
        """Set the soft disk quota for a user's home folder (empty = none).

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            quota_gb: Quota in GB, or empty for none.

        Raises:
            ValidationError: When the user no longer exists or the quota is not valid.
        """
        user = self._require_user(user_id)
        quota = _parse_quota(quota_gb)
        self.db.execute("UPDATE users SET quota_gb = ? WHERE id = ?", [quota, user_id])
        self.db.audit(actor, "user.quota", user["name"], str(quota))

    def set_display_name(self, actor: str, user_id: int, display_name: str) -> None:
        """Change a user's display name.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            display_name: The new name (1–80 characters after trimming).

        Raises:
            ValidationError: When the user no longer exists or the name is empty or too long.
        """
        user = self._require_user(user_id)
        display_name = display_name.strip()
        if not display_name or len(display_name) > 80:
            raise ValidationError("The name must be 1–80 characters.")
        self.db.execute("UPDATE users SET display_name = ? WHERE id = ?", [display_name, user_id])
        self.db.audit(actor, "user.rename", user["name"], display_name)

    # --- file manager ------------------------------------------------------------------------

    def ensure_files(self, user_id: int, *, recreate: bool = False) -> list[str]:
        """Start (or recreate) the user's file manager.

        Returns warnings instead of raising. Does nothing for disabled users.

        Args:
            user_id: Id of the user.
            recreate: Recreate the file manager data and container even if they exist.

        Returns:
            Warnings; empty when all went well.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        if user["disabled"]:
            return []
        try:
            if recreate or not self._files_exists(user["name"]):
                self.hostops.create_files_data(user["name"], user["uid_gid"])
            self.files.ensure(user, groups_mod.groups_of(self.db, user_id), recreate=recreate)
        except docker.errors.DockerException as exc:
            log.exception("file manager for %s", user["name"])
            return [f"The web file manager could not be started: {exc}"]
        return []

    def _files_exists(self, name: str) -> bool:
        """Return whether the user's file manager container exists.

        Args:
            name: User name.

        Returns:
            True when the container exists.
        """
        try:
            self.client.containers.get(files_container_name(name))
        except docker.errors.NotFound:
            return False
        return True

    # --- environment variables -----------------------------------------------------------------

    def user_env(self, user_id: int) -> list[dict[str, Any]]:
        """Return a user's own environment variables, by name.

        Args:
            user_id: Id of the user.

        Returns:
            Rows with name, value and when they were last changed.
        """
        return self.db.all(
            "SELECT name, value, updated_at FROM user_env WHERE user_id = ? ORDER BY name",
            [user_id],
        )

    def user_env_values(self, user_id: int) -> dict[str, str]:
        """Return a user's own environment variables as a mapping.

        Args:
            user_id: Id of the user.

        Returns:
            Value by name.
        """
        return {row["name"]: row["value"] for row in self.user_env(user_id)}

    def set_user_env(
        self, actor: str, user_id: int, name: str, value: str, old_name: str | None = None
    ) -> str:
        """Add or change one of a user's environment variables.

        The value is not written to the audit log: it may be a password or a token.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            name: The variable's name.
            value: Its value.
            old_name: The name it had, when an existing variable is renamed.

        Returns:
            The stored name.

        Raises:
            ValidationError: When the user no longer exists, the name or value is not allowed,
                the name is taken, or there are too many variables.
        """
        user = self._require_user(user_id)
        name = userenv.validate_name(name)
        value = userenv.validate_value(value)
        with self.db.transaction():
            names = {row["name"] for row in self.user_env(user_id)}
            if old_name is not None and old_name not in names:
                raise ValidationError(f"{old_name} no longer exists.")
            if name in names and name != old_name:
                raise ValidationError(f"You already have a variable called {name}.")
            if name not in names and old_name is None and len(names) >= userenv.MAX_VARS:
                raise ValidationError(f"You can have at most {userenv.MAX_VARS} variables.")
            if old_name is not None:
                self.db.execute(
                    "DELETE FROM user_env WHERE user_id = ? AND name = ?", [user_id, old_name]
                )
            self.db.execute(
                "INSERT INTO user_env (user_id, name, value, updated_at) "
                "VALUES (?, ?, ?, localtimestamp) ON CONFLICT (user_id, name) "
                "DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                [user_id, name, value],
            )
        renamed = f" (was {old_name})" if old_name not in (None, name) else ""
        self.db.audit(actor, "env.set", user["name"], name + renamed)
        return name

    def remove_user_env(self, actor: str, user_id: int, name: str) -> None:
        """Remove one of a user's environment variables.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            name: The variable's name.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        self.db.execute("DELETE FROM user_env WHERE user_id = ? AND name = ?", [user_id, name])
        self.db.audit(actor, "env.remove", user["name"], name)

    def env_restart_needed(self, user_id: int) -> bool:
        """Return whether the running desktop has other environment variables than saved.

        Args:
            user_id: Id of the user.

        Returns:
            True when the desktop runs and was started with different variables.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        try:
            container = self.client.containers.get(container_name(user["name"]))
        except docker.errors.NotFound:
            return False
        started = container.labels.get(userenv.LABEL_ENV, userenv.env_hash({}))
        return started != userenv.env_hash(self.user_env_values(user_id))

    # --- SSH keys ----------------------------------------------------------------------------

    def ssh_keys(self, user_id: int) -> list[dict[str, Any]]:
        """Return a user's SSH public keys, oldest first.

        Args:
            user_id: Id of the user.

        Returns:
            Key rows with id, label, fingerprint, public key and when it was added.
        """
        return self.db.all(
            "SELECT id, label, fingerprint, pubkey, added_at FROM ssh_keys "
            "WHERE user_id = ? ORDER BY added_at",
            [user_id],
        )

    def add_ssh_key(self, actor: str, user_id: int, label: str, text: str) -> dict[str, Any]:
        """Add an SSH public key to a user.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            label: Label for the key.
            text: The public key line as pasted.

        Returns:
            The stored ``label`` and the key's ``fingerprint``.

        Raises:
            ValidationError: When the key or label is not valid, the user has too many keys or
                already has this key.
        """
        user = self._require_user(user_id)
        key = ssh_mod.parse_public_key(text)
        label = ssh_mod.validate_label(label, key)
        with self.db.transaction():
            if len(self.ssh_keys(user_id)) >= ssh_mod.MAX_KEYS:
                raise ValidationError(f"You can add at most {ssh_mod.MAX_KEYS} keys.")
            if self.db.scalar(
                "SELECT count(*) FROM ssh_keys WHERE user_id = ? AND fingerprint = ?",
                [user_id, key.fingerprint],
            ):
                raise ValidationError("You have already added this key.")
            self.db.execute(
                "INSERT INTO ssh_keys (user_id, label, pubkey, fingerprint) VALUES (?, ?, ?, ?)",
                [user_id, label, key.line, key.fingerprint],
            )
        self.db.audit(actor, "ssh.key.add", user["name"], f"{label} {key.fingerprint}")
        return {"label": label, "fingerprint": key.fingerprint}

    def remove_ssh_key(self, actor: str, user_id: int, key_id: int) -> None:
        """Remove one of a user's SSH keys.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            key_id: Id of the key.

        Raises:
            ValidationError: When the user or the key no longer exists.
        """
        user = self._require_user(user_id)
        row = self.db.one("SELECT * FROM ssh_keys WHERE id = ? AND user_id = ?", [key_id, user_id])
        if row is None:
            raise ValidationError("That key no longer exists.")
        self.db.execute("DELETE FROM ssh_keys WHERE id = ?", [key_id])
        detail = f"{row['label']} {row['fingerprint']}"
        self.db.audit(actor, "ssh.key.remove", user["name"], detail)

    def _ssh_access(self, user: dict[str, Any]) -> SshAccess:
        """Build the SSH gateway settings for starting a user's desktop.

        Args:
            user: The user row.

        Returns:
            The sshpiper labels for the user's keys and the path of the upstream public key.
        """
        private, _ = ssh_mod.ensure_upstream_key(self.settings.state_dir, user["name"])
        keys = [k["pubkey"] for k in self.ssh_keys(user["id"])]
        return SshAccess(
            ssh_mod.sshpiper_labels(user["name"], keys, private),
            self.settings.state_dir / "ssh" / f"{user['name']}.pub",
        )

    def ssh_restart_needed(self, user_id: int) -> bool:
        """Return whether the desktop needs a restart for SSH key changes.

        Args:
            user_id: Id of the user.

        Returns:
            True when the running desktop has other SSH keys than the user has now.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        try:
            container = self.client.containers.get(container_name(user["name"]))
        except docker.errors.NotFound:
            return False
        running = container.labels.get("sshpiper.authorized_keys")
        if running is None:
            return False
        keys = [k["pubkey"] for k in self.ssh_keys(user_id)]
        wanted = ssh_mod.sshpiper_labels(user["name"], keys, "")["sshpiper.authorized_keys"]
        return running != wanted

    def ssh_command(self, user_name: str) -> str:
        """Return the ``ssh`` command a user runs to reach their desktop.

        Args:
            user_name: User name.

        Returns:
            The command line with the SSH port and public host name.
        """
        return f"ssh -p {self.settings.ssh_port} {user_name}@{self.public_hostname()}"

    # --- groups ------------------------------------------------------------------------------

    def list_groups(self) -> list[dict[str, Any]]:
        """Return all groups.

        Returns:
            Group rows.
        """
        return groups_mod.list_groups(self.db)

    def groups_of(self, user_id: int) -> list[dict[str, Any]]:
        """Return the groups a user is a member of.

        Args:
            user_id: Id of the user.

        Returns:
            Group rows.
        """
        return groups_mod.groups_of(self.db, user_id)

    def group_members(self, group_id: int) -> list[dict[str, Any]]:
        """Return the members of a group.

        Args:
            group_id: Id of the group.

        Returns:
            User rows of the members.
        """
        return groups_mod.members(self.db, group_id)

    def create_group(
        self, actor: str, name: str, description: str = "", quota_gb: Any = None
    ) -> Result:
        """Create a group with its shared folder, and update Samba.

        Args:
            actor: Name recorded in the audit log.
            name: Group name.
            description: Free-text description.
            quota_gb: Soft quota in GB, or empty for none.

        Returns:
            Warnings about the folder or Samba.

        Raises:
            ValidationError: When the name or quota is not valid.
        """
        quota = _parse_quota(quota_gb)
        group = groups_mod.insert_group(self.db, name, description, quota)
        self.db.audit(actor, "group.create", group["name"], f"gid={group['gid']}")
        result = Result()
        try:
            self.hostops.create_group_dir(group["name"], group["gid"])
        except docker.errors.DockerException as exc:
            result.warnings.append(f"The group folder could not be created: {exc}")
        result.warnings += self._sync_samba()
        return result

    def set_group_quota(self, actor: str, group_id: int, quota_gb: Any) -> None:
        """Set the soft disk quota of a group folder (empty = none).

        Args:
            actor: Name recorded in the audit log.
            group_id: Id of the group.
            quota_gb: Quota in GB, or empty for none.

        Raises:
            ValidationError: When the group no longer exists or the quota is not valid.
        """
        group = self._require_group(group_id)
        quota = _parse_quota(quota_gb)
        self.db.execute("UPDATE groups SET quota_gb = ? WHERE id = ?", [quota, group_id])
        self.db.audit(actor, "group.quota", group["name"], str(quota))

    def set_group_members(self, actor: str, group_id: int, user_ids: list[int]) -> Result:
        """Replace the member list of a group.

        Samba and file managers follow at once; running desktops see the change after a restart
        (the dashboard says so).

        Args:
            actor: Name recorded in the audit log.
            group_id: Id of the group.
            user_ids: Ids of all users who should be members.

        Returns:
            Warnings about Samba or file managers.

        Raises:
            ValidationError: When the group or some of the users no longer exist.
        """
        group = self._require_group(group_id)
        before = {m["id"] for m in groups_mod.members(self.db, group_id)}
        after = set(user_ids)
        names = {r["id"]: r["name"] for r in self.db.all("SELECT id, name FROM users")}
        if not after <= set(names):
            raise ValidationError("Some of those users no longer exist.")
        with self.db.transaction():
            self.db.execute("DELETE FROM group_members WHERE group_id = ?", [group_id])
            for uid in sorted(after):
                self.db.execute("INSERT INTO group_members VALUES (?, ?)", [group_id, uid])
        added, removed = after - before, before - after
        changes = [f"+{names[u]}" for u in sorted(added)]
        changes += [f"-{names.get(u, u)}" for u in sorted(removed)]
        self.db.audit(actor, "group.members", group["name"], " ".join(changes))
        result = Result()
        result.warnings += self._sync_samba()
        for uid in sorted(added | removed):
            result.warnings += self.ensure_files(uid, recreate=True)
        return result

    def delete_group(self, actor: str, group_id: int, delete_folder: bool = False) -> Result:
        """Delete a group and update Samba and the members' file managers.

        Args:
            actor: Name recorded in the audit log.
            group_id: Id of the group.
            delete_folder: Also remove the group folder; otherwise it is kept.

        Returns:
            Warnings, including where the folder was kept.

        Raises:
            ValidationError: When the group no longer exists.
        """
        group = self._require_group(group_id)
        member_ids = [m["id"] for m in groups_mod.members(self.db, group_id)]
        with self.db.transaction():
            self.db.execute("DELETE FROM group_members WHERE group_id = ?", [group_id])
            self.db.execute("DELETE FROM groups WHERE id = ?", [group_id])
            self.db.execute(
                "DELETE FROM disk_usage WHERE subject = 'group' AND name = ?", [group["name"]]
            )
        result = Result()
        result.warnings += self._sync_samba()
        for uid in member_ids:
            result.warnings += self.ensure_files(uid, recreate=True)
        folder = self.settings.groups_dir / group["name"]
        if delete_folder:
            try:
                self.hostops.remove_group_dir(group["name"])
            except docker.errors.DockerException as exc:
                result.warnings.append(f"The folder {folder} could not be removed: {exc}")
        else:
            result.warnings.append(f"The group folder was kept: {folder}")
        detail = "folder deleted" if delete_folder else "folder kept"
        self.db.audit(actor, "group.delete", group["name"], detail)
        return result

    def group_restart_needed(self, user_id: int) -> bool:
        """Return whether the desktop needs a restart for group changes.

        Args:
            user_id: Id of the user.

        Returns:
            True when the running desktop was started with other groups than the user has now.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        running = self.desktops.groups_in_use(user["name"])
        if running is None:
            return False
        return running != {g["name"] for g in groups_mod.groups_of(self.db, user_id)}

    def _require_group(self, group_id: int) -> dict[str, Any]:
        """Return a group row or fail.

        Args:
            group_id: Id of the group.

        Returns:
            The group row.

        Raises:
            ValidationError: When the group no longer exists.
        """
        group = groups_mod.get_group(self.db, group_id)
        if group is None:
            raise ValidationError("That group no longer exists.")
        return group

    def _sync_samba(self) -> list[str]:
        """Sync Samba users and shares with the database, turning failures into warnings.

        Returns:
            A warning when Samba was not updated; empty otherwise.
        """
        try:
            self.samba.sync(self.db)
        except (SambaError, docker.errors.DockerException) as exc:
            log.exception("samba sync")
            return [f"Windows file sharing (Samba) was not updated: {exc}"]
        return []

    # --- disk --------------------------------------------------------------------------------

    def disk_usage_for(self, user_id: int) -> DiskUsage:
        """Return the disk usage of a user's home folder.

        Args:
            user_id: Id of the user.

        Returns:
            The last measured usage and quota.

        Raises:
            ValidationError: When the user no longer exists.
        """
        return disk.usage_for_user(self.db, self._require_user(user_id))

    def disk_overview(self) -> tuple[list[DiskUsage], HostSpace]:
        """Return disk usage of all homes and group folders, and free host space.

        Returns:
            The usage rows and the space on the file system holding the data root.
        """
        return disk.all_usage(self.db), disk.host_space(self.settings.root)

    def measure_disk(self) -> int:
        """Measure disk usage of homes, group folders and scratch, and store it.

        Returns:
            The number of folders measured.
        """
        return disk.measure(self.db, self.hostops)

    def clean_scratch(self) -> int:
        """Remove scratch items older than the configured retention.

        Returns:
            The number of items removed.
        """
        days = int(self.db.get_setting("scratch_retention_days") or 30)
        removed = disk.clean_scratch(self.hostops, days)
        detail = f"{removed} item(s), older than {days} days"
        self.db.audit("system", "scratch.clean", detail=detail)
        return removed

    # --- settings ----------------------------------------------------------------------------

    def get_settings(self) -> dict[str, str]:
        """Return all stored settings.

        Returns:
            Setting values by key.
        """
        rows = self.db.all("SELECT key, value FROM settings")
        return {r["key"]: r["value"] for r in rows}

    def public_hostname(self) -> str:
        """Return the host name users connect to.

        Returns:
            The ``hostname`` setting, or the configured host name when it is not set.
        """
        return self.db.get_setting("hostname") or self.settings.hostname

    def update_settings(self, actor: str, values: dict[str, Any]) -> None:
        """Validate and store admin-editable settings (only the keys given).

        Args:
            actor: Name recorded in the audit log.
            values: New values by setting key.

        Raises:
            ValidationError: When a value is not valid.
        """
        clean: dict[str, str] = {}
        if "default_cpus" in values or "default_mem_gb" in values:
            cpus, mem = _validate_limits(values.get("default_cpus"), values.get("default_mem_gb"))
            clean["default_cpus"] = "" if cpus is None else f"{cpus:g}"
            clean["default_mem_gb"] = "" if mem is None else f"{mem:g}"
        if "default_quota_gb" in values:
            quota = users_mod.parse_limit(values["default_quota_gb"])
            clean["default_quota_gb"] = "" if quota is None else f"{quota:g}"
        if "scratch_retention_days" in values:
            days = _int_in(values["scratch_retention_days"], 1, 3650, "Scratch retention")
            clean["scratch_retention_days"] = str(days)
        if "gpu_vendor" in values:
            if values["gpu_vendor"] not in GPU_VENDORS:
                raise ValidationError("Unknown GPU vendor.")
            clean["gpu_vendor"] = values["gpu_vendor"]
        if "ai_engine" in values:
            if values["ai_engine"] not in AI_ENGINES:
                raise ValidationError("Unknown AI engine.")
            clean["ai_engine"] = values["ai_engine"]
        if "amd_backend" in values:
            if values["amd_backend"] not in AMD_BACKENDS:
                raise ValidationError("Unknown llama.cpp backend for AMD.")
            clean["amd_backend"] = values["amd_backend"]
        if "hostname" in values:
            host = str(values["hostname"]).strip().lower()
            if not HOSTNAME_RE.fullmatch(host):
                raise ValidationError("The host name may contain letters, digits, dots and '-'.")
            clean["hostname"] = host
        vendor_changed = "gpu_vendor" in clean and clean["gpu_vendor"] != self.db.get_setting(
            "gpu_vendor"
        )
        with self.db.transaction():
            for key, value in clean.items():
                self.db.set_setting(key, value)
        detail = ", ".join(f"{k}={v}" for k, v in clean.items())
        self.db.audit(actor, "settings.update", detail=detail)
        if vendor_changed:
            # The images carry the vendor's packages (Intel's compute runtime); users' images
            # follow their base image.
            for image in self.db.all("SELECT id FROM images WHERE status <> 'building'"):
                self.rebuild_image(actor, image["id"])
        if "scratch_retention_days" in clean:
            # Rewrites the scratch README with the new number of days.
            self.hostops.prepare_layout(os.getuid(), int(clean["scratch_retention_days"]))

    # --- audit and metrics -------------------------------------------------------------------

    def audit_log(self, search: str = "", limit: int = 200) -> list[dict[str, Any]]:
        """Return audit entries, newest first.

        Args:
            search: Text to look for in actor, action, target or detail; empty for all.
            limit: Maximum number of entries.

        Returns:
            Audit rows.
        """
        like = f"%{search.strip()}%"
        return self.db.all(
            "SELECT * FROM audit WHERE ? = '%%' OR actor ILIKE ? OR action ILIKE ? "
            "OR target ILIKE ? OR detail ILIKE ? ORDER BY ts DESC, id DESC LIMIT ?",
            [like, like, like, like, like, limit],
        )

    def _managed_ids(self) -> dict[str, str]:
        """Return full container ID → name of every OrbitalWindow container (one Docker call).

        Returns:
            Container names keyed by full container ID.
        """
        containers = self.client.containers.list(filters={"label": "ow.managed=true"}, sparse=True)
        return {c.id: c.attrs.get("Names", [c.id])[0].lstrip("/") for c in containers}

    def usage_all(self) -> dict[str, Usage]:
        """Return CPU/RAM per container name (empty if cAdvisor is unreachable).

        Returns:
            Usage keyed by container name.
        """
        return self.metrics.usage(self._managed_ids())

    def usage_for(self, name: str) -> Usage | None:
        """Return the CPU/RAM use of a user's desktop.

        Args:
            name: User name.

        Returns:
            The usage, or None when the desktop does not exist or has no data.
        """
        try:
            cid = self.client.containers.get(container_name(name)).id
        except docker.errors.NotFound:
            return None
        return self.metrics.usage({cid: container_name(name)}).get(container_name(name))

    def system_overview(self) -> list[dict[str, Any]]:
        """Return one row per user: desktop state, image, CPU/RAM use and limits.

        Returns:
            User rows with ``state``, ``cpu_cores`` and ``mem_bytes`` added.
        """
        states = self.desktops.states()
        usage = self.usage_all()
        rows = []
        for user in self.list_users():
            use = usage.get(container_name(user["name"]))
            rows.append(
                user
                | {
                    "state": states.get(user["name"], DesktopState.STOPPED).value,
                    "cpu_cores": use.cpu_cores if use else None,
                    "mem_bytes": use.mem_bytes if use else None,
                }
            )
        return rows

    # --- desktops ----------------------------------------------------------------------------

    def desktop_state(self, user_id: int) -> DesktopState:
        """Return the state of a user's desktop.

        A stopped desktop is reported as building while its desktop image or the user's software
        is being built for the first time.

        Args:
            user_id: Id of the user.

        Returns:
            The desktop state.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        state = self.desktops.state(user["name"])
        if state is DesktopState.STOPPED and user["image_id"] is not None:
            image = self.db.one("SELECT * FROM images WHERE id = ?", [user["image_id"]])
            if image and image["status"] == "building" and image["built_at"] is None:
                return DesktopState.BUILDING
            row = self.software.user_image(user_id)
            if (
                row
                and row["status"] in ("queued", "building")
                and not self._usable_user_image(user, row)
            ):
                return DesktopState.BUILDING
        return state

    @staticmethod
    def _usable_user_image(user: dict[str, Any], row: dict[str, Any] | None) -> bool:
        """Return whether a per-user image is built and based on the user's current desktop.

        Args:
            user: The user row.
            row: The user's per-user image row, or None.

        Returns:
            True when the per-user image can be used to start the desktop.
        """
        return bool(row and row["built_at"] and row["built_from_image_id"] == user["image_id"])

    def image_ref_for(self, user: dict[str, Any]) -> str:
        """Return the image a start uses.

        The per-user image if the user needs one, else the desktop.

        Args:
            user: The user row.

        Returns:
            The Docker image reference.

        Raises:
            DesktopError: When no usable desktop or per-user image is available yet.
        """
        if user["image_id"] is None:
            raise DesktopError("No desktop has been chosen yet.")
        image = self.db.one("SELECT * FROM images WHERE id = ?", [user["image_id"]])
        if image is None or not image["enabled"]:
            raise DesktopError("The chosen desktop is no longer available. Please pick another.")
        if image["built_at"] is None:
            raise DesktopError("The chosen desktop is still being prepared. Try again shortly.")
        if self.software.plan(user).hash is None:
            return image["image_ref"]
        row = self.software.user_image(user["id"])
        if self._usable_user_image(user, row):
            return row["image_ref"]  # type: ignore[index]
        if row and row["status"] in ("queued", "building"):
            raise DesktopError(
                "Your software is being installed. Your desktop can start when it is done."
            )
        raise DesktopError(
            "Your software has not been installed for this desktop yet. "
            "Press Apply in the Software section."
        )

    def restart_needed(self, user_id: int) -> bool:
        """Return whether the desktop needs a restart for software changes.

        Args:
            user_id: Id of the user.

        Returns:
            True when the running desktop was started with other software than it would get now.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        try:
            ref = self.image_ref_for(user)
            container = self.client.containers.get(container_name(user["name"]))
            current = self.client.images.get(ref).id
        except DesktopError, docker.errors.NotFound:
            return False
        active = {a.key for a in self.software.active_addons(user_id)}
        return container.image.id != current or active != self.desktops.addons_in_use(user["name"])

    def start_desktop(self, actor: str, user_id: int) -> None:
        """Start a user's desktop with their add-ons, groups and SSH access.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.

        Raises:
            ValidationError: When the user no longer exists.
            DesktopError: When the desktop cannot be started.
        """
        user = self._require_user(user_id)
        addons = self.software.active_addons(user_id)
        image_ref = self.image_ref_for(user)
        gui = self.db.scalar("SELECT gui FROM images WHERE id = ?", [user["image_id"]])
        self.desktops.start(
            user,
            image_ref,
            addons,
            groups_mod.groups_of(self.db, user_id),
            self._ssh_access(user) if any(a.key == ssh_mod.SSH_ADDON for a in addons) else None,
            self.user_env_values(user_id),
            gui=gui is not False,
        )
        self.db.audit(actor, "desktop.start", user["name"])

    def stop_desktop(self, actor: str, user_id: int, by_admin: bool = False) -> None:
        """Stop a user's desktop.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            by_admin: Mark the desktop as stopped by an administrator.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        self.desktops.stop(user)
        if by_admin:
            self.db.execute("UPDATE users SET stopped_by_admin = true WHERE id = ?", [user_id])
        self.db.audit(actor, "desktop.stop", user["name"], "by admin" if by_admin else "")

    def code_state(self, user_id: int) -> tuple[CodeState, str]:
        """Return the state of a user's VS Code.

        Args:
            user_id: Id of the user.

        Returns:
            The state and, when it failed, why.

        Raises:
            ValidationError: When the user no longer exists.
        """
        return self.code.state(self._require_user(user_id)["name"])

    def code_url(self, user_id: int) -> str:
        """Return the address of a user's VS Code.

        Args:
            user_id: Id of the user.

        Returns:
            ``/code/<user>/``.

        Raises:
            ValidationError: When the user no longer exists.
        """
        return code_path(self._require_user(user_id)["name"])

    def start_code(self, actor: str, user_id: int) -> None:
        """Start VS Code for a user (in the background; it builds its image on first use).

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.

        Raises:
            ValidationError: When the user no longer exists or is disabled.
        """
        user = self._require_user(user_id)
        if user["disabled"]:
            raise ValidationError("This account is disabled.")
        self.code.start(user, groups_mod.groups_of(self.db, user_id), self.user_env_values(user_id))
        self.db.audit(actor, "code.start", user["name"])

    def stop_code(self, actor: str, user_id: int) -> None:
        """Stop a user's VS Code (open files are saved by VS Code itself; settings stay).

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        self.code.stop(user["name"])
        self.db.audit(actor, "code.stop", user["name"])

    def open_terminal(self, actor: str, user_id: int, rows: int, cols: int) -> Terminal:
        """Connect to the terminal in the user's running desktop, starting it if needed.

        The terminal (a tmux session, as the desktop's user ``abc``) keeps running when the page
        closes. A desktop image without tmux gets a plain shell that ends with the page.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            rows: Terminal height in lines.
            cols: Terminal width in characters.

        Returns:
            The open connection; the caller closes it. ``tmux`` is False for a plain shell.

        Raises:
            ValidationError: When the user no longer exists.
            DesktopError: When the desktop is not running or the terminal can't start.
        """
        user = self._require_user(user_id)
        if self.desktops.state(user["name"]) is not DesktopState.RUNNING:
            raise DesktopError("Your desktop is not running. Start it from your dashboard.")
        target = desktop_shell(user["name"])
        try:
            started = terminal_mod.ensure_session(self.client, target, rows, cols)
        except RuntimeError as exc:
            raise DesktopError("The terminal could not start. Please try again.") from exc
        terminal = Terminal(self.client, target, tmux=started is not SessionStart.NO_TMUX)
        terminal.open(rows, cols)
        if started is SessionStart.STARTED:
            self.db.audit(actor, "terminal.start", user["name"])
        return terminal

    def terminal_running(self, user_id: int) -> bool:
        """Return whether the user's desktop has a terminal running.

        Args:
            user_id: Id of the user.

        Returns:
            True while the desktop runs a terminal session.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        if self.desktops.state(user["name"]) is not DesktopState.RUNNING:
            return False
        try:
            return terminal_mod.session_running(self.client, desktop_shell(user["name"]))
        except docker.errors.APIError:
            return False

    def stop_terminal(self, actor: str, user_id: int) -> None:
        """Stop the terminal in the user's desktop and every program started in it.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        with contextlib.suppress(docker.errors.APIError):
            terminal_mod.stop_session(self.client, desktop_shell(user["name"]))
        self.db.audit(actor, "terminal.stop", user["name"])

    def choose_image(self, actor: str, user_id: int, image_id: int) -> None:
        """Switch a user to another desktop image.

        Packages that do not exist for the new desktop are dropped, and a per-user build is
        queued when needed.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            image_id: Id of the desktop image.

        Raises:
            ValidationError: When the user no longer exists, the desktop is not available or the
                user's desktop is not stopped.
        """
        user = self._require_user(user_id)
        image = self.db.one("SELECT * FROM images WHERE id = ? AND enabled", [image_id])
        if image is None:
            raise ValidationError("That desktop is not available.")
        if self.desktops.state(user["name"]) is not DesktopState.STOPPED:
            raise ValidationError("Stop your desktop before choosing another one.")
        self.db.execute("UPDATE users SET image_id = ? WHERE id = ?", [image_id, user_id])
        self.db.audit(actor, "desktop.choose", user["name"], image["base_tag"])
        if not image["gui"] and ssh_mod.SSH_ADDON not in {
            a.key for a in self.software.active_addons(user_id)
        }:
            # Without a desktop, SSH is the main way in besides the browser terminal.
            try:
                self.software.set_addon(user_id, ssh_mod.SSH_ADDON, True)
            except ValidationError as exc:
                log.info("could not switch on SSH for %s: %s", user["name"], exc)
            else:
                detail = f"{ssh_mod.SSH_ADDON} (no desktop)"
                self.db.audit("system", "addon.on", user["name"], detail)
        # Packages may not exist for the new desktop; keep only those that do.
        dropped = self._drop_unknown_packages(user_id, image_id)
        if dropped:
            self.db.audit("system", "packages.drop", user["name"], " ".join(dropped))
        user = self._require_user(user_id)
        if self.software.plan(user).hash is not None and image["built_at"] is not None:
            self.builder.queue_user(user_id)

    def _drop_unknown_packages(self, user_id: int, image_id: int) -> list[str]:
        """Remove the user's packages that the desktop's package index does not know.

        Nothing is removed when the desktop has no package index.

        Args:
            user_id: Id of the user.
            image_id: Id of the desktop image.

        Returns:
            Names of the removed packages.
        """
        if not self.db.scalar("SELECT count(*) FROM pkg_index WHERE image_id = ?", [image_id]):
            return []
        rows = self.db.all(
            "SELECT p.name FROM user_packages p WHERE p.user_id = ? AND NOT EXISTS "
            "(SELECT 1 FROM pkg_index i WHERE i.image_id = ? AND i.name = p.name)",
            [user_id, image_id],
        )
        names = [r["name"] for r in rows]
        for name in names:
            self.software.remove_package(user_id, name)
        return names

    def enabled_images(self) -> list[dict[str, Any]]:
        """Return the enabled desktop images, sorted by label.

        Returns:
            Image rows.
        """
        return self.db.all("SELECT * FROM images WHERE enabled ORDER BY label")

    # --- software (add-ons and packages) -----------------------------------------------------

    def set_addon(self, actor: str, user_id: int, key: str, on: bool) -> None:
        """Switch an add-on on or off for a user.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            key: Add-on key.
            on: True to switch it on.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        self.software.set_addon(user_id, key, on)
        self.db.audit(actor, "addon.on" if on else "addon.off", user["name"], key)

    def add_package(self, actor: str, user_id: int, name: str) -> str:
        """Add a package to a user's software selection.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            name: Package name as typed.

        Returns:
            The package name as stored.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        name = self.software.add_package(user_id, user["image_id"], name)
        self.db.audit(actor, "package.add", user["name"], name)
        return name

    def remove_package(self, actor: str, user_id: int, name: str) -> None:
        """Remove a package from a user's software selection.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            name: Package name.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        self.software.remove_package(user_id, name)
        self.db.audit(actor, "package.remove", user["name"], name)

    def software_pending(self, user_id: int) -> bool:
        """Return whether the user's software selection needs a new build.

        Args:
            user_id: Id of the user.

        Returns:
            True when the add-on/package selection differs from the last good per-user image.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        if user["image_id"] is None:
            return False
        if self.software.plan(user).hash is None:
            return self.software.user_image(user_id) is not None
        return not self.software.up_to_date(user)

    def apply_software(self, actor: str, user_id: int) -> int | None:
        """Queue a per-user build if anything changed.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.

        Returns:
            The build id, or None when nothing changed.

        Raises:
            ValidationError: When the user no longer exists or the desktop is still being prepared.
        """
        user = self._require_user(user_id)
        if not self.software_pending(user_id):
            return None
        image = self.db.one("SELECT * FROM images WHERE id = ?", [user["image_id"]])
        if image is None or image["built_at"] is None:
            raise ValidationError("The chosen desktop is still being prepared. Try again shortly.")
        build_id = self.builder.queue_user(user_id)
        self.db.audit(actor, "software.apply", user["name"])
        return build_id

    def build_log(self, build_id: int) -> dict[str, Any] | None:
        """Return a build row, including its log.

        Args:
            build_id: Id of the build.

        Returns:
            The build row, or None when it does not exist.
        """
        return self.db.one("SELECT * FROM builds WHERE id = ?", [build_id])

    def _rebuild_users_of(self, image_id: int) -> None:
        """After a desktop is rebuilt, rebuild the per-user images built on it.

        Args:
            image_id: Id of the rebuilt desktop image.
        """
        for user in self.db.all("SELECT * FROM users WHERE image_id = ?", [image_id]):
            if self.software.plan(user).hash is not None:
                self.builder.queue_user(user["id"])

    # --- add-on administration ---------------------------------------------------------------

    def reload_addons(self, actor: str) -> list[str]:
        """Reload the add-on catalog and rebuild per-user images that changed.

        Args:
            actor: Name recorded in the audit log.

        Returns:
            One ``key: error`` line per add-on that failed to load.
        """
        catalog = self.software.reload()
        self.db.audit(actor, "addons.reload", detail=f"{len(catalog.addons)} ok, "
                      f"{len(catalog.errors)} with errors")  # fmt: skip
        self._rebuild_stale()
        return [f"{e.key}: {e.error}" for e in catalog.errors]

    def _rebuild_stale(self) -> None:
        """Rebuild per-user images whose add-ons changed (files edited, add-on disabled)."""
        for row in self.db.all("SELECT user_id FROM user_image WHERE built_at IS NOT NULL"):
            if self.software_pending(row["user_id"]):
                self.builder.queue_user(row["user_id"])

    def set_addon_enabled(self, actor: str, key: str, enabled: bool) -> None:
        """Enable or disable an add-on for everyone and rebuild affected images.

        Args:
            actor: Name recorded in the audit log.
            key: Add-on key.
            enabled: True to enable.
        """
        self.db.execute("UPDATE addon_settings SET enabled = ? WHERE key = ?", [enabled, key])
        self.db.audit(actor, "addon.enable" if enabled else "addon.disable", key)
        self._rebuild_stale()

    def set_addon_restricted(self, actor: str, key: str, restricted: bool | None) -> None:
        """Override whether an add-on needs a grant.

        Args:
            actor: Name recorded in the audit log.
            key: Add-on key.
            restricted: True or False to override, None to use the add-on's own setting.
        """
        self.db.execute(
            "UPDATE addon_settings SET restricted_override = ? WHERE key = ?", [restricted, key]
        )
        self.db.audit(actor, "addon.restricted", key, str(restricted))

    def grant_addon(self, actor: str, user_id: int, key: str) -> None:
        """Allow a user to use a restricted add-on.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            key: Add-on key.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        self.db.execute(
            "INSERT INTO addon_grants VALUES (?, ?) ON CONFLICT DO NOTHING", [user_id, key]
        )
        self.db.audit(actor, "addon.grant", user["name"], key)

    def revoke_addon(self, actor: str, user_id: int, key: str) -> Result:
        """Revoke a grant: switch the add-on off, and stop the desktop if it uses its mounts.

        Args:
            actor: Name recorded in the audit log.
            user_id: Id of the user.
            key: Add-on key.

        Returns:
            A warning when the desktop was stopped.

        Raises:
            ValidationError: When the user no longer exists.
        """
        user = self._require_user(user_id)
        result = Result()
        with self.db.transaction():
            self.db.execute(
                "DELETE FROM addon_grants WHERE user_id = ? AND key = ?", [user_id, key]
            )
            self.db.execute("DELETE FROM user_addons WHERE user_id = ? AND key = ?", [user_id, key])
        self.db.audit(actor, "addon.revoke", user["name"], key)
        addon = self.software.catalog.addons.get(key)
        if addon and addon.spec.mounts and key in self.desktops.addons_in_use(user["name"]):
            self.stop_desktop(actor, user_id, by_admin=True)
            result.warnings.append(f"The desktop of {user['name']} was stopped.")
        if self.software_pending(user_id):
            self.builder.queue_user(user_id)
        return result

    def grants(self, user_id: int) -> set[str]:
        """Return the restricted add-ons a user has been granted.

        Args:
            user_id: Id of the user.

        Returns:
            Add-on keys.
        """
        rows = self.db.all("SELECT key FROM addon_grants WHERE user_id = ?", [user_id])
        return {r["key"] for r in rows}

    # --- images ------------------------------------------------------------------------------

    def add_image(self, actor: str, base_tag: str, label: str | None = None) -> int:
        """Add a desktop image and queue its build.

        Args:
            actor: Name recorded in the audit log.
            base_tag: Image tag, for example ``ubuntu-xfce``.
            label: Display label; derived from the tag when empty.

        Returns:
            The id of the new image.

        Raises:
            ValidationError: When the tag is not valid or the desktop already exists.
        """
        base_tag = base_tag.strip()
        if not TAG_RE.fullmatch(base_tag):
            raise ValidationError("That is not a valid image tag (for example: ubuntu-xfce).")
        if self.db.one("SELECT id FROM images WHERE base_tag = ?", [base_tag]):
            raise ValidationError(f"The desktop '{base_tag}' already exists.")
        image_id = self.db.scalar(
            "INSERT INTO images (label, base_tag, image_ref) VALUES (?, ?, ?) RETURNING id",
            [(label or "").strip() or _label_for(base_tag), base_tag, desktop_image_ref(base_tag)],
        )
        self.db.audit(actor, "image.add", base_tag)
        self.builder.queue_base(image_id)
        return image_id

    def add_terminal_image(self, actor: str, image: str, label: str | None = None) -> int:
        """Add a terminal-only image (no desktop) and queue its build.

        Args:
            actor: Name recorded in the audit log.
            image: A LinuxServer image such as ``baseimage-ubuntu:noble``, or a full reference
                such as ``lscr.io/linuxserver/baseimage-ubuntu:noble``.
            label: Display label; derived from the image when empty.

        Returns:
            The id of the new image.

        Raises:
            ValidationError: When the reference is not valid or the image already exists.
        """
        ref = _image_reference(image)
        name = _terminal_name(ref)
        if self.db.one("SELECT id FROM images WHERE base_tag = ?", [name]):
            raise ValidationError(f"The image '{name}' already exists.")
        image_id = self.db.scalar(
            "INSERT INTO images (label, base_tag, image_ref, gui, base_image) "
            "VALUES (?, ?, ?, false, ?) RETURNING id",
            [
                (label or "").strip() or _label_for(name.removeprefix("baseimage-")),
                name,
                terminal_image_ref(name),
                ref,
            ],
        )
        self.db.audit(actor, "image.add", name, ref)
        self.builder.queue_base(image_id)
        return image_id

    def list_images(self) -> list[dict[str, Any]]:
        """Return all desktop images, sorted by label.

        Returns:
            Image rows with the number of ``users`` and indexed ``packages`` added.
        """
        return self.db.all(
            "SELECT i.*, (SELECT count(*) FROM users u WHERE u.image_id = i.id) AS users, "
            "(SELECT count(*) FROM pkg_index p WHERE p.image_id = i.id) AS packages "
            "FROM images i ORDER BY i.label"
        )

    def image_catalog(self) -> list[dict[str, Any]]:
        """Return the images that can be added, for the list on the Desktops page (#64).

        Returns:
            Dicts with ``name`` (what to type), ``description``, ``gui``, ``icon`` (logo URL) and
            ``added`` (already on this server).
        """
        added = {row["base_tag"] for row in self.db.all("SELECT base_tag FROM images")}
        return [
            {
                "name": image.name,
                "description": image.description,
                "gui": image.gui,
                "icon": image.icon,
                "added": (image.name if image.gui else _terminal_name(_image_reference(image.name)))
                in added,
            }
            for image in self.catalog.images()
        ]

    def rebuild_image(self, actor: str, image_id: int) -> int:
        """Queue a rebuild of a desktop image.

        Args:
            actor: Name recorded in the audit log.
            image_id: Id of the image.

        Returns:
            The build id.

        Raises:
            ValidationError: When the image no longer exists or is already being built.
        """
        image = self._require_image(image_id)
        if image["status"] == "building":
            raise ValidationError("This desktop is already being built.")
        self.db.audit(actor, "image.rebuild", image["base_tag"])
        return self.builder.queue_base(image_id)

    def set_image_enabled(self, actor: str, image_id: int, enabled: bool) -> None:
        """Enable or disable a desktop image for users to choose.

        Args:
            actor: Name recorded in the audit log.
            image_id: Id of the image.
            enabled: True to enable.

        Raises:
            ValidationError: When the image no longer exists.
        """
        image = self._require_image(image_id)
        self.db.execute("UPDATE images SET enabled = ? WHERE id = ?", [enabled, image_id])
        self.db.audit(actor, "image.enable" if enabled else "image.disable", image["base_tag"])

    def remove_image(self, actor: str, image_id: int) -> None:
        """Remove a desktop image that no user uses, including its Docker image.

        Args:
            actor: Name recorded in the audit log.
            image_id: Id of the image.

        Raises:
            ValidationError: When the image no longer exists, users still use it or it is being
                built.
        """
        image = self._require_image(image_id)
        if self.db.scalar("SELECT count(*) FROM users WHERE image_id = ?", [image_id]):
            raise ValidationError("Users still use this desktop. Move them to another one first.")
        if image["status"] == "building":
            raise ValidationError("Wait for the build to finish first.")
        with self.db.transaction():
            self.db.execute("DELETE FROM pkg_index WHERE image_id = ?", [image_id])
            self.db.execute("DELETE FROM images WHERE id = ?", [image_id])
        try:
            self.client.images.remove(image["image_ref"])
        except docker.errors.ImageNotFound:
            pass
        except docker.errors.APIError as exc:
            log.warning("could not remove %s: %s", image["image_ref"], exc)
        self.db.audit(actor, "image.remove", image["base_tag"])

    def _require_image(self, image_id: int) -> dict[str, Any]:
        """Return an image row or fail.

        Args:
            image_id: Id of the image.

        Returns:
            The image row.

        Raises:
            ValidationError: When the image no longer exists.
        """
        image = self.db.one("SELECT * FROM images WHERE id = ?", [image_id])
        if image is None:
            raise ValidationError("That desktop no longer exists.")
        return image


_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
HOSTNAME_RE = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(\.{_LABEL})*$")


def _parse_quota(value: Any) -> float | None:
    """Parse a quota in GB.

    Args:
        value: Quota as entered; empty for none.

    Returns:
        The quota, or None for none.

    Raises:
        ValidationError: When the value is not a number or is less than 1 GB.
    """
    try:
        quota = users_mod.parse_limit(value)
    except ValueError:
        raise ValidationError("The quota must be a number of GB (empty for none).") from None
    if quota is not None and quota < 1:
        raise ValidationError("The quota must be at least 1 GB (empty for none).")
    return quota


def _int_in(value: Any, low: int, high: int, what: str) -> int:
    """Parse a whole number within a range.

    Args:
        value: Value as entered; number fields give floats such as ``131072.0``.
        low: Smallest allowed number.
        high: Largest allowed number.
        what: Name of the value for error messages.

    Returns:
        The number.

    Raises:
        ValidationError: When the value is not a whole number or is out of range.
    """
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    try:
        number = int(str(value).strip())
    except ValueError:
        raise ValidationError(f"{what} must be a whole number.") from None
    if not low <= number <= high:
        raise ValidationError(f"{what} must be between {low} and {high}.")
    return number


def _validate_limits(cpus: Any, mem_gb: Any) -> tuple[float | None, float | None]:
    """Parse and check CPU and RAM limits.

    Args:
        cpus: CPU limit; empty for unlimited.
        mem_gb: RAM limit in GB; empty for unlimited.

    Returns:
        The CPU and RAM limits, each None for unlimited.

    Raises:
        ValidationError: When a limit is not a number, CPUs are outside 0.25 to the host's
            count, or RAM is below 2 GB.
    """
    try:
        cpus_v = users_mod.parse_limit(cpus)
        mem_v = users_mod.parse_limit(mem_gb)
    except ValueError:
        raise ValidationError("Limits must be numbers (leave empty for unlimited).") from None
    host_cpus = os.cpu_count() or 1
    if cpus_v is not None and not 0.25 <= cpus_v <= host_cpus:
        raise ValidationError(f"CPUs must be between 0.25 and {host_cpus} (this server).")
    if mem_v is not None and mem_v < 2:
        raise ValidationError("A desktop needs at least 2 GB of RAM.")
    return cpus_v, mem_v


LINUXSERVER = "lscr.io/linuxserver/"
REF_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,199}(:[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?$")


def _image_reference(text: str) -> str:
    """Return the full reference of an image an admin typed.

    A name without a registry or organisation is a LinuxServer image; a missing tag is
    ``latest``.

    Args:
        text: For example ``baseimage-ubuntu:noble`` or ``lscr.io/linuxserver/baseimage-ubuntu``.

    Returns:
        The full reference, for example ``lscr.io/linuxserver/baseimage-ubuntu:noble``.

    Raises:
        ValidationError: When it is not a valid image reference.
    """
    ref = text.strip()
    if not REF_RE.fullmatch(ref) or "//" in ref or ".." in ref:
        raise ValidationError(
            "That is not a valid image (for example: baseimage-ubuntu:noble or "
            "lscr.io/linuxserver/baseimage-fedora:42)."
        )
    if "/" not in ref:
        ref = LINUXSERVER + ref
    if ":" not in ref.rsplit("/", 1)[-1]:
        ref += ":latest"
    return ref


def _terminal_name(ref: str) -> str:
    """Return the short name of a terminal-only image, used as its tag and key.

    Args:
        ref: Full image reference.

    Returns:
        For example ``baseimage-ubuntu-noble`` for ``lscr.io/linuxserver/baseimage-ubuntu:noble``.

    Raises:
        ValidationError: When no valid name can be made from it.
    """
    repo, tag = ref.rsplit("/", 1)[-1].split(":", 1)
    name = re.sub(r"[^a-z0-9._-]+", "-", f"{repo}-{tag}".lower()).strip("-.")[:64]
    if not TAG_RE.fullmatch(name):
        raise ValidationError("That image name can't be used.")
    return name


def _label_for(base_tag: str) -> str:
    """Return a display label for an image tag: 'ubuntu-xfce' → 'Ubuntu XFCE'.

    Args:
        base_tag: Image tag.

    Returns:
        The label.
    """
    words = base_tag.replace("_", "-").split("-")
    return " ".join(w.upper() if len(w) <= 4 and w != "ubuntu" else w.capitalize() for w in words)
