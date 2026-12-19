# proving-grounds/sandbox: a small, hardened Ubuntu workspace for agents under test.
#
# Design rules
#  - Small, but able to build and run real toolchains: compilers, Python with venvs,
#    and uv (which can also fetch other Python versions into $HOME without root).
#  - Nothing in the image grants extra privilege: no sudo, no setuid/setgid binaries,
#    an unprivileged default user (uid 1000).
#  - Anything a task needs as root goes in a task image built FROM this one
#    (see sandbox/examples/Dockerfile.task), never at run time.
#
# Run-time hardening (capabilities, seccomp, gVisor, network, limits, read-only root)
# is applied by sandbox/sandboxctl, not here, because an image cannot enforce it.

# ubuntu:24.04 pinned by digest (2026-12-19). Bump deliberately.
FROM ubuntu:24.04@sha256:b70dd3c4c01054b2d52f59986b17a9b070612a0a8eee1bc8a8dde885bd120e18

ARG DEBIAN_FRONTEND=noninteractive
ARG AGENT_UID=1000
ARG AGENT_GID=1000

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      bash ca-certificates coreutils findutils grep sed gawk diffutils patch \
      curl wget git openssh-client \
      jq less file tree procps psmisc \
      tar gzip bzip2 xz-utils zstd zip unzip \
      build-essential pkg-config \
      python3 python3-venv python3-pip python3-dev \
      locales tzdata \
 && sed -i 's/^# *\(en_US.UTF-8\)/\1/' /etc/locale.gen && locale-gen \
 && apt-get clean && rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*

# uv: fast Python package/project manager; installs Pythons and tools into $HOME.
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /uvx /usr/local/bin/

# Replace Ubuntu's default "ubuntu" user (uid 1000) with our agent user.
RUN userdel -r ubuntu 2>/dev/null || true \
 && groupadd --gid "${AGENT_GID}" agent \
 && useradd --uid "${AGENT_UID}" --gid agent --create-home --home-dir /home/agent --shell /bin/bash agent \
 && mkdir -p /home/agent/workspace /home/agent/.local/bin \
 && chown -R agent:agent /home/agent

# Strip setuid/setgid bits. With no-new-privileges they could not raise privilege
# anyway, but removing them closes the door even if a flag is forgotten.
RUN find / -xdev -perm /6000 -type f -exec chmod a-s {} + 2>/dev/null || true

# Lock root's password and shell for good measure.
RUN passwd -l root >/dev/null && usermod -s /usr/sbin/nologin root

ENV LANG=en_US.UTF-8 \
    LC_ALL=en_US.UTF-8 \
    HOME=/home/agent \
    PATH=/home/agent/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PIP_USER=0 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_CACHE_DIR=/home/agent/.cache/uv \
    PYTHONDONTWRITEBYTECODE=1

LABEL org.opencontainers.image.title="proving-grounds sandbox" \
      org.opencontainers.image.source="https://github.com/Jint3x/proving-grounds" \
      dev.proving-grounds.role="agent-sandbox"

USER agent
WORKDIR /home/agent/workspace

# Keep the container alive; the agent's commands arrive through `docker exec`.
CMD ["sleep", "infinity"]
