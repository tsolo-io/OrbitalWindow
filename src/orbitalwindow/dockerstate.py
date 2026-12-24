# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Docker when its records are wrong: lost contact with the containers, and stale entries (#133).

When containerd restarts under a running Docker and does not know the containers any more, their
processes keep running, but every ``docker exec`` fails. Health checks use exec, so all containers
become unhealthy. After that, Docker can list containers and network members that do not exist.
"""

from typing import Any

import docker

LOST_CONTACT = (
    "Docker lost contact with the running containers. An administrator must restart Docker."
)
# containerd's answer when it does not know a container of Docker (its namespace is "moby").
_UNKNOWN_TO_CONTAINERD = 'in namespace "moby"'


def lost_contact(client: Any, container: str) -> bool:
    """Say whether Docker can no longer reach its running containers.

    Runs ``true`` in a container that is always there. Other errors, such as a container that is
    not running, are not this failure.

    Args:
        client: The Docker client.
        container: Name of a running container with ``true`` in it.

    Returns:
        True when containerd does not know the running container.
    """
    try:
        client.containers.get(container).exec_run(["true"])
    except docker.errors.APIError as exc:
        return _UNKNOWN_TO_CONTAINERD in str(exc)
    return False


def member_names(network: Any) -> set[str]:
    """Return the names of the containers on a network, as Docker lists them.

    ``network.containers`` of the Docker SDK inspects every member, and fails when Docker still
    lists the endpoint of a container that is gone.

    Args:
        network: Docker network, just reloaded.

    Returns:
        The container names.
    """
    members = network.attrs.get("Containers") or {}
    return {member["Name"] for member in members.values()}
