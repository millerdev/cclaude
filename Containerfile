FROM docker.io/library/debian:trixie-slim

ARG USER_ID
ARG GROUP_ID
ARG USER_NAME=claude

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates bash curl coreutils findutils ripgrep sed git python3 ncurses-term \
  && rm -rf /var/lib/apt/lists/*

ARG TOOLS_STAMP=none
RUN echo "tools stamp: ${TOOLS_STAMP}" \
 && mkdir -p -m 755 /etc/apt/keyrings \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
 && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
      -o /etc/apt/keyrings/nodesource.asc \
 && chmod go+r /etc/apt/keyrings/nodesource.asc \
 && echo "deb [signed-by=/etc/apt/keyrings/nodesource.asc] https://deb.nodesource.com/node_24.x nodistro main" \
      > /etc/apt/sources.list.d/nodesource.list \
 && apt-get update && apt-get install -y --no-install-recommends gh nodejs \
 && apt-get upgrade -y \
 && rm -rf /var/lib/apt/lists/* \
 && corepack enable yarn

RUN curl -LsSf https://astral.sh/uv/install.sh \
  | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh

RUN curl -fsSL https://claude.ai/install.sh -o /usr/local/bin/install-claude \
 && chmod 755 /usr/local/bin/install-claude

RUN (getent group "${GROUP_ID}" || groupadd -g "${GROUP_ID}" "${USER_NAME}") \
 && useradd -m -u "${USER_ID}" -g "${GROUP_ID}" -s /bin/bash "${USER_NAME}"

USER ${USER_ID}:${GROUP_ID}
WORKDIR /home/${USER_NAME}

ENV HOME=/home/${USER_NAME}
ENV PATH="${HOME}/.local/bin:${PATH}"

ENTRYPOINT ["/bin/bash"]
