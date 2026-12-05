"""Runs each conversation's Claude in its own Docker container (SANDBOX_DOCKER).

The SDK is pointed at claude-docker.sh instead of the claude binary; that script
starts the real binary in the conversation's container, limited in CPU and memory,
which sees only the conversation's folder and the user's Claude and git settings.
Containers outlive Claude (and the bot) while something runs in them.
"""

import getpass
import hashlib
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path

import claude_agent_sdk

from .config import REPO_DIR, Config

log = logging.getLogger(__name__)

WRAPPER = Path(__file__).with_name("claude-docker.sh")
DOCKERFILE = REPO_DIR / "docker" / "Dockerfile"
ANDROID_DOCKERFILE = REPO_DIR / "docker" / "Dockerfile.android"
# What runs in an idle container: its init, the process keeping it up, a Claude on its way out.
KEEPERS = {"docker-init", "sleep", "claude"}
# Daemons that never quit by themselves (adb's server, Gradle's and Kotlin's): they don't
# keep a container either, or it would never go (claude-docker.sh's busy() does the same).
DAEMONS = re.compile(r"adb .*fork-server|GradleDaemon|KotlinCompileDaemon")


def busy(ps_args: str) -> list[str]:
    """What still works in a container, from `docker top NAME -eo pid,args`."""
    found = []
    for line in ps_args.splitlines()[1:]:
        fields = line.split(None, 1)
        if len(fields) < 2 or DAEMONS.search(fields[1]):
            continue
        name = fields[1].split()[0].rsplit("/", 1)[-1]
        if name not in KEEPERS:
            found.append(name)
    return found


def _docker(*args: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], check=check, text=True, **kwargs)


# The images a folder can run in: the basic one, and Android's built on top of it.
IMAGES = ("basic", "android")


def _build(image: str, dockerfile: Path, build_args: dict[str, str]) -> None:
    if _docker("image", "inspect", image, capture_output=True, check=False).returncode != 0:
        log.info("building %s (the first time takes a few minutes)", image)
        _docker(
            "build", "-t", image, "-f", str(dockerfile),
            *(a for k, v in build_args.items() for a in ("--build-arg", f"{k}={v}")),
            str(dockerfile.parent),
        )


def _images() -> dict[str, str]:
    """Build the images unless these Dockerfiles and user already have them."""
    build_args = {
        "USER_NAME": getpass.getuser(),
        "USER_ID": str(os.getuid()),
        "GROUP_ID": str(os.getgid()),
        "HOME_DIR": str(Path.home()),
    }
    digest = hashlib.sha256(DOCKERFILE.read_bytes() + repr(sorted(build_args.items())).encode()).hexdigest()
    basic = f"cot-agent:{digest[:12]}"
    _build(basic, DOCKERFILE, build_args)
    android = f"cot-agent-android:{hashlib.sha256(basic.encode() + ANDROID_DOCKERFILE.read_bytes()).hexdigest()[:12]}"
    _build(android, ANDROID_DOCKERFILE, {"BASE": basic})
    return {"basic": basic, "android": android}


def stop_claude(name: str) -> None:
    """docker exec leaves Claude running when its connection closes; alone, it would go on
    acting on finished background jobs with nobody to read it."""
    _docker("exec", name, "pkill", "-x", "claude", capture_output=True, check=False)


def agent_name(label: str, chat_id: int, thread_id: int | None) -> str:
    """cot-<topic or folder>-<topic id>: tells conversations apart in docker ps."""
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:40] or "chat"
    return f"cot-{slug}-{thread_id or abs(chat_id)}"


def any_running() -> bool:
    """True while an agent container runs, or if that can't be told."""
    ps = _docker("ps", "-q", "--filter", "label=cot.agent=1", capture_output=True, check=False)
    return ps.returncode != 0 or bool(ps.stdout.strip())


def reap(name: str) -> None:
    """End Claude in the container, and remove it unless something else still runs there."""
    stop_claude(name)
    top = _docker("top", name, "-eo", "pid,args", capture_output=True, check=False)
    if top.returncode == 0:  # not running: nothing to wait for
        if working := busy(top.stdout):
            log.info("keeping %s, still running: %s", name, ", ".join(working[:5]))
            return
    _docker("rm", "-f", name, capture_output=True, check=False)


def size_bytes(size: str) -> int:
    """"4g" and the like, as docker reads them, in bytes."""
    units = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}
    size = size.strip().lower().removesuffix("b") or "0"
    unit = size[-1] if size[-1] in units else "b"
    return int(float(size.rstrip("bkmgt")) * units[unit])


def limits(cpus: str, memory: str) -> dict[str, str]:
    """Env for claude-docker.sh; swap as much again as memory, as docker does by default."""
    mem = size_bytes(memory)
    return {"COT_CPUS": cpus, "COT_MEMORY": str(mem), "COT_MEMORY_SWAP": str(2 * mem)}


def bundled_cli() -> str:
    return str(Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude")


def prepare(cfg: Config, keep: set[str] = frozenset()) -> tuple[str, dict[str, str], dict[str, str]]:
    """Images ready and leftovers gone, but for those in keep (waiting for an alarm);
    returns the CLI path, the env to give the SDK and the image of each kind."""
    if not shutil.which("docker"):
        raise SystemExit("SANDBOX_DOCKER is on but docker is not installed (or set SANDBOX_DOCKER=false)")
    try:
        _docker("info", capture_output=True)
    except subprocess.CalledProcessError:
        raise SystemExit(
            "SANDBOX_DOCKER is on but docker is not usable by this user (or set SANDBOX_DOCKER=false)"
        ) from None

    # Containers whose work is done; those still running something are kept.
    names = _docker("ps", "-a", "--filter", "label=cot.agent=1", "--format", "{{.Names}}", capture_output=True)
    for name in names.stdout.split():
        if name in keep:
            stop_claude(name)
        else:
            reap(name)

    claude = cfg.cli_path or bundled_cli()
    # The SDK checks the CLI version on every connect: a whole container each time.
    os.environ["CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"] = "1"
    env = {"COT_CLAUDE": str(Path(claude).resolve())}
    return str(WRAPPER), env, _images()
