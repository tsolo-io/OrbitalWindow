# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Service configuration, read from the environment (and ``deploy/.env`` via compose)."""

from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Process-level settings.

    Runtime knobs an admin can change live in the DB ``settings`` table instead.
    """

    model_config = SettingsConfigDict(env_prefix="OW_", extra="ignore")

    # Host data root. It is bind-mounted into the service at the *same* path, so paths we hand to
    # Docker for desktop mounts are valid on the host too.
    root: Path = Path("/srv/orbitalwindow")
    hostname: str = "localhost"
    tz: str = Field("Etc/UTC", validation_alias=AliasChoices("OW_TZ", "TZ"))
    admin_password: SecretStr | None = Field(
        None, validation_alias=AliasChoices("CONTROL_ADMIN_PASSWORD", "OW_ADMIN_PASSWORD")
    )
    admin_name: str = "admin"

    # PostgreSQL server (ADR 0046). The superuser's password is OW_DB_PASSWORD (deploy/.env).
    db_host: str = "ow-db"
    db_port: int = 5432
    db_user: str = "postgres"
    db_password: SecretStr | None = None
    db_name: str = "orbitalwindow"
    # The server's image; backups run pg_dump from it, so the versions always match.
    db_image: str = "postgres:18.6-alpine3.24"
    # Docker volumes a system backup copies (deploy/compose.yaml).
    ca_volume: str = "ow-traefik-ca"
    samba_volume: str = "ow-samba-lib"
    sshpiper_volume: str = "ow-sshpiper-keys"
    # A full URL instead (tests, development); only for OrbitalWindow's own database.
    database_url_override: SecretStr | None = Field(
        None, validation_alias=AliasChoices("OW_DATABASE_URL")
    )

    docker_host: str = Field(
        "tcp://socket-proxy-rw:2375", validation_alias=AliasChoices("OW_DOCKER_HOST", "DOCKER_HOST")
    )
    # Folder holding the desktop image build context (deploy/image), mounted read-only.
    image_context: Path = Path("/opt/orbitalwindow/image")
    # Add-on definitions (addons/), mounted read-only.
    addons_dir: Path = Path("/opt/orbitalwindow/addons")
    default_desktop: str = "ubuntu-xfce"
    webtop_repo: str = "lscr.io/linuxserver/webtop"

    # Names of the infrastructure containers OrbitalWindow talks to or wires up.
    traefik_container: str = "ow-traefik"
    service_container: str = "orbitalwindow"  # joins the chat network to fetch users' chat keys
    samba_container: str = "ow-samba"
    sshpiper_container: str = "ow-sshpiper"
    ssh_port: int = 2222  # the gateway's published port, shown to users
    # User help pages (docs/content/user), copied into the service image.
    help_dir: Path = Path("/opt/orbitalwindow/help")
    # Traefik middlewares defined by the compose stack (on the orbitalwindow service labels).
    auth_middleware: str = "ow-auth-desktop@docker"
    slash_middleware: str = "ow-desktop-slash@docker"
    entrypoint: str = "websecure"

    # cAdvisor serves its UI and API under --url_base_prefix (the path Traefik routes to it).
    cadvisor_url: str = "http://cadvisor:8080/admin/cadvisor"
    # Prometheus node-exporter on the host (installed by the admin), for the server status page.
    node_exporter_url: str = "http://host.docker.internal:9100/metrics"
    # GPU exporter for Intel GPUs (compose.intel.yaml sets it); empty: NVML (NVIDIA) or none.
    gpu_stats_url: str = ""
    # llmfit image for model suggestions; change the tag to follow llmfit releases.
    llmfit_image: str = "ghcr.io/alexsjones/llmfit:1.1.15"
    # vLLM image for the AI session (CUDA 13; tens of GB, pulled on first start).
    vllm_image: str = "vllm/vllm-openai:v0.30.0"
    # vLLM image for Intel GPUs (XPU; about 17 GB).
    vllm_intel_image: str = "vllm/vllm-openai-xpu:v0.30.0"
    # llama.cpp server images: <image>:server-<cuda|intel|rocm>-<build> (ADR 0039).
    llamacpp_image: str = "ghcr.io/ggml-org/llama.cpp"
    llamacpp_build: str = "v1.2.0"
    # Magnitude image (ADR 0055): one image for NVIDIA (CUDA) and AMD (Vulkan).
    magnitude_image: str = "magnitudedev/magnitude:0.3.50"
    # Basalt release (ADR 0056): its image is built on this server from the source.
    basalt_version: str = "v0.9.0"
    # Radiance image (ADR 0058), for AMD Radeon GPUs. The digest keeps the image that we tested.
    radiance_image: str = (
        "stilldeadcode/radiance:2.14.0"
        "@sha256:4ffffc0fc6415aedb17a276ee1eb28c2e49bb73b7756714040c02ae59ef571b2"
    )
    # code-server image that VS Code in the browser is built on (ADR 0040).
    code_server_image: str = "lscr.io/linuxserver/code-server:4.140.0-ls368"
    # Open WebUI image for the AI chat, served on its own port (it can't run under a path).
    openwebui_image: str = "ghcr.io/open-webui/open-webui:v0.11.4"
    # The LLM gateway (ADR 0045), pinned by digest: LiteLLM had a compromised release in 2026.
    litellm_image: str = (
        "ghcr.io/berriai/litellm-database:v1.106.6"
        "@sha256:7ef0e78fe00ad5ea7ea45666cc1d1f02cb7076aee69091543bf397de52db33ce"
    )
    # LiteLLM's own admin pages (usage, keys, models). Never routed by Traefik: reach them with an
    # SSH tunnel to the gateway on ow-ai; log in as admin with state/llm_gateway_master_key.
    llm_admin_ui: bool = False
    chat_port: int = 8443
    chat_entrypoint: str = "ai"

    cookie_secure: bool = True
    session_hours: int = 12
    min_password_length: int = 10
    login_max_failures: int = 5
    login_window_seconds: int = 300

    reconcile_seconds: int = 30
    listen_host: str = "0.0.0.0"
    listen_port: int = 8000

    @property
    def state_dir(self) -> Path:
        """Return the service state folder.

        Returns:
            ``<root>/state``.
        """
        return self.root / "state"

    def database_url(self, name: str | None = None) -> str:
        """Return the superuser's URL for a database on the PostgreSQL server.

        Args:
            name: Database name; OrbitalWindow's own (``db_name``) when None.

        Returns:
            ``postgresql://…``; ``OW_DATABASE_URL`` when set (then ``name`` is ignored).
        """
        if self.database_url_override:
            return self.database_url_override.get_secret_value()
        password = self.db_password.get_secret_value() if self.db_password else ""
        return (
            f"postgresql://{quote(self.db_user, safe='')}:{quote(password, safe='')}"
            f"@{self.db_host}:{self.db_port}/{name or self.db_name}"
        )

    @property
    def secret_path(self) -> Path:
        """Return the path of the session signing key.

        Returns:
            ``<state_dir>/secret.key``.
        """
        return self.state_dir / "secret.key"

    @property
    def hf_token_path(self) -> Path:
        """Return the file holding the Hugging Face token.

        Returns:
            ``<state_dir>/hf_token``.
        """
        return self.state_dir / "hf_token"

    @property
    def ai_api_key_path(self) -> Path:
        """Return the file holding the AI session's API key.

        Returns:
            ``<state_dir>/ai_api_key``.
        """
        return self.state_dir / "ai_api_key"

    @property
    def chat_data_dir(self) -> Path:
        """Return Open WebUI's data folder (its database: users, chats, API keys).

        Returns:
            ``<state_dir>/openwebui``.
        """
        return self.state_dir / "openwebui"

    @property
    def models_dir(self) -> Path:
        """Return the folder downloaded models are kept in.

        Returns:
            ``<root>/shared/models``.
        """
        return self.root / "shared" / "models"

    @property
    def users_dir(self) -> Path:
        """Return the folder holding the users' homes.

        Returns:
            ``<root>/users``.
        """
        return self.root / "users"

    @property
    def groups_dir(self) -> Path:
        """Return the folder holding the group folders.

        Returns:
            ``<root>/groups``.
        """
        return self.root / "groups"

    @property
    def shared_dir(self) -> Path:
        """Return the shared folder (data and scratch).

        Returns:
            ``<root>/shared``.
        """
        return self.root / "shared"

    @property
    def samba_state_dir(self) -> Path:
        """Return the folder for the Samba state (``users.json``).

        Returns:
            ``<state_dir>/samba``.
        """
        return self.state_dir / "samba"


@lru_cache
def get_settings() -> Settings:
    """Return the settings, read from the environment once and then cached.

    Returns:
        The process-level settings.
    """
    return Settings()
