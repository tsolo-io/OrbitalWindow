<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0051 The Tsolo brand gives the page frame

- Status: proposed
- Date: 2026-12-19

## Context

OrbitalWindow drew its own header in `ui/common.py`: a dark blue bar (`#1f4e79`) with up to 13
links, the user's name, a log-out button and, for admins, the backup warning. The login page set the
same colour. The other Tsolo apps look different again.

The toolbox now makes a brand for each app (toolbox#36, BRAND-6): the logo, colours, fonts, a light
and dark theme, and a NiceGUI page frame (`page_frame()`). `branding apply` writes the files into the
app, and `branding check` makes sure that nobody edits them by hand.

## Decision

OrbitalWindow uses the Tsolo brand for its page frame.

- `branding apply` writes the brand files into `src/orbitalwindow/brand/`. We do not edit them. A
  change to the frame goes into the toolbox, and a new `branding apply` brings it here.
- `ui.common.frame()` is now a context manager on top of `page_frame()`. Each page puts its content
  in `with frame(auth, title):`.
- The seven admin pages are one "Admin" menu. The user's name is a menu that holds "Log out". The
  backup warning is the frame's banner.
- `apply_brand()` runs once at start, before `ui.run_with()`. It sets the Quasar colours, the fonts
  and the favicon; the pages set no colours of their own.

## Consequences

- OrbitalWindow looks like the other Tsolo apps, and gets a dark mode and a menu for narrow screens.
- The header has fewer items: the admin links are one click further away.
- The primary colour is now the brand red, not the old blue. The accent of the app (`navy`) shows
  in the stripe at the top and in the app icon.
- A change to the header needs a toolbox release and `branding apply`. `branding check --strict
  --lint` in CI would find edited brand files and hard-coded colours.
- The brand files (fonts, logos) add about 2.7 MB to the package.
