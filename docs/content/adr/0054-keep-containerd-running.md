<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# 0054 Automatic updates do not restart containerd, and the web pages do not need the health check

- Status: proposed
- Date: 2026-12-24

## Context
On 24 December 2026 an automatic update of libc restarted containerd on a server, while Docker kept
running. containerd did not know the containers any more. The containers ran, but each
`docker exec` failed. Docker's health checks use exec, so all containers became unhealthy, Traefik
dropped their addresses, and OrbitalWindow was not available for about 3 hours (#133). No page told
the administrator what was wrong.

## Decision
- **The installer changes two settings of the server.** `scripts/keep-docker-running.sh` tells
  `needrestart` not to restart `docker` and `containerd` after a library update, and tells
  `unattended-upgrades` not to upgrade containerd, Docker and runc. Both are necessary: the first
  covers a new libc, the second covers a new containerd, whose package restarts the service.
- **OrbitalWindow looks for this failure.** The reconcile loop runs `true` in the service's own
  container. If containerd answers that it does not know the container, the Server status page shows
  the error to all users, and every page shows it to administrators.
- **The route to the web pages is also in Traefik's file configuration.** `make-cert.sh` writes it to
  `tls.yaml`, next to the default certificate. Traefik does not use the health check for this route.
  The labels of the service stay, because the middlewares of the desktops are defined there.
- **Stale entries of Docker do not stop OrbitalWindow.** It takes the members of a network from the
  network itself and does not inspect each one, and it skips listed containers that are gone.

## Alternatives
- **`live-restore` in Docker's configuration** keeps containers running when Docker restarts. It does
  not help when containerd loses its records, which was the failure here.
- **No health checks:** Traefik would then also send requests to a service that is still starting.

## Consequences
- An administrator must install the security updates of Docker, containerd and runc by hand. The
  admin guide has the procedure.
- While the service starts, users can see Traefik's "Bad Gateway" and not "Service Unavailable".
- The failure is still a failure: desktops that start need exec, and only a restart of Docker repairs
  it. The difference is that the administrator can see the cause.
