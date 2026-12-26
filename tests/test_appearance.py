# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""The logo, the favicon and the header text of a customer (#132)."""

import pytest

from orbitalwindow import __version__
from orbitalwindow.appearance import SLOTS, file_type
from orbitalwindow.brand.brand_ui import APP_VERSION, Identity
from orbitalwindow.users import ValidationError

PNG = b"\x89PNG\r\n\x1a\n" + b"picture"
ICO = b"\x00\x00\x01\x00" + b"picture"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>'
SCRIPT = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def audits(service) -> list[tuple[str, str]]:
    """Return the audit entries about the appearance, oldest first."""
    rows = service.db.all(
        "SELECT action, detail FROM audit WHERE action LIKE 'settings.brand%' ORDER BY id"
    )
    return [(row["action"], row["detail"]) for row in rows]


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        (PNG, "png"),
        (ICO, "ico"),
        (SVG, "svg"),
        (b'<?xml version="1.0"?>\n<!-- made by hand -->\n' + SVG, "svg"),
        ('<?xml version="1.0" encoding="UTF-16"?><svg/>'.encode("utf-16"), "svg"),
        (b"", None),
        (b"GIF89a", None),
        (b"<html><body>no</body></html>", None),
        (b"<svg", None),
        (b'<!DOCTYPE svg [<!ENTITY a "aaaa">]><svg>&a;</svg>', None),
        (b'<?xml version="1.0" encoding="nonsense"?><svg/>', None),
    ],
)
def test_the_content_gives_the_type(data, kind) -> None:
    """The type comes from the content, not from the name of the upload."""
    assert file_type(data) == kind


def test_without_values_the_brand_is_used(service) -> None:
    """A new server shows the Tsolo brand."""
    assert service.appearance.identity() == Identity()


def test_the_footer_shows_the_version_of_orbitalwindow() -> None:
    """The brand finds the version of the app, for the footer (toolbox#59)."""
    assert __version__ == APP_VERSION


def test_the_text_in_the_menu_bar(service) -> None:
    """The text is saved without extra spaces, and an empty text gives the default."""
    service.appearance.set_name("admin", "  Acme \n desktops ")
    assert service.appearance.identity().name == "Acme desktops"
    service.appearance.set_name("admin", "x" * 40)
    with pytest.raises(ValidationError):
        service.appearance.set_name("admin", "x" * 41)
    with pytest.raises(ValidationError):
        service.appearance.set_name("admin", "bad\x07text")
    assert service.appearance.name() == "x" * 40
    service.appearance.set_name("admin", "")
    service.appearance.set_name("admin", "")
    assert service.appearance.identity().name == ""
    assert audits(service) == [
        ("settings.brand_name", "Acme desktops"),
        ("settings.brand_name", "x" * 40),
        ("settings.brand_name", "default"),
    ]


def test_a_new_logo_replaces_the_old_file(service) -> None:
    """Each content has its own address, and only the file in use stays on the disk."""
    looks = service.appearance
    looks.set_file("admin", "logo-light", PNG)
    first = looks.identity().logo_light
    looks.set_file("admin", "logo-dark", PNG)
    looks.set_file("admin", "logo-light", SVG)
    second = looks.identity().logo_light
    assert first != second
    assert second.endswith(".svg")
    assert looks.identity().logo_dark.endswith(".png")
    names = sorted(path.name for path in looks.folder.iterdir())
    assert names == sorted(url.rpartition("/")[2] for url in (second, looks.identity().logo_dark))
    # The same file again changes nothing.
    count = len(audits(service))
    looks.set_file("admin", "logo-light", SVG)
    assert looks.identity().logo_light == second
    assert len(audits(service)) == count


def test_the_default_removes_the_file(service) -> None:
    """After "Use the default" the brand's favicon is back and the file is gone."""
    looks = service.appearance
    looks.set_file("admin", "favicon", ICO)
    assert looks.identity().favicon.endswith(".ico")
    looks.reset_file("admin", "favicon")
    looks.reset_file("admin", "favicon")
    assert looks.identity().favicon == ""
    assert list(looks.folder.iterdir()) == []
    assert [detail for _, detail in audits(service)][-1] == "default"
    assert len(audits(service)) == 2


def test_wrong_files_are_refused(service) -> None:
    """A refused file changes nothing."""
    looks = service.appearance
    looks.set_file("admin", "logo-light", PNG)
    before = looks.identity()
    for slot, data in (
        ("logo-light", ICO),
        ("logo-light", b"text"),
        ("logo-light", PNG + b"\0" * SLOTS["logo-light"].max_bytes),
        ("favicon", PNG + b"\0" * SLOTS["favicon"].max_bytes),
    ):
        with pytest.raises(ValidationError):
            looks.set_file("admin", slot, data)
    assert looks.identity() == before


def test_a_missing_file_gives_the_brand(service) -> None:
    """A restore of only the database leaves no broken picture."""
    looks = service.appearance
    looks.set_file("admin", "logo-light", PNG)
    for path in looks.folder.iterdir():
        path.unlink()
    assert looks.identity().logo_light == ""


def test_the_login_page_can_load_the_file(client, service) -> None:
    """The file needs no login, and a script in an SVG cannot run."""
    service.appearance.set_file("admin", "logo-light", SCRIPT)
    answer = client.get(service.appearance.identity().logo_light)
    assert answer.status_code == 200
    assert answer.content == SCRIPT
    assert answer.headers["content-type"].startswith("image/svg+xml")
    policy = answer.headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert "sandbox" in policy
    assert answer.headers["x-content-type-options"] == "nosniff"
    assert "immutable" in answer.headers["cache-control"]


@pytest.mark.parametrize(
    "name", ["logo-light-0000000000000000.png", "..%2Fsecret.key", "secret.key", "favicon"]
)
def test_other_files_are_not_served(client, service, name) -> None:
    """Only the pictures of this folder have an address."""
    service.settings.state_dir.mkdir(parents=True, exist_ok=True)
    (service.settings.state_dir / "secret.key").write_text("secret")
    service.appearance.set_file("admin", "logo-light", PNG)
    assert client.get(f"/branding/{name}").status_code == 404
