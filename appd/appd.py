#!/usr/bin/env python3
"""appd: deploys each project's app (its compose file) as containers next to its agent's.

A host daemon, independent of the Telegram bot: once deployed, the app's containers are
plain Docker containers (restart policies bring them back), whether appd or the bot run
or not. appd is only needed to deploy them again.

Every folder directly under ROOT gets a socket, RUN/<folder>/app.sock; the bot mounts
that folder (and only that one) in the folder's agent container, so whoever talks on a
socket is that project. Over it, the `app` command asks for one of a few fixed actions
on the project's own compose file; nothing else can be asked. Before deploying, the
compose file, as Docker Compose resolves it, is checked against what an app may do: no
privileges, devices or host namespaces, no host paths but the project's own folder, and
CPU and memory limits within the project's share. What gets deployed is that checked
copy, not the file the agent may change meanwhile.

Usage: appd.py ROOT    (RUN: $XDG_RUNTIME_DIR/appd; state: ~/.local/state/appd)
Settings (environment): APPD_MAX_CPUS (default 2), APPD_MAX_MEMORY (default 2g).

Host paths an app may also bind-mount (a media library, say) are the user's call, in
~/.config/appd/mounts, out of the agents' reach: one "PROJECT PATH" per line (# comments).
A bigger share for a project, also the user's call, in ~/.config/appd/limits: one
"PROJECT CPUS MEMORY" per line (e.g. "crypto-sweep 2 3g").

Environment variables every service of a project gets: the `app_env` names of its
[projects."<folder>"] (and of [defaults]) in the bot's projects.toml (APPD_PROJECTS, default
next to this folder), their values from the bot's secrets file (APPD_SECRETS, default
~/.config/cot/secrets.env). Written to a file in appd's state, out of the project's folder,
and added last to each service's env_file, so it wins over the project's own .env.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
ACTIONS = ("deploy", "check", "stop", "restart", "status", "logs", "exec")
SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
DEPLOY_TIMEOUT = 30 * 60
EXIT_MARK = "\x00appd-exit "

# Service keys an app may use, after Compose has resolved the file. Anything else (privileged,
# cap_add, devices, pid/ipc/userns/cgroup, runtime, container_name, sysctls…) is refused.
SERVICE_KEYS = {
    "build", "image", "command", "entrypoint", "environment", "env_file", "working_dir", "user",
    "volumes", "ports", "expose", "networks", "network_mode", "restart", "deploy", "healthcheck",
    "depends_on", "labels", "logging", "stop_signal", "stop_grace_period", "init", "tty",
    "stdin_open", "tmpfs", "shm_size", "ulimits", "extra_hosts", "hostname", "domainname", "dns",
    "dns_search", "read_only", "cpus", "mem_limit", "memswap_limit", "mem_reservation",
    "pids_limit", "cpu_shares", "secrets", "configs", "profiles", "pull_policy", "platform",
    "scale", "cap_drop", "security_opt",
}
BUILD_KEYS = {
    "context", "dockerfile", "dockerfile_inline", "args", "target", "labels", "network",
    "shm_size", "extra_hosts", "platforms", "tags", "pull", "no_cache", "secrets",
    "additional_contexts", "ulimits",
}
TOP_KEYS = {"name", "services", "networks", "volumes", "secrets", "configs"}


class Refused(Exception):
    pass


def parse_size(value) -> int:
    if isinstance(value, (int, float)):
        return int(value)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?\s*", str(value).lower())
    if not m:
        raise Refused(f"can't read the size {value!r}")
    return int(float(m.group(1)) * 1024 ** "_kmgt".index(m.group(2) or "_"))


def inside(path: str, project: Path) -> bool:
    real = os.path.realpath(path)
    return real == str(project) or real.startswith(str(project) + os.sep)


def extra_mounts(name: str, file: Path) -> list[Path]:
    """The host paths the user lets project `name` bind-mount besides its folder."""
    paths = []
    try:
        lines = file.read_text().splitlines()
    except OSError:
        return paths
    for line in lines:
        parts = line.split("#", 1)[0].split(None, 1)
        if len(parts) == 2 and parts[0] == name:
            paths.append(Path(os.path.realpath(parts[1].strip())))
    return paths


def app_env(name: str, projects: Path, secrets: Path) -> dict[str, str]:
    """The variables projects.toml gives project `name`'s app, with their values; Refused if
    one has no value or the file can't be read (a deploy without them would half-work)."""
    try:
        data = tomllib.loads(projects.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise Refused(f"can't read {projects}: {e}") from None
    names = list(dict.fromkeys(data.get("defaults", {}).get("app_env", [])
                               + data.get("projects", {}).get(name, {}).get("app_env", [])))
    if not names:
        return {}
    values = {}
    try:
        lines = secrets.read_text().splitlines()
    except OSError as e:
        raise Refused(f"can't read {secrets}: {e}") from None
    for line in lines:
        key, eq, value = line.strip().removeprefix("export ").partition("=")
        if eq and not key.startswith("#"):
            value = value.strip()
            if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key.strip()] = value
    if missing := [n for n in names if n not in values]:
        raise Refused(f"{', '.join(missing)} (app_env) not in {secrets}")
    return {n: values[n] for n in names}


def project_limits(name: str, file: Path, cpus: float, memory: int) -> tuple[float, int]:
    """The project's share: the default, or the one the user gives it."""
    try:
        lines = file.read_text().splitlines()
    except OSError:
        return cpus, memory
    for line in lines:
        parts = line.split("#", 1)[0].split()
        if len(parts) == 3 and parts[0] == name:
            try:
                return float(parts[1]), parse_size(parts[2])
            except (ValueError, Refused) as e:
                log(f"{file}: bad line for {name}: {e}")
    return cpus, memory


def check(cfg: dict, project: Path, max_cpus: float, max_memory: int,
          extra: list[Path] = ()) -> list[str]:
    """Refuse what an app may not do; returns notes. `cfg` is Compose's resolved model
    (config --format json --no-env-resolution), paths already absolute."""
    def need_inside(path, what):
        if not isinstance(path, str) or not inside(path, project):
            raise Refused(f"{what} {path!r} is outside the project's folder")

    def own_name(item, key, kind):
        # A `name:` of its own would reach another app's (or any) volume or network on the host.
        if item.get("name") not in (None, f"{cfg.get('name')}_{key}"):
            raise Refused(f"{kind} {key!r}: a name of its own ({item['name']!r}) isn't allowed")

    for key in cfg:
        if key not in TOP_KEYS and not key.startswith("x-"):
            raise Refused(f"top-level {key!r} isn't allowed")
    for name, net in (cfg.get("networks") or {}).items():
        net = net or {}
        if net.get("external"):
            raise Refused(f"network {name!r}: external networks aren't allowed")
        if net.get("driver") not in (None, "bridge") or net.get("driver_opts"):
            raise Refused(f"network {name!r}: only plain bridge networks")
        own_name(net, name, "network")
    for name, vol in (cfg.get("volumes") or {}).items():
        vol = vol or {}
        if vol.get("external"):
            raise Refused(f"volume {name!r}: external volumes aren't allowed")
        if vol.get("driver") not in (None, "local") or vol.get("driver_opts"):
            raise Refused(f"volume {name!r}: only plain local volumes (no driver_opts)")
        own_name(vol, name, "volume")
    for kind in ("secrets", "configs"):
        for name, item in (cfg.get(kind) or {}).items():
            item = item or {}
            if item.get("external"):
                raise Refused(f"{kind} {name!r}: external isn't allowed")
            if "file" in item:
                need_inside(item["file"], f"{kind} {name!r} file")

    services = cfg.get("services") or {}
    if not services:
        raise Refused("the compose file has no services")
    cpus_total = 0.0
    memory_total = 0
    for name, svc in services.items():
        where = f"service {name!r}"
        for key in svc:
            if key not in SERVICE_KEYS:
                raise Refused(f"{where}: {key!r} isn't allowed")
        for opt in svc.get("security_opt") or []:
            if opt.replace("=", ":") not in ("no-new-privileges", "no-new-privileges:true"):
                raise Refused(f"{where}: security_opt {opt!r} isn't allowed")
        mode = svc.get("network_mode")
        if mode and mode not in ("host", "bridge", "none"):
            if not (mode.startswith("service:") and mode[8:] in services):
                raise Refused(f"{where}: network_mode {mode!r} isn't allowed")
        for env in svc.get("env_file") or []:
            need_inside(env["path"] if isinstance(env, dict) else env, f"{where}: env_file")
        for vol in svc.get("volumes") or []:
            kind = vol.get("type")
            if kind == "bind":
                if not any(inside(str(vol.get("source")), p) for p in extra):
                    need_inside(vol.get("source"), f"{where}: bind mount")
                if (vol.get("bind") or {}).get("propagation"):
                    raise Refused(f"{where}: bind propagation isn't allowed")
            elif kind == "volume":
                if vol.get("source") and vol["source"] not in (cfg.get("volumes") or {}):
                    raise Refused(f"{where}: volume {vol['source']!r} isn't one of the project's")
            elif kind != "tmpfs":
                raise Refused(f"{where}: {kind!r} mounts aren't allowed")
        build = svc.get("build")
        if build:
            for key in build:
                if key not in BUILD_KEYS:
                    raise Refused(f"{where}: build {key!r} isn't allowed")
            need_inside(build.get("context", ""), f"{where}: build context")
            if build.get("dockerfile"):
                need_inside(os.path.join(build["context"], build["dockerfile"]), f"{where}: dockerfile")
            for ctx_name, ctx in (build.get("additional_contexts") or {}).items():
                if not re.match(r"(docker-image|service)://", ctx):
                    need_inside(ctx, f"{where}: build context {ctx_name!r}")
        resources = (svc.get("deploy") or {}).get("resources") or {}
        if (resources.get("reservations") or {}).get("devices"):
            raise Refused(f"{where}: devices aren't allowed")
        limits = resources.get("limits") or {}
        cpus = limits.get("cpus", svc.get("cpus"))
        memory = limits.get("memory", svc.get("mem_limit"))
        if not cpus or not memory:
            raise Refused(f"{where}: set its CPU and memory limits "
                          "(deploy.resources.limits.cpus and .memory)")
        if svc.get("profiles"):
            continue  # never deployed (see harden): checked, but not counted
        replicas = (svc.get("deploy") or {}).get("replicas") or svc.get("scale") or 1
        cpus_total += float(cpus) * replicas
        memory_total += parse_size(memory) * replicas
    if cpus_total > max_cpus + 1e-9:
        raise Refused(f"its services add up to {cpus_total:g} CPUs; the project may use {max_cpus:g}")
    if memory_total > max_memory:
        raise Refused(f"its services add up to {memory_total / 2**20:.0f} MB of memory; "
                      f"the project may use {max_memory / 2**20:.0f} MB")
    return [f"{len(services)} service(s), {cpus_total:g} CPUs, {memory_total / 2**20:.0f} MB in all"]


def harden(cfg: dict) -> None:
    """What every app container gets, whatever its file says. Services under a profile are
    left out: `app` never starts them (a COMPOSE_PROFILES in the project's .env would)."""
    for name in [n for n, svc in cfg["services"].items() if svc.get("profiles")]:
        del cfg["services"][name]
    for svc in cfg["services"].values():
        opts = svc.setdefault("security_opt", [])
        if not any(o.startswith("no-new-privileges") for o in opts):
            opts.append("no-new-privileges:true")
        limits = svc.setdefault("deploy", {}).setdefault("resources", {}).setdefault("limits", {})
        if not limits.get("pids") and not svc.get("pids_limit"):
            limits["pids"] = 2048


class Project:
    def __init__(self, daemon: Appd, name: str, path: Path):
        self.daemon, self.name, self.path = daemon, name, path
        self.compose_name = "app-" + re.sub(r"[^a-z0-9_-]", "-", name.lower())
        self.deployed = daemon.state / f"{self.compose_name}.json"
        self.env_file = daemon.state / f"{self.compose_name}.env"
        self.lock = threading.Lock()
        self.dir = daemon.run / name
        self.server: socketserver.ThreadingUnixStreamServer | None = None

    def write_env(self, env: dict[str, str]) -> None:
        """The app's variables, in a file only we can read; none, no file."""
        if not env:
            self.env_file.unlink(missing_ok=True)
            return
        tmp = self.env_file.with_name(self.env_file.name + ".new")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            # Single quotes: Compose takes the value as it is, a "$" in it included.
            f.writelines(f"{k}='{v}'\n" if "'" not in v else f"{k}={v}\n" for k, v in env.items())
        tmp.replace(self.env_file)

    def extra(self) -> list[Path]:
        return extra_mounts(self.name, self.daemon.mounts_file)

    def compose_file(self) -> Path | None:
        return next((self.path / f for f in COMPOSE_FILES if (self.path / f).is_file()), None)

    def docker(self, *args: str, out=None, timeout: float | None = 300) -> int:
        """Runs docker with only PATH and HOME: nothing of appd's environment reaches the
        compose file's ${…}."""
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/")}
        proc = subprocess.Popen(["docker", *args], cwd=self.path, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        timer = threading.Timer(timeout, proc.kill) if timeout else None
        if timer:
            timer.start()
        try:
            for line in proc.stdout:
                if out:
                    out(line)
            return proc.wait()
        finally:
            if timer:
                timer.cancel()

    def compose_args(self) -> list[str]:
        args = ["compose", "-p", self.compose_name]
        if self.deployed.exists():
            args += ["-f", str(self.deployed), "--project-directory", str(self.path)]
        return args

    def resolved(self, out) -> dict:
        file = self.compose_file()
        if not file:
            raise Refused(f"no compose file in {self.path} ({', '.join(COMPOSE_FILES)})")
        lines: list[str] = []
        code = self.docker("compose", "-p", self.compose_name, "-f", str(file), "--project-directory",
                           str(self.path), "config", "--format", "json", "--no-env-resolution",
                           out=lines.append, timeout=120)
        text = "".join(lines)
        if code:
            raise Refused("Compose can't read the file:\n" + text.strip())
        try:
            return json.loads(text[text.index("{"):])
        except ValueError as e:
            raise Refused(f"can't read Compose's output: {e}") from None

    def verify_mounts(self) -> str | None:
        """Mount sources as Docker resolved them (a path swapped for a symlink after the check
        shows here): anything outside the project takes the app down."""
        label = f"label=com.docker.compose.project={self.compose_name}"
        ids = subprocess.run(["docker", "ps", "-aq", "--filter", label], capture_output=True, text=True).stdout.split()
        if not ids:
            return None
        info = subprocess.run(["docker", "inspect", "-f", "{{range .Mounts}}{{.Type}} {{.Source}}\n{{end}}", *ids],
                              capture_output=True, text=True).stdout
        for line in info.splitlines():
            kind, _, source = line.partition(" ")
            if kind == "bind" and not any(inside(source, p) for p in [self.path, *self.extra()]):
                return source
        return None

    def run(self, action: str, args: list[str], out) -> int:
        if action not in ACTIONS:
            out(f"unknown action {action!r}; one of: {', '.join(ACTIONS)}\n")
            return 2
        if action in ("deploy", "check"):
            if not self.lock.acquire(blocking=False):
                out("a deploy of this app is already running\n")
                return 1
            try:
                return self.deploy(out, only_check=action == "check")
            finally:
                self.lock.release()
        if action == "status":
            return self.docker(*self.compose_args(), "ps", "-a", out=out)
        if action == "logs":
            tail = args[0] if args and args[0].isdigit() else "100"
            return self.docker(*self.compose_args(), "logs", "--no-color", "--timestamps",
                               "--tail", str(min(int(tail), 5000)), out=out)
        if action == "exec":
            # A command in one of the app's running containers, no TTY nor stdin; the exec's
            # options are appd's, whatever the arguments say.
            if len(args) < 2 or not SERVICE.fullmatch(args[0]):
                out("usage: app exec SERVICE COMMAND [ARGS...]\n")
                return 2
            if not self.deployed.exists():
                out("the app isn't deployed\n")
                return 1
            return self.docker(*self.compose_args(), "exec", "-T", args[0], *args[1:], out=out,
                               timeout=DEPLOY_TIMEOUT)
        if action == "stop":
            return self.docker(*self.compose_args(), "down", "--remove-orphans", out=out)
        return self.docker(*self.compose_args(), "restart", out=out)

    def deploy(self, out, only_check: bool) -> int:
        try:
            cfg = self.resolved(out)
            cpus, memory = project_limits(self.name, self.daemon.limits_file, self.daemon.max_cpus,
                                          self.daemon.max_memory)
            notes = check(cfg, self.path.resolve(), cpus, memory, self.extra())
            env = app_env(self.name, self.daemon.projects_file, self.daemon.secrets_file)
            if env:
                notes.append("variables " + ", ".join(env))
        except Refused as e:
            out(f"refused: {e}\n")
            return 1
        out("ok: " + "; ".join(notes) + "\n")
        if only_check:
            return 0
        harden(cfg)
        cfg["name"] = self.compose_name
        self.write_env(env)
        if env:
            for svc in cfg["services"].values():
                svc["env_file"] = [*svc.get("env_file", []), {"path": str(self.env_file), "required": True}]
        tmp = self.deployed.with_suffix(".new")
        tmp.write_text(json.dumps(cfg, indent=1))  # Compose's output keeps "$" escaped as "$$"
        tmp.replace(self.deployed)
        code = self.docker("--log-level", "error", *self.compose_args(), "--progress", "plain", "up", "-d",
                           "--build", "--remove-orphans", out=out, timeout=DEPLOY_TIMEOUT)
        outside = self.verify_mounts()
        if outside:
            self.docker(*self.compose_args(), "down", out=None)
            out(f"refused: a container got {outside} mounted, outside the project; the app was taken down\n")
            return 1
        return code

    def handle(self, conn: socket.socket) -> None:
        f = conn.makefile("rw", encoding="utf-8", errors="replace", newline="\n")
        try:
            request = json.loads(f.readline() or "{}")
            action = str(request.get("action", ""))
            args = [str(a)[:65536] for a in request.get("args") or []][:256]
        except ValueError:
            action, args = "", []

        def out(text: str) -> None:
            try:
                f.write(text)
                f.flush()
            except OSError:
                pass

        try:
            code = self.run(action, args, out)
        except Exception as e:  # noqa: BLE001 - tell the client, keep serving
            out(f"appd error: {e}\n")
            code = 1
        out(f"{EXIT_MARK}{code}\n")
        log(f"{self.name}: {action} -> {code}")

    def start(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        sock = self.dir / "app.sock"
        sock.unlink(missing_ok=True)
        project = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                project.handle(self.request)

        self.server = socketserver.ThreadingUnixStreamServer(str(sock), Handler)
        self.server.daemon_threads = True
        os.chmod(sock, 0o600)
        # The bot mounts this folder only in the container of the agent working at this path.
        (self.dir / "project").write_text(str(self.path) + "\n")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        shutil.rmtree(self.dir, ignore_errors=True)


class Appd:
    def __init__(self, root: Path, run: Path, state: Path, max_cpus: float, max_memory: int):
        self.root, self.run, self.state = root, run, state
        self.max_cpus, self.max_memory = max_cpus, max_memory
        self.projects: dict[str, Project] = {}
        config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        self.mounts_file = config / "appd" / "mounts"
        self.limits_file = config / "appd" / "limits"
        here = Path(__file__).resolve().parent
        self.projects_file = Path(os.environ.get("APPD_PROJECTS") or here.parent / "projects.toml").expanduser()
        self.secrets_file = Path(os.environ.get("APPD_SECRETS") or config / "cot" / "secrets.env").expanduser()

    def scan(self) -> None:
        names = {p.name for p in self.root.iterdir()
                 if p.is_dir() and not p.name.startswith(".") and not p.is_symlink()}
        for name in sorted(names - self.projects.keys()):
            project = Project(self, name, self.root / name)
            project.start()
            self.projects[name] = project
        for name in sorted(self.projects.keys() - names):
            self.projects.pop(name).close()

    def serve(self) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        self.run.mkdir(parents=True, exist_ok=True)
        os.chmod(self.run, 0o700)
        log(f"serving {self.root} ({self.max_cpus:g} CPUs, {self.max_memory // 2**20} MB per app)")
        while True:
            try:
                self.scan()
            except OSError as e:
                log(f"scan failed: {e}")
            time.sleep(30)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def main() -> None:
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_dir():
        sys.exit(__doc__)
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    appd = Appd(Path(sys.argv[1]).resolve(), Path(runtime) / "appd",
                Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "appd",
                float(os.environ.get("APPD_MAX_CPUS", "2")), parse_size(os.environ.get("APPD_MAX_MEMORY", "2g")))
    appd.serve()


if __name__ == "__main__":
    main()
