<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# OrbitalWindow on K0s (preliminary design)

Status: **proposal, for discussion** (#100). Nothing is built. It would replace the decision for a plain
Docker Engine (ADR 0002). Statements about K0s come from its documentation (release 1.37), not from a test.

## Short answer
[K0s](https://k0sproject.io/) can do what we need: start with one node, add nodes later, and run desktops,
LLM services and VMs on all of them. It costs a rewrite of the part that talks to Docker, and more
knowledge to support it. **Advice:** first build a small test on two or three servers (last section). Keep
Docker for the product until that test is good.

## One node, then more
1. **First node.** The installer runs K0s as controller and worker. It must not use `--single`: that
   option switches off the functions that are needed to add nodes later.
2. **Add a node.** On the first node, the admin presses **Add node** and gets a code that is valid for
   one hour. On the new server, the installer asks for the address and the code. Behind this is a K0s
   join token.
3. **After that, the nodes are equal for the users and the admin.** All nodes run desktops and models. The
   OrbitalWindow page has one address (a virtual IP, part of K0s), which moves if a node fails.

Joining *adds* a new server. It does not merge two servers that both have users already: those users and
files must be moved, with a backup and restore.

**Two nodes are not safer than one.** The cluster database (etcd) needs more than half of its members. With
two members, the loss of one stops all changes: desktops that run continue, but nothing can start.
OrbitalWindow must choose the roles itself:

| Nodes | Controllers | Nodes that can fail |
|---|---|---|
| 1 | 1 | 0 |
| 2 | 1 | 0; only the second node may fail without loss of control |
| 3–4 | 3 | 1 |
| 5–6 | 5 | 2 |

**Decision:** a customer with one or two nodes does not need a third device. OrbitalWindow tells the admin
about the risk (for example on the **Add node** page), and the admin accepts it. This can be correct, for
example for a research station.

## How the parts map
| Now (Docker) | On K0s |
|---|---|
| Desktop container `ow-<user>` | A pod per user, with the same image |
| Network per user | A namespace per user and NetworkPolicy rules: also between nodes |
| Socket proxies | A service account with only the rights that are needed |
| Traefik and forwardAuth | The same, with Traefik as ingress |
| Images built on the server | A build job and a registry in the cluster, because every node must get the image |
| `OW_ROOT` on the local disk | Volumes: on a node, or on external storage |
| PostgreSQL container | One copy on external storage at first |
| llama.cpp or vLLM session | A pod per model, so several models on several nodes |
| Other applications | Helm charts, offered through our own add-on format |

## The important points
- **GPUs.** The NVIDIA and AMD device plugins give a whole GPU to one pod. Today all desktops share all
  GPUs. **Decision:** GPUs are shared most of the time, so sharing is the default and the test must show
  that it works. NVIDIA time-slicing can share a GPU, but without separate memory: one user can use all of
  it, as today. Sharing on AMD and Intel must be tested. A GPU for one user alone is a useful option, but
  not the default. One model over the GPUs of several nodes is out of scope.
- **Storage.** A home folder on the disk of one node ties the user to that node. To let a desktop start on
  any node, the homes must be on external storage. **Decision:** the customers have Ceph or S3.
  - **Ceph:** the Ceph CSI driver gives volumes for the homes (CephFS, or RBD for one pod at a time).
  - **S3** is object storage, and a home folder needs a normal file system. S3 is good for backups, for
    the model files, and for data that a program reads through S3. To put homes on S3 we need a file
    system on top of it, which is slow for many small files. This must be tested before we promise it.

  Models are large and only read, so keep a copy on each node (from S3, where there is one).
- **VMs and containers as desktops.** Both are possible. Containers stay the default: they start fast and can
  share a GPU. [KubeVirt](https://kubevirt.io/) adds VMs. **Decision:** VM desktops are for both
  Windows and stronger isolation, so KubeVirt is needed. A VM gets a *whole* GPU
  (PCI passthrough), and no container can use that GPU at the same time.
- **MATLAB licences.** They need a fixed MAC address for each user. Kubernetes does not offer this in its
  normal network, so this can stop the project. Test it early.

## Advantages and disadvantages
| Advantages | Disadvantages |
|---|---|
| Several nodes with one page and one login | All code that uses Docker must be changed: desktops, builds, files, AI, backups |
| Better isolation: network rules per user, also between nodes | More parts that can fail, and harder to support at a customer |
| Many applications are available as Helm charts | About 2 GB of memory for K0s on a node, before our own services |
| A failed service starts on another node (with external storage) | Safe against failure only from three nodes |
| VMs and containers in one system | Existing servers need a migration |

## Compared with Proxmox
| | K0s | Proxmox VE |
|---|---|---|
| Made for | Containers; VMs with KubeVirt | VMs and system containers |
| Our images | Run as they are | Need a VM with Docker, or a conversion |
| GPU for many users | Shared between containers | Passthrough gives a GPU to one VM; system containers can share |
| LLM services | Good: health checks, restarts, Helm | We must build this ourselves in VMs |
| Windows desktops | Possible, more work | Very good |
| Admin page for the hardware | None: OrbitalWindow must be that page | Very good |
| Two nodes | Same majority problem | Same problem; a small third device can vote |

Proxmox is better when most desktops are VMs. Our focus is GPU containers and LLM services, so K0s fits
better. They can also work together: K0s in VMs on Proxmox, for customers who already have it.

**A third option** is ADR 0002's plan: OrbitalWindow manages several Docker hosts. This is the least work and
has no majority problem. But we must write the placement, network and failure handling ourselves, and there
are no Helm charts.

## Proposed test
On two servers (amdai and 192.168.101.120, see question 5), without changes to the product:

1. Install one node, add the second, then switch one off. (A third node comes later, when there is a
   third server.)
2. Start one of our desktop images with a shared GPU, behind Traefik with our login. Use an NVIDIA and an
   AMD node.
3. Run llama.cpp with a model on the other node.
4. Test a fixed MAC address with a MATLAB licence.
5. Put a home folder on Ceph, and start the desktop on another node. Try a home on S3 too.
6. Start a VM desktop with KubeVirt.

Steps 2 and 4 decide. If they work, write an ADR and a plan to replace the Docker code step by step.

## Questions
Answered by Martin (questions 1–4 on 2026-12-18, question 5 on 2026-12-19), and used in the text
above:

1. External storage: **Ceph or S3**.
2. Two nodes: **no** third device is needed. Users with one or two nodes are told the risk.
3. VM desktops: **both** Windows and stronger isolation.
4. GPUs: **mostly shared**. A GPU for one user alone can be useful.
5. Test servers: **amdai** and **192.168.101.120**. Both have a GPU. They are on different network
   segments, which the test must also show to work. No one else uses amdai yet.
