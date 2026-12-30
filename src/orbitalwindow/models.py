# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Model library: Hugging Face models downloaded to ``$OW_ROOT/shared/models/<org>/<name>``.

Each model is a plain folder (``hf download --local-dir``), not the Hub cache: its size is one
walk, deleting it is one ``rmtree``, and vLLM or Python code load it by path. Only the files an
inference engine needs are downloaded (``INCLUDE``); duplicate original checkpoints are skipped.
For llama.cpp, a GGUF repository is downloaded as one chosen file (one quantisation) per folder.
"""

import contextlib
import fnmatch
import json
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2

from . import basalt as basalt_mod
from . import gguf as gguf_mod
from . import mtp as mtp_mod
from . import radiance as radiance_mod
from .fit import Shape
from .gguf import GgufModel
from .users import ValidationError

HUB_URL = "https://huggingface.co"
GGUF_RANGE = 4 << 20  # bytes of a GGUF file fetched at a time to read its metadata
INCLUDE = ("*.json", "*.safetensors", "*.txt", "*.model", "*.tiktoken", "*.jinja")
EXCLUDE = ("original/*",)
# Folder hf keeps resume metadata in, inside each model folder.
HF_META_DIR = ".cache"
# Names the GGUF file to load when a model folder holds more than one quant: autotune keeps the
# quants that were on the server before, next to the one it chose (#122).
QUANT_MARKER = ".ow-quant"
NAME_PART = r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}"
REPO_RE = re.compile(rf"^{NAME_PART}/{NAME_PART}$")
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
# The engines with their own file format, and the module that reads it.
PACK_MODULES = {"basalt": basalt_mod, "radiance": radiance_mod}
PACK_SUFFIXES = tuple(module.SUFFIX for module in PACK_MODULES.values())
REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$")
TOKEN_RE = re.compile(r"^hf_[A-Za-z0-9]{20,100}$")


def pack_engine(name: str) -> str:
    """Return the engine that a model file in an engine's own format is for.

    Args:
        name: The file.

    Returns:
        ``basalt`` or ``radiance``; "" for another file.
    """
    return next((e for e, module in PACK_MODULES.items() if name.endswith(module.SUFFIX)), "")


def find_packs(files: list[tuple[str, int]]) -> list[GgufModel]:
    """List the packs of every engine in a repository or folder.

    Args:
        files: (path, bytes) of the files.

    Returns:
        One model per pack, smallest first.
    """
    found = [pack for module in PACK_MODULES.values() for pack in module.packs(files)]
    return sorted(found, key=lambda pack: (pack.bytes, pack.name))


def read_pack_file(path: Path, seqs: int) -> basalt_mod.Pack | None:
    """Read the facts of a pack on this server.

    Args:
        path: The pack (its first part).
        seqs: Requests served at the same time.

    Returns:
        The facts, or None when they can't be read.
    """
    return PACK_MODULES[pack_engine(path.name)].read_file(str(path), seqs)


def validate_repo(repo: str) -> str:
    """Check a Hugging Face model id.

    Args:
        repo: The id as typed, e.g. ``Qwen/Qwen3-8B`` (surrounding spaces are ignored).

    Returns:
        The stripped id.

    Raises:
        ValidationError: If it is not of the form ``<organisation>/<model>``.
    """
    repo = repo.strip()
    if not REPO_RE.fullmatch(repo) or ".." in repo:
        raise ValidationError(
            "Enter a Hugging Face model id like Qwen/Qwen3-8B (organisation/model)."
        )
    return repo


def validate_revision(revision: str) -> str:
    """Check a branch, tag or commit name.

    Args:
        revision: The revision as typed; empty means ``main``.

    Returns:
        The stripped revision, ``main`` if it was empty.

    Raises:
        ValidationError: If it contains characters a revision can't have.
    """
    revision = revision.strip() or "main"
    if not REVISION_RE.fullmatch(revision) or ".." in revision:
        raise ValidationError("The revision may contain letters, digits, '.', '_', '-' and '/'.")
    return revision


def wanted(path: str) -> bool:
    """Tell whether a repo file is downloaded.

    Args:
        path: File path inside the repo, e.g. ``model-00001-of-00004.safetensors``.

    Returns:
        True if it matches ``INCLUDE`` and not ``EXCLUDE``.
    """
    if any(fnmatch.fnmatch(path, pattern) for pattern in EXCLUDE):
        return False
    return any(fnmatch.fnmatch(path, pattern) for pattern in INCLUDE)


@dataclass(frozen=True)
class RepoInfo:
    repo: str
    revision: str  # commit sha the inspection saw
    gated: bool
    architecture: str
    parameters: int | None
    license: str
    files: tuple[tuple[str, int], ...]  # (path, bytes) of the files that will be downloaded
    gguf: tuple[GgufModel, ...] = ()  # GGUF models (one per quantisation), for llama.cpp
    packs: tuple[GgufModel, ...] = ()  # the files of Basalt and Radiance, see ``pack_engine``

    def gguf_model(self, name: str) -> GgufModel:
        """Return one of the repository's GGUF models or packs.

        Args:
            name: Its file name (the first part of a split model), as listed in ``gguf`` or
                ``packs``.

        Returns:
            The model.

        Raises:
            ValidationError: If the repository has no such file.
        """
        for model in self.gguf + self.packs:
            if model.name == name:
                return model
        raise ValidationError(f"{self.repo} has no model file {name}.")

    @property
    def total_bytes(self) -> int:
        """Return the size of the files that will be downloaded.

        Returns:
            The sum of their sizes in bytes.
        """
        return sum(size for _, size in self.files)

    @property
    def has_safetensors(self) -> bool:
        """Tell whether the repo has weights in safetensors format (what vLLM loads).

        Returns:
            True if at least one ``.safetensors`` file will be downloaded.
        """
        return any(path.endswith(".safetensors") for path, _ in self.files)


def parse_repo_info(data: dict[str, Any]) -> RepoInfo:
    """Turn a Hub API model response (``?blobs=true``) into a ``RepoInfo``.

    Args:
        data: The decoded JSON of ``/api/models/<repo>/revision/<rev>?blobs=true``.

    Returns:
        The model's details and the files that would be downloaded.
    """
    config = data.get("config") or {}
    architectures = config.get("architectures") or []
    safetensors = data.get("safetensors") or {}
    gguf = data.get("gguf") or {}  # GGUF repositories: architecture and parameters from the file
    card = data.get("cardData") or {}
    siblings = [
        (sibling.get("rfilename", ""), int(sibling.get("size") or 0))
        for sibling in data.get("siblings") or []
    ]
    files = tuple((path, size) for path, size in siblings if wanted(path))
    licence = card.get("license") or ""
    return RepoInfo(
        repo=data.get("id", ""),
        revision=data.get("sha", ""),
        gated=bool(data.get("gated")),
        architecture=(
            architectures[0]
            if architectures
            else config.get("model_type") or gguf.get("architecture", "")
        ),
        parameters=safetensors.get("total") or gguf.get("total"),
        license=licence if isinstance(licence, str) else ", ".join(licence),
        files=files,
        gguf=tuple(gguf_mod.group_files(siblings)),
        packs=tuple(find_packs(siblings)),
    )


class HubClient:
    """Reads model details from the Hugging Face Hub API."""

    def __init__(self, base_url: str = HUB_URL, client: httpx2.Client | None = None) -> None:
        """Create the client.

        Args:
            base_url: Hub address.
            client: HTTP client to use (tests pass one with a mock transport).
        """
        self._client = client or httpx2.Client(base_url=base_url, timeout=15.0)

    def inspect(self, repo: str, revision: str, token: str | None) -> RepoInfo:
        """Look up a model and the files a download would fetch.

        Args:
            repo: Model id, already validated.
            revision: Branch, tag or commit, already validated.
            token: Hugging Face token, or None.

        Returns:
            The model's details.

        Raises:
            ValidationError: If the model doesn't exist, needs a token, or the Hub can't be reached.
        """
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            response = self._client.get(
                f"/api/models/{repo}/revision/{revision}",
                params={"blobs": "true"},
                headers=headers,
            )
        except httpx2.HTTPError as exc:
            raise ValidationError(f"Could not reach Hugging Face: {exc}") from exc
        if response.status_code in (401, 403, 404):
            raise ValidationError(
                f"Hugging Face has no model '{repo}' at '{revision}', or it is private. "
                "Check the name; private models need a token."
            )
        if response.status_code != 200:
            raise ValidationError(f"Hugging Face answered with HTTP {response.status_code}.")
        try:
            return parse_repo_info(response.json())
        except (ValueError, KeyError, TypeError) as exc:
            raise ValidationError(f"Unexpected answer from Hugging Face: {exc}") from exc

    def config(self, repo: str, revision: str, token: str | None) -> dict[str, Any] | None:
        """Fetch a model's ``config.json``.

        Args:
            repo: Model id, already validated.
            revision: Commit, branch or tag, already validated.
            token: Hugging Face token, or None (gated models need one).

        Returns:
            The parsed configuration, or None if it can't be read.
        """
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            response = self._client.get(
                f"/{repo}/resolve/{revision}/config.json", headers=headers, follow_redirects=True
            )
            data = response.json() if response.status_code == 200 else None
        except httpx2.HTTPError, ValueError:
            return None
        return data if isinstance(data, dict) else None

    def tensors(self, info: RepoInfo, token: str | None) -> list[str]:
        """Read the tensor names of a model's safetensors weights on the Hub.

        Args:
            info: The inspected repository.
            token: Hugging Face token, or None.

        Returns:
            The names; empty when they can't be read.
        """
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        base = f"/{info.repo}/resolve/{info.revision}"
        paths = [path for path, _ in info.files]
        if mtp_mod.INDEX_FILE in paths:
            try:
                response = self._client.get(
                    f"{base}/{mtp_mod.INDEX_FILE}", headers=headers, follow_redirects=True
                )
                data = response.json() if response.status_code == 200 else None
            except httpx2.HTTPError, ValueError:
                return []
            return mtp_mod.index_tensors(data)

        names: list[str] = []
        for path in paths:
            if not path.endswith(".safetensors") or "/" in path:
                continue

            def read(offset: int, size: int, path: str = path) -> bytes:
                """Fetch a part of the file; b"" on an error."""
                ranged = headers | {"Range": f"bytes={offset}-{offset + size - 1}"}
                try:
                    response = self._client.get(
                        f"{base}/{path}", headers=ranged, follow_redirects=True
                    )
                except httpx2.HTTPError:
                    return b""
                # 206 only: a 200 would be the whole file, many GB.
                return response.content if response.status_code == 206 else b""

            names += mtp_mod.header_tensors(read)
        return names

    def _fetcher(
        self, repo: str, revision: str, name: str, token: str | None
    ) -> Callable[[int], bytes]:
        """Return a function that fetches a GGUF file on the Hub part by part.

        Args:
            repo: Model id, already validated.
            revision: Commit, branch or tag, already validated.
            name: The file.
            token: Hugging Face token, or None.

        Returns:
            A function from an offset to the bytes there (b"" at the end or on an error).
        """
        headers = {"Authorization": f"Bearer {token}"} if token else {}

        def fetch(offset: int) -> bytes:
            """Fetch the next part of the file.

            Args:
                offset: Where the part starts.

            Returns:
                The bytes, b"" at the end or on an error.
            """
            ranged = headers | {"Range": f"bytes={offset}-{offset + GGUF_RANGE - 1}"}
            try:
                response = self._client.get(
                    f"/{repo}/resolve/{revision}/{name}", headers=ranged, follow_redirects=True
                )
            except httpx2.HTTPError:
                return b""
            return response.content if response.status_code in (200, 206) else b""

        return fetch

    def pack_facts(
        self, repo: str, revision: str, name: str, token: str | None, seqs: int
    ) -> basalt_mod.Pack | None:
        """Read the facts of a pack (Basalt or Radiance) on the Hub from its header.

        Args:
            repo: Model id, already validated.
            revision: Commit.
            name: The pack (its first part).
            token: Hugging Face token, or None.
            seqs: Requests served at the same time.

        Returns:
            The facts, or None when they can't be read.
        """
        headers = {"Authorization": f"Bearer {token}"} if token else {}

        def read(offset: int, size: int) -> bytes:
            """Fetch a part of the file; b"" on an error."""
            ranged = headers | {"Range": f"bytes={offset}-{offset + size - 1}"}
            try:
                response = self._client.get(
                    f"/{repo}/resolve/{revision}/{name}", headers=ranged, follow_redirects=True
                )
            except httpx2.HTTPError:
                return b""
            # 206 only: a 200 would be the whole pack, tens of GB.
            return response.content if response.status_code == 206 else b""

        return PACK_MODULES[pack_engine(name)].read_pack(read, seqs)

    def gguf_shape(
        self, repo: str, revision: str, name: str, token: str | None, seqs: int = gguf_mod.SWA_SEQS
    ) -> Shape | None:
        """Read the attention shape from the metadata at the start of a GGUF file on the Hub.

        Args:
            repo: Model id, already validated.
            revision: Commit, branch or tag, already validated.
            name: The GGUF file (the first part of a split model).
            token: Hugging Face token, or None.
            seqs: Requests served at the same time.

        Returns:
            The shape, or None if it can't be read.
        """
        fetch = self._fetcher(repo, revision, name, token)
        try:
            return gguf_mod.shape_from_metadata(gguf_mod.read_metadata(fetch(0), fetch), seqs)
        except gguf_mod.GgufError:
            return None

    def gguf_layout(
        self, repo: str, revision: str, files: list[tuple[str, int]], token: str | None
    ) -> gguf_mod.Layout | None:
        """Read which tensors of a GGUF model on the Hub are experts or read from disk (#97).

        Args:
            repo: Model id, already validated.
            revision: Commit, branch or tag, already validated.
            files: (path, bytes) of every file of the model.
            token: Hugging Face token, or None.

        Returns:
            The layout, or None if a file can't be read or its size is unknown.
        """
        sizes: dict[str, int] = {}
        for name, size in files:
            if not size:
                return None
            fetch = self._fetcher(repo, revision, name, token)
            try:
                sizes |= gguf_mod.read_tensors(fetch(0), fetch, size)
            except gguf_mod.GgufError:
                return None
        return gguf_mod.layout(sizes)


@dataclass(frozen=True)
class LocalModel:
    repo: str
    path: Path
    bytes: int
    modified: datetime

    @property
    def gguf(self) -> GgufModel | None:
        """Return the model's GGUF file, for llama.cpp.

        Returns:
            The quant that the folder's marker names (autotune's choice), else the smallest; None
            if there is none.
        """
        return self._chosen(self.ggufs)

    def pack(self, engine: str = "") -> GgufModel | None:
        """Return the model's pack, chosen as ``gguf`` is.

        Args:
            engine: ``basalt`` or ``radiance``; empty for either.

        Returns:
            The pack, or None if there is none.
        """
        return self._chosen([p for p in self.packs if engine in ("", pack_engine(p.name))])

    def file_for(self, engine: str) -> GgufModel | None:
        """Return the file that an engine loads.

        Args:
            engine: The AI engine.

        Returns:
            The GGUF file or the pack; None when there is none, and for vLLM (a folder).
        """
        if engine == "vllm":
            return None
        return self.pack(engine) if engine in PACK_MODULES else self.gguf

    def _chosen(self, found: list[GgufModel]) -> GgufModel | None:
        """Return the file that the folder's marker names, else the smallest.

        Args:
            found: The files, smallest first.

        Returns:
            The file, or None for an empty list.
        """
        try:
            chosen = (self.path / QUANT_MARKER).read_text().strip()
        except OSError:
            chosen = ""
        named = next((model for model in found if model.name == chosen), None)
        return named or (found[0] if found else None)

    def revision_of(self, name: str) -> str:
        """Return the commit that a file was downloaded at.

        Args:
            name: The file, relative to the model folder.

        Returns:
            The commit from ``hf download``'s metadata; "" when there is none.
        """
        meta = self.path / HF_META_DIR / "huggingface" / "download" / f"{name}.metadata"
        try:
            commit = meta.read_text().split("\n", 1)[0].strip()
        except OSError:
            return ""
        return commit if COMMIT_RE.fullmatch(commit) else ""

    def choose_gguf(self, name: str) -> None:
        """Make one GGUF file the folder's quant (what ``gguf`` gives).

        Args:
            name: The file (the first part of a split model).
        """
        (self.path / QUANT_MARKER).write_text(name + "\n")

    @property
    def ggufs(self) -> list[GgufModel]:
        """Return every GGUF model (quant) in the folder: usually one; autotune can leave more.

        Returns:
            The models, smallest first.
        """
        return gguf_mod.group_files(self._files("*.gguf"))

    @property
    def packs(self) -> list[GgufModel]:
        """Return every pack (Basalt, Radiance) in the folder.

        Returns:
            The packs, smallest first.
        """
        return find_packs([f for s in PACK_SUFFIXES for f in self._files(f"*{s}")])

    def _files(self, pattern: str) -> list[tuple[str, int]]:
        """List the model files in the folder.

        Args:
            pattern: The names to look for.

        Returns:
            (path in the folder, bytes) of each file.
        """
        return [
            (str(file.relative_to(self.path)), file.stat().st_size)
            for file in self.path.rglob(pattern)
            if HF_META_DIR not in file.relative_to(self.path).parts
        ]

    def gguf_named(self, name: str) -> GgufModel:
        """Return one GGUF model or pack of the folder by its file name.

        Args:
            name: The file to load (the first part of a split model).

        Returns:
            The model.

        Raises:
            ValidationError: When the folder has no such file.
        """
        for found in self.ggufs + self.packs:
            if found.name == name:
                return found
        raise ValidationError(f"{self.repo} has no model file {name} on the server.")

    @property
    def has_safetensors(self) -> bool:
        """Tell whether vLLM can load the model (a ``config.json`` and safetensors weights).

        Returns:
            True if it can.
        """
        return (self.path / "config.json").is_file() and self.weights > 0

    @property
    def weights(self) -> int:
        """Return the size of the model's safetensors files.

        Returns:
            Bytes.
        """
        return sum(file.stat().st_size for file in self.path.rglob("*.safetensors"))

    def config(self) -> dict[str, Any] | None:
        """Read the model's ``config.json``.

        Returns:
            The parsed configuration, or None if it can't be read.
        """
        try:
            data = json.loads((self.path / "config.json").read_text())
        except OSError, ValueError:
            return None
        return data if isinstance(data, dict) else None

    def chat_template(self) -> str:
        """Read the model's chat template (``chat_template.jinja`` or ``tokenizer_config.json``).

        Returns:
            The template, or an empty string if there is none.
        """
        with contextlib.suppress(OSError):
            return (self.path / "chat_template.jinja").read_text()
        try:
            data = json.loads((self.path / "tokenizer_config.json").read_text())
        except OSError, ValueError:
            return ""
        template = data.get("chat_template") if isinstance(data, dict) else None
        return template if isinstance(template, str) else ""


@dataclass(frozen=True)
class Space:
    total: int
    used: int
    free: int


def folder_bytes(path: Path) -> int:
    """Return the size of every file under a folder, without following symlinks.

    Args:
        path: The folder; a missing folder counts as 0.

    Returns:
        Total bytes.
    """
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for name in filenames:
            with contextlib.suppress(OSError):  # removed while walking
                total += os.lstat(os.path.join(dirpath, name)).st_size
    return total


class ModelLibrary:
    """The model folders under ``$OW_ROOT/shared/models``."""

    def __init__(self, root: Path) -> None:
        """Create the library.

        Args:
            root: The models folder.
        """
        self.root = root

    def path_for(self, repo: str) -> Path:
        """Return the folder a model is (or will be) downloaded to.

        Args:
            repo: Validated model id.

        Returns:
            ``<root>/<org>/<name>``.
        """
        return self.root / repo

    def models(self) -> list[LocalModel]:
        """List the downloaded models: folders ``<org>/<name>`` with a model.

        A model is a ``config.json``, a GGUF file or a pack (Basalt, Radiance).

        Returns:
            The models, sorted by id.
        """
        found = []
        if not self.root.is_dir():
            return found
        for org in sorted(self.root.iterdir()):
            if not org.is_dir() or org.name.startswith("."):
                continue
            for folder in sorted(org.iterdir()):
                if not folder.is_dir():
                    continue
                marker = folder / "config.json"
                if not marker.is_file():
                    marker = next(
                        (
                            file
                            for pattern in ("*.gguf", *(f"*{s}" for s in PACK_SUFFIXES))
                            for file in folder.rglob(pattern)
                            if HF_META_DIR not in file.relative_to(folder).parts
                        ),
                        None,
                    )
                if marker is not None:
                    found.append(
                        LocalModel(
                            repo=f"{org.name}/{folder.name}",
                            path=folder,
                            bytes=folder_bytes(folder),
                            modified=datetime.fromtimestamp(marker.stat().st_mtime, UTC),
                        )
                    )
        return found

    def space(self) -> Space:
        """Return the size and free space of the disk the models are on.

        Returns:
            Total, used and free bytes.
        """
        usage = shutil.disk_usage(self.root if self.root.exists() else self.root.parent)
        return Space(usage.total, usage.used, usage.free)

    def delete(self, repo: str) -> None:
        """Delete a model folder, and its organisation folder when that is left empty.

        Args:
            repo: Validated model id.
        """
        path = self.path_for(repo)
        shutil.rmtree(path, ignore_errors=True)
        with contextlib.suppress(OSError):  # other models of the organisation remain
            path.parent.rmdir()
