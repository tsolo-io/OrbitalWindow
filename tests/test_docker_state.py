# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

"""Docker loses contact with its containers, or lists containers that are gone (#133)."""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock

import docker
import pytest

from orbitalwindow.desktops import container_name, network_name
from orbitalwindow.dockerstate import LOST_CONTACT, lost_contact, member_names

DEPLOY = Path(__file__).parent.parent / "deploy"
UNKNOWN = (
    '500 Server Error: Internal Server Error ("NotFound: container 5c1f in namespace "moby": '
    'not found")'
)


def client_whose_exec(effect):
    """Return a Docker client; ``effect`` is the exception (or result) of every exec."""
    client = MagicMock()
    client.containers.get.return_value.exec_run.side_effect = [effect]
    return client


@pytest.mark.parametrize(
    ("effect", "lost"),
    [
        (docker.errors.APIError(UNKNOWN), True),
        (docker.errors.NotFound(UNKNOWN), True),
        (docker.errors.APIError("409 Conflict: container 5c1f is not running"), False),
        (SimpleNamespace(exit_code=0), False),
    ],
)
def test_lost_contact(effect, lost):
    """Only containerd's "not found in namespace moby" means that Docker lost the containers."""
    assert lost_contact(client_whose_exec(effect), "orbitalwindow") is lost


def test_lost_contact_without_the_container():
    """A container that does not exist (a development server) is not this failure."""
    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("No such container")
    assert not lost_contact(client, "orbitalwindow")


def test_service_remembers_and_clears_the_failure(service):
    """The check sets the state that the pages show, and clears it after the repair."""
    service.client = client_whose_exec(docker.errors.APIError(UNKNOWN))
    service.check_docker_contact()
    assert service.docker_lost_contact
    service.client = client_whose_exec(SimpleNamespace(exit_code=0))
    service.check_docker_contact()
    assert not service.docker_lost_contact
    assert "administrator" in LOST_CONTACT


def stale_network(name, user, *members):
    """Return a network that lists ``members``; inspecting them fails, as for a removed one."""
    net = MagicMock()
    net.name = name
    net.attrs = {
        "Labels": {"ow.managed": "true", "ow.user": user},
        "Containers": {f"ep-{member}": {"Name": member} for member in members},
    }
    type(net).containers = PropertyMock(side_effect=docker.errors.NotFound("No such container: ep"))
    return net


def test_member_names_does_not_inspect():
    """The names come from the network itself, also for a member that is gone."""
    assert member_names(stale_network("ow-ai", "", "ow-ai-model")) == {"ow-ai-model"}
    assert member_names(SimpleNamespace(attrs={})) == set()


def test_traefik_reconnects_with_a_stale_member(service):
    """A stale network entry does not stop the reconnect; SSH is only joined to a real desktop."""
    net = stale_network(network_name("user1"), "user1", container_name("user1"))
    service.client.networks.list.return_value = [net]
    service.client.containers.get.side_effect = docker.errors.NotFound("gone")
    assert service.desktops.ensure_traefik_connected() == 1
    net.connect.assert_called_once_with(service.settings.traefik_container)


def test_host_settings_keep_docker_running(tmp_path):
    """The script writes the needrestart and unattended-upgrades settings, and can run again."""
    script = ["sh", str(DEPLOY / "scripts" / "keep-docker-running.sh")]
    env = {"ROOT": str(tmp_path), "PATH": "/usr/bin:/bin"}
    subprocess.run(script, env=env, check=True)
    assert not (tmp_path / "etc").exists()  # no apt: nothing is written
    (tmp_path / "etc/apt/apt.conf.d").mkdir(parents=True)
    for _ in range(2):
        subprocess.run(script, env=env, check=True)
    needrestart = (tmp_path / "etc/needrestart/conf.d/orbitalwindow.conf").read_text()
    assert r"qr(^(docker|containerd)\.service$)} = 0;" in needrestart
    upgrades = (tmp_path / "etc/apt/apt.conf.d/52orbitalwindow").read_text()
    assert "Unattended-Upgrade::Package-Blacklist {" in upgrades
