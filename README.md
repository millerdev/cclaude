# cclaude: Containerized Claude Code

`cclaude` runs [Claude Code](https://claude.com/claude-code) in a rootless
podman container. Only the current directory, plus any you name with `-x`,
is visible to Claude, so you can let it work without approving each command
while the rest of your home directory stays out of reach.

## Requirements

- Linux with rootless [podman](https://podman.io/)
- Python 3.10 or later (with a config file, 3.10 also needs the `tomli` package)

## Install

```sh
git clone https://github.com/millerdev/cclaude ~/src/cclaude
ln -s ~/src/cclaude/cclaude.py ~/.local/bin/cclaude
```

The first run builds the image, creates `~/.cclaude-home` (the container's
home directory) and installs Claude Code into it. Log in from inside the
container the first time. The credentials are kept in `~/.cclaude-home`,
apart from any `~/.claude` you use outside the container.

## Usage

```sh
cclaude                        # work on the current directory
cclaude -x ../shared-lib       # also mount another dir, read-only
cclaude --resume SESSION_ID    # args after cclaude's own go to claude
cclaude --dry-run              # print the podman commands
cclaude --help                 # all options and config details
```

The current directory is mounted at the same path relative to your home
directory, so `~/code/project` on the host is `~/code/project` in the
container.

To mount another directory after a session has started, exit Claude, note
the resume command it prints, and start a new session with
`cclaude -x ./extra/dir --resume ...`.

## Configuration

Settings are read from `~/.config/cclaude/cclaude.toml` (or
`$XDG_CONFIG_HOME/cclaude/cclaude.toml`):

```toml
code_dirs = ["~/code"]  # ask before mounting a dir outside these
selinux = true          # relabel mounts on SELinux hosts (see below)

[run]                   # extra `podman run` args, by work dir glob
"/**" = ["--memory 4g"]
"~/code/project" = ["--mount src=~/code/shared-lib,ro", "-e PROJECT_FLAG=1"]
```

To add your own tools to the image, put a `Containerfile` next to
`cclaude.toml`. It is built on top of the base image whenever cclaude runs:

```dockerfile
FROM localhost/cclaude:latest
ARG USER_ID
ARG GROUP_ID
USER root
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client \
  && rm -rf /var/lib/apt/lists/*
USER ${USER_ID}:${GROUP_ID}
```

The base image is Debian with git, ripgrep, gh, Node.js, uv and Python. It is
rebuilt weekly to pick up package updates.

`cclaude --help` describes each setting in full.

## What the container can and cannot do

The container runs rootless with your UID, a read-only root filesystem, all
capabilities dropped, `no-new-privileges`, and limits of 2 CPUs, 2 GB of
memory and 256 processes. Within that:

- Claude can read and write the current directory, except `.git`, which is
  mounted read-only. Commit on the host.
- `-x` directories are read-only. Config mounts are read-write unless they
  include `ro`.
- The network is not restricted. Claude can reach the internet and your local
  network.
- `CLAUDE_CODE_SANDBOXED=1` is set, so Claude trusts every workspace and
  applies project settings without asking.
- On SELinux hosts, mounted directories are relabeled `container_file_t` by
  default. This changes their labels on the host. With `selinux = false`
  nothing is relabeled, and SELinux separation is turned off for the
  container instead.

## License

MIT. See [LICENSE](LICENSE).
