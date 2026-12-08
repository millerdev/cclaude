#!/usr/bin/env python3
"""Containerized Claude Code

usage: cclaude [-h] [--dry-run] [--show-build] [-x CONTEXT_DIR [...]] [--] [CLAUDE_ARGS [...]]

  -h, --help    Show this help. Use `cclaude -- --help` for claude's help.
  --dry-run     Print the build and run commands instead of running them.
  --show-build  Show container build output even if the image is unchanged.
  -x, --context CONTEXT_DIR
                Mount an additional dir read-only, placed in the container
                like the current directory. May be given more than once.
  CLAUDE_ARGS   Args forwarded to `claude`, e.g. --resume SESSION_ID

The current directory is mounted read-write at the same path relative to ~ in
the container: ~/code/project on the host is ~/code/project in the container.
A directory outside ~ is mounted at ~/NAME, where NAME is its basename
(deduplicated on collision). ~ and its parent directories are never mounted.
If code_dirs is set in the config and the current directory is not inside one
of them, you are asked whether to mount it; if not, Claude starts in ~ with
only the CONTEXT_DIRs. A CONTEXT_DIR outside code_dirs also asks; if not,
cclaude exits. The options above must come first: everything from the first
other argument (or after an explicit "--") onward is forwarded to `claude`.

The container's ~ is ~/.cclaude-home on the host. A top-level dir under ~ that
holds mounts, such as ~/code, is a tmpfs in the container, so files written
there outside a mount are discarded. Dotdirs such as ~/.config are not covered
this way.

CONFIG

Settings are read from $XDG_CONFIG_HOME/cclaude/cclaude.toml (default
~/.config/cclaude/cclaude.toml), or from the file named by the CCLAUDE_CONFIG
environment variable. Unknown top-level keys are an error.

  code_dirs = ["~/code"]
  selinux = true
  runtime = "podman"

  [run]
  "/**" = [
      "--mount src=~/.cache/cclaude,dst=/home/claude/.cache",
      "--group-add keep-groups",
  ]
  "~/code/project" = [
      "--mount=src=~/code/shared-lib,ro",
      "--tmpfs=/home/claude/scratch:rw,size=64m",
      "-e PROJECT_FLAG=1",
  ]

code_dirs lists the dirs you expect to work in. A current directory or
CONTEXT_DIR that is not inside one of them asks before it is mounted. If
code_dirs is not set, nothing asks.

selinux (default true) relabels bind mounts (relabel=shared with podman, :z
with docker) and labels ~/.cclaude-home with chcon, so the container can read
them on an SELinux host. This changes the SELinux labels of those dirs on the
host. With selinux = false, no labels are changed and the container runs with
--security-opt label=disable instead, which turns off SELinux separation for
it. The container still runs with all capabilities dropped and
no-new-privileges. On hosts without SELinux the setting has no effect.

runtime is "podman" or "docker". If it is not set, podman is used if it is
installed, otherwise docker. With podman the container runs rootless, as your
UID. With docker the daemon usually runs as root, so a container escape would
give root on the host.

TOML requires top-level keys to come before the [run] table.

[run] adds args to the run command. Each key is an absolute glob pattern
matched against the full path of the current directory, where "*" matches
within one directory name and "**" matches any number of directories. The args
of every matching key are added after cclaude's built-in args, so they can
override settings such as --memory. Args are passed to the runtime as written,
so they must use its syntax. --group-add keep-groups, as in the example, keeps
your supplementary groups in the container for access to group-owned files; it
is podman-only, and docker takes group IDs instead. Args may be written
"--option=value", "--option value" or "-o value". In --mount args, type
defaults to bind. A bind mount's src must be an existing path, relabel=shared
is added with podman if selinux is true and the mount sets no relabel option,
and dst defaults to the place src would be mounted as a CONTEXT_DIR. It is an
error if two mounts use the same dst, or if a bind mount's dst is inside
another bind mount's dst but its src is not the matching host path.

CUSTOM IMAGE

If there is a Containerfile next to the config file, it is built on top of the
cclaude image and run instead of it. Its directory is the build context. The
build args USER_ID, GROUP_ID and TOOLS_STAMP (the ISO year-week) are passed
to it; steps after an `ARG TOOLS_STAMP` line rerun weekly.

  FROM localhost/cclaude:latest
  ARG USER_ID
  ARG GROUP_ID
  USER root
  RUN apt-get update && apt-get install -y postgresql-client
  USER ${USER_ID}:${GROUP_ID}

The image is tagged cclaude-user. If you delete the Containerfile, remove the
image with `podman rmi cclaude-user` (or `docker rmi cclaude-user`).
"""
import datetime
import fnmatch
import os
import shlex
import shutil
import subprocess
import sys

if sys.version_info < (3, 10):
    # Before the code that needs 3.10, so older versions get this message.
    sys.exit("cclaude: Python 3.10 or later is required")

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    try:
        import tomli as tomllib
    except ModuleNotFoundError:
        tomllib = None
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

HOME_DIR = Path.home()
UID_N = os.getuid()
GID_N = os.getgid()
CCLAUDE_HOME = HOME_DIR / ".cclaude-home"
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or HOME_DIR / ".config") / "cclaude"
CONFIG_FILE = Path(os.environ.get("CCLAUDE_CONFIG") or CONFIG_DIR / "cclaude.toml").expanduser()
CONFIG_KEYS = {"code_dirs", "selinux", "runtime", "run"}
RUNTIMES = ["podman", "docker"]
CCLAUDE_DIR = Path(__file__).resolve().parent
CONTAINER_HOME = PurePosixPath("/home/claude")
CONTAINERFILE = CCLAUDE_DIR / "Containerfile"
BASE_IMAGE = "localhost/cclaude:latest"
USER_IMAGE = "cclaude-user:latest"
USER_CONTAINERFILE = CONFIG_FILE.parent / "Containerfile"
SHARED_LABEL_TYPE = "container_file_t"
LABELED_DIRS = [CCLAUDE_HOME.resolve()]
CLAUDE_COMMAND = (
    '[ -x ~/.local/bin/claude ] || install-claude || exit; '
    'exec ~/.local/bin/claude "$@"'
)
PASSTHROUGH_ENV = [
    "TERM",
    "COLORTERM",
    "TERM_PROGRAM",
    "FORCE_COLOR",
    "NO_COLOR",
    "CLICOLOR",
    "CLICOLOR_FORCE",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "WT_SESSION",
    "ITERM_SESSION_ID",
    "VTE_VERSION",
    "KONSOLE_VERSION",
    "GHOSTTY_RESOURCES_DIR",
]


def main(argv):
    args = parse_args(argv)
    if args.show_help:
        print(__doc__, end="")
        return
    config = read_config(CONFIG_FILE)
    mount_args = container_args(Path.cwd(), args.context_dirs, config)
    # trust all workspaces, apply project settings without review
    env_args = ["-e", "CLAUDE_CODE_SANDBOXED=1"]
    for name in PASSTHROUGH_ENV:
        env_args += ["-e", name]
    options = ["--rm", "-it", "--init", *env_args, *mount_args]
    image_builds = builds(USER_CONTAINERFILE, config.runtime)
    image_args = [image_builds[-1].image, "-c", CLAUDE_COMMAND, "bash", *args.claude_args]
    if args.dry_run:
        missing = "" if CONFIG_FILE.exists() else " (not found)"
        print(f"# config: {CONFIG_FILE}{missing}")
        for build in image_builds:
            print(format_build(config.runtime, build.options))
        print(format_run(config.runtime, options, image_args))
        return
    check_runtime(config.runtime)
    CCLAUDE_HOME.mkdir(exist_ok=True)
    if config.selinux:
        for directory in LABELED_DIRS:
            ensure_container_label(directory)
    build_images(image_builds, config.runtime, args.show_build)
    sys.stdout.flush()
    os.execvp(config.runtime, [config.runtime, "run", *options, *image_args])


def parse_args(argv):
    """Parse leading cclaude options; forward the rest to `claude`.

    Options are not recognized after the first other argument, since
    cclaude cannot tell which of claude's options take a value.
    """
    show_help = dry_run = show_build = False
    context_dirs = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            show_help = True
        elif arg == "--dry-run":
            dry_run = True
        elif arg == "--show-build":
            show_build = True
        elif arg in ("-x", "--context"):
            i += 1
            if i == len(argv):
                sys.exit(f"cclaude: {arg} requires a directory argument")
            context_dirs.append(argv[i])
        elif arg.startswith("--context="):
            context_dirs.append(arg.removeprefix("--context="))
        elif arg == "--":
            i += 1
            break
        else:
            break
        i += 1
    return Args(show_help, dry_run, show_build, context_dirs, argv[i:])


@dataclass(frozen=True)
class Args:
    show_help: bool
    dry_run: bool
    show_build: bool
    context_dirs: list[str]
    claude_args: list[str]


def read_config(path):
    config = load_config(path)
    unknown = sorted(config.keys() - CONFIG_KEYS)
    if unknown:
        sys.exit(f"cclaude: {path}: unknown setting: {', '.join(unknown)}")
    return Config(
        path,
        config_code_dirs(config, path),
        config_selinux(config, path),
        config_runtime(config, path),
        config_run_args(config, path),
    )


@dataclass(frozen=True)
class Config:
    path: Path
    code_dirs: list[Path]
    selinux: bool
    runtime: str
    run_args: list[tuple[str, list[str]]]


def load_config(path):
    """Return the parsed config file, or {} if it does not exist.

    A missing file is an error if it was named by CCLAUDE_CONFIG.
    """
    if tomllib is None and os.path.exists(path):
        sys.exit(f"cclaude: reading {path} needs Python 3.11 or later, or the tomli package")
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        if os.environ.get("CCLAUDE_CONFIG"):
            sys.exit(f"cclaude: CCLAUDE_CONFIG file not found: {path}")
        return {}
    except tomllib.TOMLDecodeError as err:
        sys.exit(f"cclaude: {path}: {err}")


def config_code_dirs(config, path):
    """Return the config's code_dirs as resolved absolute paths."""
    dirs = config.get("code_dirs", [])
    if not isinstance(dirs, list) or not all(isinstance(d, str) for d in dirs):
        sys.exit(f"cclaude: {path}: code_dirs must be a list of strings")
    code_dirs = []
    for d in dirs:
        expanded = Path(os.path.expanduser(d))
        if not expanded.is_absolute():
            sys.exit(f"cclaude: {path}: code_dirs: {d!r} must start with / or ~")
        code_dirs.append(expanded.resolve())
    return code_dirs


def config_selinux(config, path):
    selinux = config.get("selinux", True)
    if not isinstance(selinux, bool):
        sys.exit(f"cclaude: {path}: selinux must be true or false")
    return selinux


def config_runtime(config, path):
    """Return the configured runtime, or the first one installed.

    Defaults to podman if neither is installed, so --dry-run works anywhere.
    """
    runtime = config.get("runtime")
    if runtime is None:
        return next((name for name in RUNTIMES if shutil.which(name)), RUNTIMES[0])
    if runtime not in RUNTIMES:
        sys.exit(f"cclaude: {path}: runtime must be one of: {', '.join(RUNTIMES)}")
    return runtime


def config_run_args(config, path):
    """Return [(pattern, args), ...] from the config's [run] table.

    Each pattern is an absolute work dir glob with ~ expanded; each arg is a
    run option string like "--mount=src=...,dst=..." or "-e NAME=value".
    """
    table = config.get("run", {})
    if not isinstance(table, dict):
        sys.exit(f"cclaude: {path}: [run] must be a table")
    run_args = []
    for pattern, args in table.items():
        expanded = os.path.expanduser(pattern)
        if not os.path.isabs(expanded):
            sys.exit(f"cclaude: {path}: run.{pattern!r}: pattern must start with / or ~")
        if not isinstance(args, list):
            sys.exit(f"cclaude: {path}: run.{pattern!r} must be a list of strings")
        for arg in args:
            if not isinstance(arg, str) or not arg.startswith("-"):
                sys.exit(
                    f'cclaude: {path}: run.{pattern!r}: '
                    f'expected "--option=value" or "--option value", got {arg!r}'
                )
        run_args.append((expanded, args))
    return run_args


def container_args(work_dir, context_dirs, config):
    """Return the run command's mount arguments."""
    context_dirs = [resolve_dir(ctx) for ctx in context_dirs]
    dsts = Destinations(reserved=home_top_names([work_dir, *context_dirs]))
    mount_args = []
    if should_mount_work_dir(work_dir, config.code_dirs):
        work_dir_dst = dsts.dst_for(work_dir)
        dsts.claim(work_dir_dst, work_dir)
        mount_args += bind_mount(work_dir, work_dir_dst, "rw", config.selinux, config.runtime)
        mount_args += ["--workdir", str(work_dir_dst)]
        if (work_dir / ".git").is_dir():
            # Make the work dir's .git read-only on top of the read-write mount.
            dsts.claim(work_dir_dst / ".git", work_dir / ".git")
            mount_args += bind_mount(
                work_dir / ".git", work_dir_dst / ".git", "ro", config.selinux, config.runtime
            )
    else:
        mount_args += ["--workdir", str(CONTAINER_HOME)]
    mount_args += context_dir_mount_args(
        context_dirs, config.code_dirs, config.selinux, config.runtime, dsts
    )
    mount_args += matching_run_args(work_dir, config, dsts)
    return base_mount_args(config.selinux, config.runtime) + dsts.tmpfs_args() + mount_args


def resolve_dir(path):
    try:
        return Path(path).resolve(strict=True)
    except OSError as err:
        sys.exit(f"Error: {err}")


def home_top_names(paths):
    """Return the first path component under $HOME of each path inside it"""
    return {
        path.relative_to(HOME_DIR).parts[0]
        for path in paths
        if path != HOME_DIR and path.is_relative_to(HOME_DIR)
    }


@dataclass
class Destinations:
    """Container paths of mounts, for choosing and checking each mount's dst

    reserved holds top-level names under ~ that the work dir and CONTEXT_DIRs
    will use, so a mount from outside $HOME does not take one of them first.
    """
    reserved: set[str]
    mounts: dict[PurePosixPath, Path | None] = field(default_factory=dict)

    def dst_for(self, host_path):
        """Return the container path at which to mount host_path.

        A path under $HOME keeps its place relative to it. Any other path
        goes to ~/NAME, where NAME is its basename with -2, -3, ... appended
        if another mount already uses that name.
        """
        if contains_home(host_path):
            raise ValueError(f"cannot mount {host_path}: it contains your home directory")
        if host_path.is_relative_to(HOME_DIR):
            return CONTAINER_HOME / str(host_path.relative_to(HOME_DIR))
        taken = self.reserved | self.top_names()
        name = host_path.name
        n = 2
        while name in taken:
            name = f"{host_path.name}-{n}"
            n += 1
        return CONTAINER_HOME / name

    def claim(self, dst, src=None):
        """Record a mount at dst, with src for a bind mount.

        Raise ValueError if dst is already used, or if a bind mount would
        land inside another bind mount of a different host dir.
        """
        if dst in self.mounts:
            raise ValueError(f"{dst} is already used by another mount")
        for other_dst, other_src in self.mounts.items():
            if src is None or other_src is None:
                continue
            if dst.is_relative_to(other_dst):
                (outer_dst, outer_src), (inner_dst, inner_src) = (other_dst, other_src), (dst, src)
            elif other_dst.is_relative_to(dst):
                (outer_dst, outer_src), (inner_dst, inner_src) = (dst, src), (other_dst, other_src)
            else:
                continue
            if inner_src != outer_src / inner_dst.relative_to(outer_dst):
                raise ValueError(f"{dst} overlaps the mount of {other_src} at {other_dst}")
        self.mounts[dst] = src

    def top_names(self):
        return {
            dst.relative_to(CONTAINER_HOME).parts[0]
            for dst in self.mounts
            if dst != CONTAINER_HOME and dst.is_relative_to(CONTAINER_HOME)
        }

    def tmpfs_args(self):
        """Return a tmpfs for each top-level dir under ~ that holds mountpoints.

        Without one, the runtime would create the mountpoints in ~/.cclaude-home.
        Dotdirs are skipped because they hold the container's own files
        (e.g. ~/.local/bin/claude), as is a dir that is itself a mount.
        """
        args = []
        for name in sorted(self.top_names()):
            top = CONTAINER_HOME / name
            if name.startswith(".") or top in self.mounts:
                continue
            args += ["--tmpfs", f"{top}:rw,nosuid,nodev,noexec,size=16m"]
        return args


def contains_home(path):
    return HOME_DIR.is_relative_to(path)


def should_mount_work_dir(work_dir, code_dirs):
    if contains_home(work_dir):
        print(f"Not mounting WORK_DIR ({work_dir}): it contains your home directory.", file=sys.stderr)
        return False
    if expected_dir(work_dir, code_dirs) or confirm(
        f"Warning: WORK_DIR ({work_dir}) is not inside code_dirs ({format_paths(code_dirs)})",
        "Mount it anyway? [y/N] ",
    ):
        return True
    print("Not mounting WORK_DIR.", file=sys.stderr)
    return False


def expected_dir(path, code_dirs):
    """Return True if code_dirs is unset or path is strictly inside one of them"""
    return not code_dirs or any(
        path != code_dir and path.is_relative_to(code_dir) for code_dir in code_dirs
    )


def format_paths(paths):
    return ", ".join(str(path) for path in paths)


def confirm(warning, prompt):
    print(warning, file=sys.stderr)
    print(prompt, end="", file=sys.stderr, flush=True)
    reply = sys.stdin.readline()
    if not reply:
        sys.exit(1)
    return reply.strip().lower() in ("y", "yes")


def bind_mount(src, dst, mode, relabel, runtime):
    """Return args to bind mount src at dst with mode "rw" or "ro".

    docker's --mount cannot relabel and rejects "rw", so docker gets -v,
    which cannot take a path containing ":".
    """
    if runtime == "docker":
        if ":" in f"{src}{dst}":
            sys.exit(f"cclaude: docker cannot mount a path containing ':': {src}")
        return ["-v", f"{src}:{dst}:{mode}{',z' if relabel else ''}"]
    return ["--mount", f"type=bind,src={src},dst={dst},{mode}{',relabel=shared' if relabel else ''}"]


def base_mount_args(selinux, runtime):
    # keep-id maps the host user to the same UID in the container. Rootful
    # docker needs no mapping: --user alone runs as the host UID.
    userns_args = ["--userns=keep-id"] if runtime == "podman" else []
    label_args = [] if selinux else ["--security-opt", "label=disable"]
    return [
        *userns_args,
        "--user", f"{UID_N}:{GID_N}",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt", "no-new-privileges",
        *label_args,
        "--pids-limit", "256",
        "--memory", "2g",
        "--cpus", "2",
        "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=1g",
        "--tmpfs", "/run:rw,nosuid,nodev,noexec,size=64m",
        # Not relabeled: ensure_container_label labels it once instead.
        *bind_mount(CCLAUDE_HOME, CONTAINER_HOME, "rw", False, runtime),
    ]


def context_dir_mount_args(context_dirs, code_dirs, selinux, runtime, dsts):
    """Mount extra context dirs read-only, alongside WORK_DIR."""
    mount_args = []
    for ctx in context_dirs:
        if not contains_home(ctx) and not expected_dir(ctx, code_dirs) and not confirm(
            f"Warning: OTHER_CONTEXT_DIR ({ctx}) is not inside code_dirs ({format_paths(code_dirs)})",
            "Continue anyway? [y/N] ",
        ):
            sys.exit("Aborting.")
        try:
            dst = dsts.dst_for(ctx)
            dsts.claim(dst, ctx)
        except ValueError as err:
            sys.exit(f"cclaude: -x {ctx}: {err}")
        mount_args += bind_mount(ctx, dst, "ro", selinux, runtime)
    return mount_args


def matching_run_args(work_dir, config, dsts):
    """Return the config's run args for patterns matching the work dir."""
    runtime_args = []
    for pattern, args in config.run_args:
        if not path_matches(work_dir, pattern):
            continue
        for arg in args:
            option, value = split_option(arg)
            if option == "--mount":
                try:
                    # docker's --mount has no relabel option.
                    relabel = config.selinux and config.runtime == "podman"
                    value = expand_mount_options(value, relabel, dsts)
                except ValueError as err:
                    sys.exit(f"cclaude: {config.path}: run.{pattern!r}: {err}")
            if not value:
                runtime_args.append(option)
            elif option.startswith("--"):
                runtime_args.append(f"{option}={value}")
            else:
                runtime_args += [option, value]
    return runtime_args


def path_matches(path, pattern):
    """Return True if all of path matches the glob pattern.

    "*" matches within one path component and "**" matches any number of
    components, like Path.full_match in Python 3.13.
    """
    return parts_match(path.parts, PurePosixPath(pattern).parts)


def parts_match(parts, pattern_parts, after_root=False):
    if not pattern_parts:
        return not parts
    head, *rest = pattern_parts
    if head == "**":
        # A trailing "**" needs at least one component, except after the
        # root: "/a/**" does not match "/a", but "/**" matches "/".
        start = 0 if rest or after_root else 1
        return any(
            parts_match(parts[i:], rest, after_root=after_root and i == 0)
            for i in range(start, len(parts) + 1)
        )
    return (
        bool(parts)
        and fnmatch.fnmatchcase(parts[0], head)
        and parts_match(parts[1:], rest, after_root=parts[0] == "/")
    )


def split_option(arg):
    """Split "--option=value", "--option value" or "-o value" into (option, value).

    Short options are split only at a space, so "-oVALUE" and "-o=VALUE"
    are left for the runtime to parse.
    """
    if not arg.startswith("--"):
        option, _, value = arg.partition(" ")
        return option, value.strip()
    seps = [i for i in (arg.find("="), arg.find(" ")) if i != -1]
    if not seps:
        return arg, ""
    return arg[:min(seps)], arg[min(seps) + 1:].strip()


def expand_mount_options(options, relabel, dsts):
    """Fill in defaults for a config --mount value"""
    opts = dict(opt.partition("=")[::2] for opt in options.split(","))
    opts.setdefault("type", "bind")
    src_key = next((key for key in ("src", "source") if key in opts), None)
    dst_key = next((key for key in ("dst", "destination", "target") if key in opts), None)
    src = None
    default_dst = False
    if src_key and opts["type"] == "bind":
        src = Path(os.path.expanduser(opts[src_key]))
        if not src.is_absolute():
            raise ValueError(f"src must start with / or ~: {opts[src_key]}")
        if not src.exists():
            raise ValueError(f"src does not exist: {src}")
        src = src.resolve()
        opts[src_key] = str(src)
        if relabel and not opts.keys() & {"relabel", "z", "Z"}:
            opts["relabel"] = "shared"
        if not dst_key:
            dst_key, default_dst = "dst", True
            opts["dst"] = str(dsts.dst_for(src))
    if dst_key:
        try:
            dsts.claim(PurePosixPath(opts[dst_key]), src)
        except ValueError as err:
            hint = f"; set dst for {src}" if default_dst else ""
            raise ValueError(f"{err}{hint}") from None
    return ",".join(f"{key}={value}" if value else key for key, value in opts.items())


def builds(user_containerfile, runtime):
    """Return the image builds: the base image, then the user's image if any"""
    year, week, _ = datetime.date.today().isocalendar()
    build_args = [
        "--build-arg", f"TOOLS_STAMP={year}-{week:02d}",
        "--build-arg", f"USER_ID={UID_N}",
        "--build-arg", f"GROUP_ID={GID_N}",
    ]
    # docker has no "newer" policy; its --pull always checks the registry.
    image_builds = [Build(BASE_IMAGE, [
        "--pull=newer" if runtime == "podman" else "--pull",
        *build_args,
        "-f", str(CONTAINERFILE),
        "-t", BASE_IMAGE,
        str(CCLAUDE_DIR),
    ])]
    if user_containerfile.exists():
        # No --pull: it would look for the local base image in a registry.
        image_builds.append(Build(USER_IMAGE, [
            *build_args,
            "-f", str(user_containerfile),
            "-t", USER_IMAGE,
            str(user_containerfile.parent),
        ]))
    return image_builds


@dataclass(frozen=True)
class Build:
    image: str
    options: list[str]


def format_build(runtime, options):
    """Format a build command with one option per line"""
    return " \\\n    ".join([f"{runtime} build", *option_lines(options)])


def format_run(runtime, options, image_args):
    """Format a run command with one option per line"""
    image, *command = image_args
    lines = [
        f"{runtime} run",
        *option_lines(options),
        shlex.quote(image),
        *("    " + line for line in option_lines(command)),
    ]
    return " \\\n    ".join(lines)


def option_lines(args):
    """Group args into lines, one per option"""
    lines = []
    takes_value = False
    for arg in args:
        if takes_value and not arg.startswith("-"):
            lines[-1] += " " + shlex.quote(arg)
            takes_value = False
        else:
            lines.append(shlex.quote(arg))
            takes_value = arg.startswith("-")
    return lines


def check_runtime(runtime):
    """Exit if the runtime is not installed or is a docker cclaude cannot use"""
    if not shutil.which(runtime):
        sys.exit(f"cclaude: {runtime} not found")
    if runtime == "docker" and docker_is_rootless():
        sys.exit(
            "cclaude: rootless docker is not supported: files the container writes "
            "would be owned by a subordinate UID on the host. Use podman or rootful docker."
        )


def docker_is_rootless():
    result = subprocess.run(
        ["docker", "info", "--format", "{{json .SecurityOptions}}"],
        capture_output=True,
        text=True,
    )
    if result.returncode:
        sys.exit(f"cclaude: docker info failed:\n{result.stderr.rstrip()}")
    return "rootless" in result.stdout


def ensure_container_label(path):
    if not selinux_enabled():
        return
    try:
        context = os.getxattr(path, "security.selinux").decode()
    except OSError:
        context = ""
    if f":{SHARED_LABEL_TYPE}:" not in context:
        print(f"Labeling {path} as {SHARED_LABEL_TYPE} (one-time)...", file=sys.stderr)
        proc = subprocess.run(["chcon", "-R", "-t", SHARED_LABEL_TYPE, path])
        if proc.returncode:
            sys.exit(proc.returncode)


def selinux_enabled():
    return bool(shutil.which("selinuxenabled")) and subprocess.run(["selinuxenabled"]).returncode == 0


def build_images(image_builds, runtime, show_build):
    """Build the images, showing output only if one changed (or if show_build is set).

    Output is shown on the terminal's alternate screen while building, then
    replayed on the main screen if an image changed or a build failed.
    """
    befores = [image_id(build.image, runtime) for build in image_builds]
    sys.stdout.flush()
    used_altscreen = (
        sys.stdout.isatty()
        and not show_build
        and tput("smcup")
    )
    log = bytearray()
    for build in image_builds:
        status, output = run_build(runtime, build.options)
        log += output
        if status:
            break
    if used_altscreen:
        tput("rmcup")

    if status:
        print(f"{runtime} build failed:", file=sys.stderr, flush=True)
        if used_altscreen:
            sys.stderr.buffer.write(log)
        sys.exit(1)

    afters = [image_id(build.image, runtime) for build in image_builds]
    if used_altscreen and befores != afters:
        sys.stdout.buffer.write(log)
        sys.stdout.flush()

    # Remove the user image first: the old one is a child of the old base.
    for before, after in reversed(list(zip(befores, afters))):
        if before and before != after:
            remove_old_image(before, runtime)


def image_id(image, runtime):
    result = subprocess.run(
        [runtime, "image", "inspect", "--format", "{{.Id}}", image],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def tput(capability):
    """Emit a terminal capability. Return False if it failed or tput is missing."""
    try:
        return subprocess.run(["tput", capability], stderr=subprocess.DEVNULL).returncode == 0
    except OSError:
        return False


def run_build(runtime, options):
    """Run `RUNTIME build`, echoing its output. Return its exit status and output."""
    proc = subprocess.Popen(
        [runtime, "build", *options],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    log = bytearray()
    for chunk in iter(lambda: proc.stdout.read1(65536), b""):
        log += chunk
        sys.stdout.buffer.write(chunk)
        sys.stdout.flush()
    return proc.wait(), bytes(log)


def remove_old_image(image, runtime):
    result = subprocess.run(
        [runtime, "rmi", image],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if result.returncode:
        rmi_err = result.stdout.rstrip("\n").replace("\n", "\n  ")
        print(
            red(f"WARNING: could not remove previous cclaude image {image[:12]}; it is now orphaned.") + "\n"
            f"  {rmi_err}\n"
            f"  Remove it later with: {runtime} rmi {image[:12]}  (or: {runtime} image prune)",
            file=sys.stderr,
        )


def red(text):
    """Color text red if stderr is a terminal and NO_COLOR is not set."""
    if not sys.stderr.isatty() or os.environ.get("NO_COLOR"):
        return text
    return f"\033[31m{text}\033[0m"


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except KeyboardInterrupt:
        sys.exit(130)
