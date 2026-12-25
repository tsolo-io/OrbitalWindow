#!/bin/sh

# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

# Stop the automatic updates of Ubuntu and Debian from restarting containerd or Docker (#133):
#
#   sudo sh scripts/keep-docker-running.sh
#
# install.sh runs it. It writes two files, and does nothing on systems without apt. ROOT is for
# tests: the folder that holds etc/.
set -eu

here=$(cd "$(dirname "$0")/.." && pwd)
root=${ROOT:-}

if ! [ -d "$root/etc/apt/apt.conf.d" ]; then
    echo "No apt on this system: make sure that its updates do not restart containerd or Docker."
    exit 0
fi
mkdir -p "$root/etc/needrestart/conf.d"
install -m 644 "$here/host/needrestart.conf" "$root/etc/needrestart/conf.d/orbitalwindow.conf"
install -m 644 "$here/host/unattended-upgrades.conf" "$root/etc/apt/apt.conf.d/52orbitalwindow"
echo "Automatic updates do not restart containerd or Docker."
