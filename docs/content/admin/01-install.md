<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# Installing OrbitalWindow

This guide sets up OrbitalWindow on one server: Ubuntu 24.04 Server with NVIDIA, AMD or Intel
GPU(s), on the local network. You prepare the server (step 1), then an install script does the rest
(step 2).

## 1. Host preparation

```bash
sudo apt update && sudo apt full-upgrade
sudo apt install docker.io docker-compose-v2 make
```

Prepare the GPU. Each vendor has its own page:

- [NVIDIA](01-install-nvidia.md): driver and NVIDIA Container Toolkit.
- [AMD](01-install-amd.md): `amdgpu` driver (and ROCm for GPU computing).
- [Intel](01-install-intel.md): kernel driver (`i915` or `xe`) only.

A test machine without a GPU needs no preparation. Use `OW_GPU_VENDOR=none`: desktops then render
in software.

Prometheus node-exporter, for the **Server status** page (OrbitalWindow reads it from the host's
port 9100 while someone has the page open; without it the page says so):

```bash
sudo apt install prometheus-node-exporter    # starts it as a service on port 9100
```

Ubuntu's package ignores filesystems mounted under `/var/lib`. If Docker's data or the data folder
is on its own disk mounted there, include it by changing `ignored-mount-points` in
`/etc/default/prometheus-node-exporter` to `^/(sys|proc|dev|run|tmp)($|/)` and restarting the
service (`sudo systemctl restart prometheus-node-exporter`).

If a firewall runs on the host, allow port 9100 from Docker's networks (or only from the
OrbitalWindow service). Don't expose it to the LAN unless you want to.

Ports used on the host: **80/443** (web), **8443** (AI chat), **445** (Windows file sharing)
and **2222** (SSH gateway). If the host already runs Samba, disable it: `sudo systemctl disable --now smbd nmbd`.

Disk: each desktop image is about 5 GB, and each user's software adds to that. Put Docker's data
(`/var/lib/docker`) and the OrbitalWindow data folder on a disk with plenty of space.
To move `/var`, `/var/lib/docker` or `/var/lib/containerd` to another disk later, stop Docker first:
see [Moving Docker's data](02-operations.md#moving-dockers-data).

## 2. Install

Download the install script and run it:

```bash
curl -fsSLO https://github.com/tsolo-io/OrbitalWindow/releases/latest/download/install.sh
sudo bash install.sh
```

The script:

1. Checks Docker and Docker Compose. If one is missing it says how to install it and stops.
2. Looks for GPUs and checks their driver (on NVIDIA also the NVIDIA Container Toolkit). If there is
   no GPU, or its driver doesn't work yet, it says so and installs without a GPU: desktops then
   render in software.
3. Asks three questions; press Enter to take the suggestion:
    - the name or IP address users type in the browser (suggested: this server's IP address),
    - the data folder (suggested: `/srv/orbitalwindow`),
    - the time zone (suggested: the server's).
4. Checks that ports 80, 443, 445, 2222 and 8443 are free.
5. Downloads the latest release into `/opt/orbitalwindow` and writes the settings to `.env` there.
6. Adds you to the `docker` group, so the `make` commands work without `sudo` (log out and in again
   first), and installs `make` if it is missing.
7. Starts OrbitalWindow and prints the address and the first admin password.

Options, for example to install a particular version or without questions:

| Option | Meaning |
|---|---|
| `--version v1.2.0` | Install this release; `main` is the latest development build. Default: the latest release. |
| `--hostname NAME` | Name or IP address users type. |
| `--data DIR` | Data folder (`OW_ROOT`). |
| `--dir DIR` | Folder for the deploy files. Default `/opt/orbitalwindow`. |
| `--gpu VENDOR` | `nvidia`, `amd`, `intel` or `none`, instead of what the script detects. |
| `--yes` | Don't ask; take the suggestions. |

All `make` commands below run in `/opt/orbitalwindow` (`make help` lists them). Then continue with
[First login](#3-first-login).

### Updating

Run the installer again (`sudo bash install.sh`): it keeps `.env` and the data folder, replaces the
deploy files and pulls the new images.

!!! warning "Updating from a version without PostgreSQL (1.0.x)"
    Older versions kept users, groups, settings, the audit log and the chats in a DuckDB file. The
    update moves to a PostgreSQL server (ADR 0046) and does **not** read that file: OrbitalWindow
    starts with an empty database. The installer says so and asks first (`--yes` skips the
    question). Kept: the home and group folders, shared software and models, the certificate and
    `.env`; the old file stays in `state/orbitalwindow.duckdb`.

    After the update, log in as `admin` with `CONTROL_ADMIN_PASSWORD` from `.env` (or run
    `make reset-admin-password`) and create the users again **in the same order as before**:
    user IDs are given out in order, and each user gets their own home folder back only with the
    same ID.

### Changing the GPU later

If the server was installed without a GPU and the driver works now (check again with
`sudo bash install.sh`, which updates and reports what it finds):

1. In `/opt/orbitalwindow/.env`, set `OW_GPU_VENDOR` (`nvidia`, `amd` or `intel`), and set
   `COMPOSE_FILE` to `compose.yaml:compose.nvidia.yaml` (NVIDIA), `compose.yaml:compose.intel.yaml`
   (Intel) or `compose.yaml` (AMD).
2. Run `make update` in that folder.
3. In OrbitalWindow, choose the GPU under **Settings → GPU**.

### Installing by hand

Without the script: download the release's `orbitalwindow-deploy-<version>.tar.gz` (or copy the
repository's `deploy/` folder), unpack it in `/opt/orbitalwindow`, and create `.env`. Keep that folder
apart from the data folder (`OW_ROOT`), so it can be replaced on an update without touching data:

```bash
sudo mkdir -p /opt/orbitalwindow && sudo chown $USER /opt/orbitalwindow
tar -xzf orbitalwindow-deploy-<version>.tar.gz --strip-components=1 -C /opt/orbitalwindow && cd /opt/orbitalwindow
make init                     # creates .env (mode 600) and prints the first admin password
```

The admin account that runs OrbitalWindow needs to be in the `docker` group
(`sudo usermod -aG docker <you>`, then log in again). Edit `.env`:

| Setting | Meaning |
|---|---|
| `OW_VERSION` | Image version: a release tag such as `v1.0.0`, or `main` for the latest build of the main branch. |
| `OW_ROOT` | Data folder for homes, groups, shared software and state (default `/srv/orbitalwindow`). Back it up. |
| `OW_HOSTNAME` | The name (or IP) users type: `desk.example.org`. Also used for `\\host\user` and SSH. |
| `OW_HOSTNAME_ALIASES` | Optional. More names or IP addresses of the same server, separated by spaces or commas, for example its address on a VPN. The default certificate is valid for these too. |
| `OW_DB_PASSWORD` | Password of the database server's superuser. `make init` makes it (and `make start` adds it to an older `.env`). Keep it: the database needs it. |
| `TZ` | Time zone, e.g. `Africa/Johannesburg`. The web pages show times in this zone. |
| `OW_GPU_VENDOR` | `nvidia`, `amd`, `intel` or `none` (no GPU, for testing only). |
| `OW_DEFAULT_DESKTOP` | LinuxServer webtop tag built on first start, e.g. `ubuntu-xfce` or `ubuntu-kde`. |
| `CONTROL_ADMIN_PASSWORD` | Password of the first admin (user `admin`), generated by `make init`. Used only while there are no users. |
| `COMPOSE_FILE` | Compose files for a plain `docker compose` (see below); `make` ignores it. |
| `OW_ACME_DNS_PROVIDER`, `OW_ACME_EMAIL` | Optional: real certificate, see [TLS](#4-tls-certificate). |

Stop Ubuntu's automatic updates from restarting Docker (the install script does this too; see
[Updating Docker](02-operations.md#updating-docker)):

```bash
sudo sh scripts/keep-docker-running.sh
```

Then start it:

```bash
make start            # pulls the published images and starts; `make status`, `make logs`
```

`make` picks the compose files from `.env`: `compose.nvidia.yaml` when `OW_GPU_VENDOR=nvidia` or
`compose.intel.yaml` when it is `intel` (without them the admin pages show no GPU numbers) and
`compose.tls.yaml` when
`OW_ACME_DNS_PROVIDER` is set. Plain `docker compose up -d` in this folder works too: Compose then
takes the files from `COMPOSE_FILE` in `.env`, which must list the same files. On a development
checkout, `make start` in the repository root builds both images from source instead
(`compose.dev.yaml`); `make start PROD=1` there uses the published images.

The images come from the GitHub container registry (`ghcr.io/tsolo-io/orbitalwindow` and
`…/orbitalwindow-samba`); no login is needed.

## 3. First login

The first start pulls the images and builds the default desktop (10–20 minutes). Then open
`https://<OW_HOSTNAME>/`, log in as `admin` with `CONTROL_ADMIN_PASSWORD`, and:

1. Change the admin password (**Change my password** on the dashboard).
2. **Settings**: defaults for new users (CPU, RAM, disk quota), the host name, the GPU vendor.
   Under **Appearance** you can show the name and the logo of your organisation
   ([more](02-operations.md#your-own-logo-and-name)).
3. **Desktops**: wait until the default desktop is *ready*; add others (e.g. `ubuntu-kde`).
4. **Users**: add users. Each gets a generated password, shown once.

## 4. TLS certificate

Until a domain and DNS provider are set up, the `certs` service makes a private certificate
authority (CA) for this server, the *OrbitalWindow CA*, and a server certificate for `OW_HOSTNAME`
(and `OW_HOSTNAME_ALIASES`) signed by it (ADR 0044). Browsers warn the first time; after accepting it once, it stays valid. The
server certificate is renewed on `make start` or `make update` in its last 30 days, and made again
when `OW_HOSTNAME` or `OW_HOSTNAME_ALIASES` changes. The CA stays the same.

To avoid the warning altogether, install the CA as trusted on the users' PCs: export it with
`make export-cert`, which saves it as `orbitalwindow.crt`. Users can also download it from the
dashboard. Programs such as Python, MATLAB and the Zed editor need it too (see the user help page
*AI chat and models*).

!!! note "Servers installed with version 1.0.0 or older"
    Older versions made one self-signed certificate that was its own CA. Programs that use rustls
    (for example the Zed editor) refuse it with `CaUsedAsEndEntity`. Run `make update` (or the
    installer again) to replace it. Then browsers warn once more, and PCs that trusted the old
    `orbitalwindow.crt` must remove it and install the new one. On Windows: run `certmgr.msc`, open
    **Trusted Root Certification Authorities → Certificates**, and delete the certificate issued to
    the server's name or IP address. On Ubuntu: `sudo rm /usr/local/share/ca-certificates/orbitalwindow.crt`,
    copy the new file there and run `sudo update-ca-certificates --fresh`.

For a real certificate the name must be in DNS (a public record pointing to the LAN address is
fine) and Traefik must be able to create DNS records:

1. In `.env`: `OW_ACME_DNS_PROVIDER=<lego provider code>` (for example `cloudflare`) and
   `OW_ACME_EMAIL=<admin e-mail>`.
2. Create `acme.env` next to it (`chmod 600`) with that provider's credentials, e.g.
   `CF_DNS_API_TOKEN=…`. See the Traefik/lego documentation for each provider's variables.
3. `make start`. The certificate is requested with a DNS-01 challenge; the server does not need to
   be reachable from the internet.

## 5. Shared software

MATLAB and the Python science environment are installed into `OW_ROOT/shared` and mounted
read-only into the desktops of users who switch them on. Both install from a throwaway container,
so they need only Docker.

**Python science (conda)** is installed by the installer, and kept up to date by it (`--no-conda`
skips it). Each release pins every package (Python, NumPy, SciPy, pandas, Matplotlib,
scikit-learn, JupyterLab, Spyder and their dependencies; ADR 0047), so every server has the same
versions. An update builds the new version only when the release changed it (about 3 minutes and
3.6 GB), next to the old one, and then swaps it in: running desktops keep the old version until
they are started again, and the old version is deleted when no desktop uses it any more. If the
build fails, the old version stays. By hand:

```bash
make install-conda              # install or update (nothing to do when it is current)
make install-conda FORCE=1      # build again anyway
make install-conda SCIENCE_PACKAGES="python=3.13 numpy …"   # your own list (not pinned)
```

**MATLAB** is installed once by hand (no licence needed to install); remove `shared/matlab` to
install again:

```bash
make install-matlab       # ~8 GB
make install-matlab RELEASE=R2026b PRODUCTS="MATLAB Parallel_Computing_Toolbox Deep_Learning_Toolbox"
```

MATLAB is a *restricted* add-on: grant it per user (**Users → Actions → Software access**). Each user
activates their own licence in MATLAB the first time.

## 6. Backups

Check the daily system backup on the **Backups** page, and schedule `make backup` for the user data (see [Operations](02-operations.md#backup-and-restore)).
