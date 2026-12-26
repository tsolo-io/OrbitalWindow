<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0057 An admin can replace the logo, the favicon and the text in the menu bar

- Status: proposed
- Date: 2026-12-26

## Context

Organisations want to see their own name and logo at the top of the pages (#132). The page frame comes
from the Tsolo brand (ADR 0051), and nobody may edit the brand files in this repository. From version
0.11.0 the brand accepts a function that gives another name, logo and favicon for each page.

The login page shows the logo too, so the files must be available without a login. An SVG file can
hold a script.

## Decision

- An admin changes the values in **Settings → Appearance**: the text in the menu bar (1 to 40
  characters, also in the browser tab), a logo, an optional logo for the dark mode, and a favicon.
  Each value has a button that brings the default back.
- The files are in `state/branding`, and their names are in the `settings` table. A system backup has
  both. If a file is missing, the page shows the brand's picture.
- The content of a file gives its type, not its name. A logo is PNG or SVG and at most 1 MB; a favicon
  can also be ICO and is at most 256 KB. SVG files that define entities are refused.
- The file name holds a part of the hash of the content. A new file has a new address, so browsers can
  keep the files in their cache.
- `/branding/<file>` serves the files without a login, with a `Content-Security-Policy` that permits no
  script and no request, and with `sandbox`. We do not remove scripts from SVG files: a filter can
  miss one, and the pages show the files only in `<img>`, where a browser runs no script.
- The footer of each page always shows OrbitalWindow, Tsolo and the version.

## Consequences

- Everybody who can reach the server can see the logo and the favicon.
- Colours and fonts stay those of the Tsolo brand.
- Each page load reads four settings from the database.
- A long text in the menu bar uses more than one line on a phone.
