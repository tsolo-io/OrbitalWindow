<!--
SPDX-FileCopyrightText: 2026 Tsolo.io

SPDX-License-Identifier: Apache-2.0
-->

# Preparing an AMD host

Do these steps before [Installing](01-install.md) on a server with AMD GPU(s).

## Driver

Install the `amdgpu` driver (and ROCm if users need GPU computing). Do **not** install the NVIDIA
Container Toolkit. Check that the GPU has a render node and that `/dev/kfd` exists:

```bash
ls -l /dev/dri/by-path /dev/kfd
```

## Setting

Set `OW_GPU_VENDOR=amd` in `.env` (or **Settings → GPU**). Then:

- Desktops get `/dev/dri` and `/dev/kfd` instead of an NVIDIA device request.
- **Video encoding** of the desktop stream uses VA-API instead of NVENC.
- **GPU numbers** (load, memory and temperature) on the dashboard, System, Server status and AI
  pages come from the amdgpu driver (ADR 0048). Graphics built into the processor are left out
  when there is a discrete GPU.
- The **AI session** uses llama.cpp (**Settings → AI → AI engine**) with GGUF models.
  **Settings → AI → llama.cpp on AMD GPUs** chooses its ROCm image (`server-rocm`, the default)
  or its Vulkan image (`server-vulkan`). With Vulkan, the session sees only the render device
  of the chosen GPU, so it does not use the graphics in the processor. ROCm is the default: it
  was faster for 10 users at the same time on a Radeon AI PRO R9700. Vulkan was faster for one to
  four users and for long prompts (ADR 0050).
- **MATLAB** GPU computing (`gpuArray`) needs NVIDIA; MATLAB itself runs fine.
- OrbitalWindow starts every desktop with `PIXELFLUX_WAYLAND=false` (needed on NVIDIA). On AMD the
  Wayland mode may also work; it is untested.
