# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The logo, the favicon and the header text of a customer, in place of the Tsolo brand (#132).

The names of the files and the text are in the ``settings`` table; the files are in
``state/branding``, so a system backup has both. A file name holds a part of the hash of the
content: a new file has a new URL, and a browser can keep the old one in its cache.
"""

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from .brand.brand_ui import Identity
from .db import Database
from .users import ValidationError

NAME_KEY = "brand_name"
NAME_MAX = 40
KIB = 1024
URL = "/branding"
FILE_RE = re.compile(r"[a-z]+(?:-[a-z]+)?-[0-9a-f]{16}\.(?:png|svg|ico)")
MEDIA_TYPES = {
    "png": "image/png",
    "svg": "image/svg+xml",
    "ico": "image/x-icon",
}
# An SVG can hold a script. It does not run in an <img>, but it would when somebody opens the
# address of the file. These rules stop every script and every request of the file.
FILE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "sandbox",
    "Cache-Control": "public, max-age=31536000, immutable",
}


@dataclass(frozen=True)
class Slot:
    """One picture that an admin can replace.

    Attributes:
        label: Its name in the UI and in messages.
        types: The file types it can have.
        max_bytes: The largest file.
    """

    label: str
    types: tuple[str, ...]
    max_bytes: int

    @property
    def size(self) -> str:
        """Return the largest size as text.

        Returns:
            For example ``256 KB`` or ``1 MB``.
        """
        kib = self.max_bytes // KIB
        return f"{kib // KIB} MB" if kib >= KIB else f"{kib} KB"


SLOTS = {
    "logo-light": Slot("Logo", ("png", "svg"), 1024 * KIB),
    "logo-dark": Slot("Logo for the dark mode", ("png", "svg"), 1024 * KIB),
    "favicon": Slot("Favicon", ("png", "svg", "ico"), 256 * KIB),
}


def _is_svg(data: bytes) -> bool:
    """Tell whether the data is an SVG file.

    Args:
        data: The content of the file.

    Returns:
        True for XML with an ``svg`` root. A file that defines entities is refused, because a small
        one can grow to a very large text.
    """
    if b"<!ENTITY" in data:
        return False
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError, ValueError, LookupError:
        return False
    return root.tag in ("svg", "{http://www.w3.org/2000/svg}svg")


def file_type(data: bytes) -> str | None:
    """Find the type of a picture from its content; the name of an upload proves nothing.

    Args:
        data: The content of the file.

    Returns:
        ``png``, ``ico`` or ``svg``, or None for anything else.
    """
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "ico"
    return "svg" if _is_svg(data) else None


class Appearance:
    """Reads and changes what the pages show in place of the brand."""

    def __init__(self, db: Database, state_dir: Path) -> None:
        """Set where the values are.

        Args:
            db: The database with the settings.
            state_dir: The service state folder.
        """
        self._db = db
        self.folder = state_dir / "branding"

    @staticmethod
    def _key(slot: str) -> str:
        """Return the setting that holds the file name of a picture.

        Args:
            slot: A key of ``SLOTS``.

        Returns:
            The setting name.
        """
        return f"brand_{slot.replace('-', '_')}"

    def name(self) -> str:
        """Return the text in the header.

        Returns:
            The text, or an empty string for the default.
        """
        return self._db.get_setting(NAME_KEY) or ""

    def url(self, slot: str) -> str:
        """Return the address of a picture.

        Args:
            slot: A key of ``SLOTS``.

        Returns:
            The address, or an empty string for the brand's picture. That is also the answer when
            the file is missing, for example after a restore of only the database.
        """
        name = self._db.get_setting(self._key(slot))
        return f"{URL}/{name}" if name and self.path(name) else ""

    def path(self, name: str) -> Path | None:
        """Return a stored picture.

        Args:
            name: Its file name, from the address.

        Returns:
            The file, or None if there is none with that name.
        """
        path = self.folder / name
        return path if FILE_RE.fullmatch(name) and path.is_file() else None

    def identity(self) -> Identity:
        """Return the values for the page frame; each page load calls this.

        Returns:
            The values. An empty value keeps the brand's value.
        """
        return Identity(
            name=self.name(),
            logo_light=self.url("logo-light"),
            logo_dark=self.url("logo-dark"),
            favicon=self.url("favicon"),
        )

    def set_name(self, actor: str, text: str) -> None:
        """Save the text in the header and in the browser tab.

        Args:
            actor: Name recorded in the audit log.
            text: The text; empty for the default.

        Raises:
            ValidationError: When the text is too long or has control characters.
        """
        clean = " ".join(text.split())
        if len(clean) > NAME_MAX or not clean.isprintable():
            raise ValidationError(f"The menu text can have at most {NAME_MAX} characters.")
        if clean != self.name():
            self._db.set_setting(NAME_KEY, clean)
            self._db.audit(actor, "settings.brand_name", "", clean or "default")

    @staticmethod
    def check_size(slot: str, size: int) -> None:
        """Refuse a file that is too large.

        Args:
            slot: A key of ``SLOTS``.
            size: The size of the file in bytes.

        Raises:
            ValidationError: When the file is too large.
        """
        if size > SLOTS[slot].max_bytes:
            raise ValidationError(f"The file is too large. The limit is {SLOTS[slot].size}.")

    def set_file(self, actor: str, slot: str, data: bytes) -> None:
        """Save a picture and remove the one it replaces.

        Args:
            actor: Name recorded in the audit log.
            slot: A key of ``SLOTS``.
            data: The content of the file.

        Raises:
            ValidationError: When the file is too large or has the wrong type.
        """
        self.check_size(slot, len(data))
        rules = SLOTS[slot]
        kind = file_type(data)
        if kind not in rules.types:
            allowed = ", ".join(rules.types).upper()
            raise ValidationError(f"This is not a file of the correct type. Use: {allowed}.")
        name = f"{slot}-{hashlib.sha256(data).hexdigest()[:16]}.{kind}"
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.folder / name).write_bytes(data)
        self._store(actor, slot, name)

    def reset_file(self, actor: str, slot: str) -> None:
        """Go back to the picture of the brand.

        Args:
            actor: Name recorded in the audit log.
            slot: A key of ``SLOTS``.
        """
        self._store(actor, slot, "")

    def _store(self, actor: str, slot: str, name: str) -> None:
        """Save the file name of a picture, and remove its other files.

        Args:
            actor: Name recorded in the audit log.
            slot: A key of ``SLOTS``.
            name: The new file name; empty for the default.
        """
        key = self._key(slot)
        if (self._db.get_setting(key) or "") != name:
            self._db.set_setting(key, name)
            self._db.audit(actor, f"settings.{key}", "", name or "default")
        for path in self.folder.glob(f"{slot}-*"):
            if path.name != name:
                path.unlink(missing_ok=True)
