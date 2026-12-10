"""What each project folder's containers get: limits, extra mounts, PATH, environment variables and connectors.

Described in projects.toml (see projects.toml.example), read again whenever it changes, so an
edit applies to each folder's next container start without restarting the bot. The variables'
values live apart, in a secrets file (KEY=value lines, ~/.config/cot/secrets.env): the TOML only
names which folder gets which, so it can be shown or kept in git without leaking anything.
"""

import logging
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

log = logging.getLogger(__name__)

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The container's own: a project can't override them.
RESERVED = {"PATH", "HOME", "USER", "PWD", "SHELL", "HOSTNAME"}


@dataclass(frozen=True)
class Folder:
    cpus: str
    memory: str
    sandbox: bool = True  # false: its conversations run on the host, not in a container
    mounts: tuple[str, ...] = ()  # host paths it also sees, at the same path, "path[:rw]"
    path: str = ""  # prepended to PATH in its containers
    env: dict[str, str] = field(default_factory=dict)  # name -> value, from the secrets file
    connectors: tuple[str, ...] = ()  # claude.ai connectors its Claude may use, by name ("Google Calendar")


@dataclass(frozen=True)
class Spec:
    """The parsed file: defaults for every folder, and what each named one adds or changes."""
    defaults: dict
    projects: dict[str, dict]


def _path(p: str) -> str:
    return str(Path(p).expanduser())


def _mount(m: str) -> str:
    path, rw = (m[:-3], ":rw") if m.endswith(":rw") else (m.removesuffix(":ro"), "")
    return _path(path) + rw


def parse(text: str) -> Spec:
    """projects.toml's text into a Spec; ValueError if it doesn't make sense."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(str(e)) from None
    keys = {"cpus", "memory", "sandbox", "mounts", "path", "env", "app_env", "connectors"}  # app_env: appd's
    sections = {"defaults": data.get("defaults", {})} | {
        f"projects.{k}": v for k, v in data.get("projects", {}).items()
    }
    for where, s in sections.items():
        if not isinstance(s, dict):
            raise ValueError(f"[{where}] must be a table")
        if unknown := set(s) - keys:
            raise ValueError(f"[{where}]: unknown {', '.join(sorted(unknown))}")
        for k in ("mounts", "path", "env", "app_env", "connectors"):
            if not isinstance(s.get(k, []), list) or not all(isinstance(x, str) for x in s.get(k, [])):
                raise ValueError(f"[{where}] {k} must be a list of strings")
        for name in s.get("env", []) + s.get("app_env", []):
            if not NAME.fullmatch(name) or name in RESERVED or name.startswith("COT_"):
                raise ValueError(f"[{where}] env: {name!r} can't be passed to a container")
    if unknown := set(data) - {"defaults", "projects"}:
        raise ValueError(f"unknown {', '.join(sorted(unknown))}: only [defaults] and [projects.<folder>]")
    return Spec(sections["defaults"], {k.removeprefix("projects."): v for k, v in sections.items() if k != "defaults"})


def from_env(environ: dict[str, str]) -> str:
    """The DOCKER_* settings of a .env from before projects.toml, written as one."""
    def lst(items) -> str:
        return "[" + ", ".join(f'"{x}"' for x in items) + "]"

    projects: dict[str, list[str]] = {}
    for item in environ.get("DOCKER_LIMITS", "").replace(" ", "").split(","):
        folder, _, value = item.partition("=")
        if folder and value:
            cpus, _, memory = value.partition(":")
            if cpus:
                projects.setdefault(folder, []).append(f"cpus = {cpus}")
            if memory:
                projects.setdefault(folder, []).append(f'memory = "{memory}"')
    defaults = [f"cpus = {environ.get('DOCKER_CPUS') or 2}", f'memory = "{environ.get("DOCKER_MEMORY") or "4g"}"']
    for item in environ.get("DOCKER_MOUNTS", "").replace(" ", "").split(","):
        folder, _, paths = item.partition("=")
        if folder and paths:
            line = f"mounts = {lst(p for p in paths.split('+') if p)}"
            (defaults if folder == "*" else projects.setdefault(folder, [])).append(line)
    if path := [p for p in environ.get("DOCKER_PATH", "").replace(" ", "").split(":") if p]:
        defaults.append(f"path = {lst(path)}")
    for folder in filter(None, environ.get("DOCKER_EXCLUDE", "").replace(" ", "").split(",")):
        projects.setdefault(folder, []).append("sandbox = false")
    out = ["# Made from the DOCKER_* settings in .env, which no longer count. See projects.toml.example.", "",
           "[defaults]", *defaults]
    for folder, lines in projects.items():
        out += ["", f'[projects."{folder}"]', *lines]
    return "\n".join(out) + "\n"


class Projects:
    """projects.toml and the secrets file, read again when either changes."""

    def __init__(self, file: Path, secrets: Path):
        self.file, self.secrets = file, secrets
        self._seen: tuple = ()
        self._spec = Spec({}, {})
        self._values: dict[str, str] = {}

    def _stamp(self, p: Path) -> float | None:
        try:
            return p.stat().st_mtime
        except OSError:
            return None

    def _load(self) -> None:
        seen = (self._stamp(self.file), self._stamp(self.secrets))
        if seen == self._seen:
            return
        self._seen = seen
        if seen[0] is not None:
            try:
                self._spec = parse(self.file.read_text())
            except (OSError, ValueError) as e:
                # Keep the last good one: a typo shouldn't strip every container of its settings.
                log.error("%s: %s; keeping the settings read before", self.file, e)
        else:
            self._spec = Spec({}, {})
        self._values = {}
        if seen[1] is not None:
            if self.secrets.stat().st_mode & 0o077:
                log.warning("%s can be read by other users: chmod 600 it", self.secrets)
            self._values = {k: v for k, v in dotenv_values(self.secrets).items() if v is not None}

    def known(self) -> set[str]:
        """The folders named in the file."""
        self._load()
        return set(self._spec.projects)

    def folder(self, name: str) -> Folder:
        self._load()
        d, p = self._spec.defaults, self._spec.projects.get(name, {})
        names = list(dict.fromkeys(d.get("env", []) + p.get("env", [])))
        if missing := [n for n in names if n not in self._values]:
            log.warning("%s: %s not in %s", name, ", ".join(missing), self.secrets)
        return Folder(
            cpus=str(p.get("cpus", d.get("cpus", 2))),
            memory=str(p.get("memory", d.get("memory", "4g"))),
            sandbox=bool(p.get("sandbox", d.get("sandbox", True))),
            mounts=tuple(_mount(m) for m in d.get("mounts", []) + p.get("mounts", [])),
            path=":".join(_path(x) for x in d.get("path", []) + p.get("path", [])),
            env={n: self._values[n] for n in names if n in self._values},
            connectors=tuple(dict.fromkeys(d.get("connectors", []) + p.get("connectors", []))),
        )


def load(file: Path, secrets: Path) -> Projects:
    """Projects from file, first writing it from .env's DOCKER_* settings if it doesn't exist."""
    if not file.exists() and any(os.environ.get(k) for k in (
        "DOCKER_LIMITS", "DOCKER_MOUNTS", "DOCKER_PATH", "DOCKER_EXCLUDE", "DOCKER_CPUS", "DOCKER_MEMORY",
    )):
        text = from_env(dict(os.environ))
        parse(text)
        file.write_text(text)
        log.warning("Wrote %s from the DOCKER_* settings in .env: edit it from now on", file)
    return Projects(file, secrets)
