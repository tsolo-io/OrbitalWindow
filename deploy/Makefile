# SPDX-FileCopyrightText: 2026 Tsolo.io
#
# SPDX-License-Identifier: Apache-2.0

# Run OrbitalWindow from this folder. A server needs only a copy of deploy/ (and Docker and make).
#
#   make init              create .env from .env.example (then edit it)
#   make start             start the stack (published images, OW_VERSION from .env)
#   make update            pull newer images for OW_VERSION and recreate what changed
#   make stop / restart    stop and remove the stack, and stop the containers OrbitalWindow made
#                          (desktops, AI, chat) / stop and start (data under OW_ROOT is kept)
#   make logs / status     follow the service log / show the containers
#   make install-conda     install the shared Python science environment (python-science add-on)
#   make install-matlab    install the shared MATLAB (matlab add-on)
#   make backup DEST=…     copy homes, group folders and the newest system backups to DEST
#   make restore FILE=…    restore a system backup (databases, CA, Samba passwords, SSH keys)
#   make export-cert       save the server's CA certificate as orbitalwindow.crt for users' PCs
#   make reset-admin-password [NAME=admin]   locked out? new password for an admin (#42)
#
# The compose files follow .env: compose.nvidia.yaml when OW_GPU_VENDOR=nvidia, compose.intel.yaml
# when it is intel, compose.tls.yaml when OW_ACME_DNS_PROVIDER is set. DEV=1 (used by the
# repository's Makefile) adds compose.dev.yaml, which builds the images from the checkout.

.DEFAULT_GOAL := help
ENV_VALUE = $(shell sed -n 's/^$(1)=//p' .env 2>/dev/null | tail -1)
GPU_VENDOR := $(call ENV_VALUE,OW_GPU_VENDOR)
ACME_PROVIDER := $(call ENV_VALUE,OW_ACME_DNS_PROVIDER)
OW_ROOT := $(or $(call ENV_VALUE,OW_ROOT),/srv/orbitalwindow)
COMPOSE_FILES := -f compose.yaml $(if $(DEV),-f compose.dev.yaml) \
  $(if $(filter nvidia,$(GPU_VENDOR)),-f compose.nvidia.yaml) \
  $(if $(filter intel,$(GPU_VENDOR)),-f compose.intel.yaml) \
  $(if $(ACME_PROVIDER),-f compose.tls.yaml)
COMPOSE ?= docker compose $(COMPOSE_FILES) --env-file .env
SERVICE ?= orbitalwindow
KEEP ?= 14
.PHONY: help init db-password start update stop restart logs status install-conda install-matlab backup restore \
  export-cert reset-admin-password

help: ## List the targets
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; \
	  {printf "\033[36m%-16s\033[0m %s\n", $$1, $$2}'

init: ## Create .env from .env.example with a generated first admin password
	@if [ -e .env ]; then echo ".env already exists; edit it instead." >&2; exit 1; fi
	@umask 077 && password=$$(head -c 18 /dev/urandom | base64 | tr '+/' '-_') && \
	  db_password=$$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n') && \
	  sed -e "s/^CONTROL_ADMIN_PASSWORD=.*/CONTROL_ADMIN_PASSWORD=$$password/" \
	    -e "s/^OW_DB_PASSWORD=.*/OW_DB_PASSWORD=$$db_password/" .env.example > .env && \
	  echo "Created .env (mode 600). First admin: user admin, password $$password" && \
	  echo "Now set OW_HOSTNAME, OW_ROOT and OW_GPU_VENDOR in .env, then run: make start"

# Stacks from before the database server (#82) have no OW_DB_PASSWORD yet: add a random one.
db-password: .env
	@if ! grep -q '^OW_DB_PASSWORD=.' .env; then \
	  sed -i '/^OW_DB_PASSWORD=/d' .env && \
	  printf '%s\n' "# Password of the database server's superuser (made by make; keep it)." \
	    "OW_DB_PASSWORD=$$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')" >> .env && \
	  echo "Added OW_DB_PASSWORD to .env"; fi

start: .env db-password ## Start the stack
	$(COMPOSE) up -d $(if $(DEV),--build)
	@echo "OrbitalWindow: https://$(call ENV_VALUE,OW_HOSTNAME)/"

update: .env db-password ## Pull newer images for OW_VERSION and recreate what changed
	$(if $(DEV),,$(COMPOSE) pull)
	$(COMPOSE) up -d $(if $(DEV),--build)

# OrbitalWindow makes some containers itself (desktops, the AI session, the gateway, the chat and
# helpers). They have the label ow.managed=true, and compose does not know them (#109). They stop
# after the service, so that it cannot start them again. They are stopped, not removed: after
# `make start`, the service finds them as it finds containers after a reboot of the server.
stop: .env ## Stop and remove the stack, and stop the containers OrbitalWindow made (data under OW_ROOT is kept)
	$(COMPOSE) down
	@ids=$$(docker ps -q --filter label=ow.managed=true); \
	  if [ -n "$$ids" ]; then echo "Stopping the containers OrbitalWindow made"; docker stop $$ids >/dev/null; fi

restart: stop start ## Stop and start the whole stack (interrupts every service)

logs: .env ## Follow the OrbitalWindow service log
	$(COMPOSE) logs -f $(SERVICE)

status: .env ## Show the stack's containers
	$(COMPOSE) ps

install-conda: .env ## Install or update the shared conda (pinned; FORCE=1 rebuilds, SCIENCE_PACKAGES=… overrides)
	OW_ROOT=$(OW_ROOT) sh scripts/install-conda.sh

install-matlab: .env ## Install the shared MATLAB (RELEASE=R2026b, PRODUCTS="MATLAB …")
	OW_ROOT=$(OW_ROOT) sh scripts/install-matlab.sh $(PRODUCTS)

backup: .env ## Copy user data and system backups to DEST (required), keeping KEEP days (14)
	@[ -n "$(DEST)" ] || { echo "Usage: make backup DEST=/backup/orbitalwindow [KEEP=14]" >&2; exit 1; }
	OW_ROOT=$(OW_ROOT) sh scripts/backup.sh "$(DEST)" $(KEEP)

restore: .env ## Restore a system backup FILE (replaces the databases, CA and keys), then start
	@[ -n "$(FILE)" ] || { echo "Usage: make restore FILE=$(OW_ROOT)/backups/ow-backup-….tar" >&2; exit 1; }
	@OW_ROOT=$(OW_ROOT) OW_DB_IMAGE=$(or $(call ENV_VALUE,OW_DB_IMAGE),postgres:18.6-alpine3.24) \
	  sh scripts/restore.sh "$(FILE)"
	$(COMPOSE) up -d $(if $(DEV),--build)

# Older stacks (before #74) have no ca.crt: their self-signed default.crt is exported instead.
export-cert: ## Save the server's CA certificate as orbitalwindow.crt (install it on users' PCs)
	docker run --rm -v ow-traefik-certs:/c:ro alpine:3.22 \
	  sh -c 'if [ -s /c/ca.crt ]; then cat /c/ca.crt; else cat /c/default.crt; fi' > orbitalwindow.crt
	@echo "Saved orbitalwindow.crt"

# The service is stopped while the reset runs (so both can't change the user) and always started
# again. NAME, not USER: the shell already sets USER to your own login name.
reset-admin-password: .env ## Locked out: new password for NAME (default admin), enabled and admin
	@echo "Stopping OrbitalWindow for a moment (desktops keep running)..."
	@$(COMPOSE) stop $(SERVICE)
	@$(COMPOSE) run --rm --no-deps -l traefik.enable=false $(SERVICE) \
	  orbitalwindow-reset-admin $(or $(NAME),admin); status=$$?; \
	  echo "Starting OrbitalWindow again..."; $(COMPOSE) start $(SERVICE); exit $$status

.env:
	@echo "Missing .env in $(CURDIR). Create it with 'make init' (or copy .env.example), then edit it." >&2
	@exit 1
