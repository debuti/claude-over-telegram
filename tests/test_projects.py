"""projects.toml: each folder's limits, mounts, PATH and variables, the values from the secrets file."""

import os
from pathlib import Path

import pytest

from cot import projects
from cot.projects import Projects

TOML = """
[defaults]
cpus = 2
memory = "4g"
mounts = ["~/.config/.wrangler:rw", "/opt/tools"]
env = ["CLOUDFLARE_API_TOKEN"]

[projects.chains-out]
cpus = 4
env = ["CLAUDE_CODE_OAUTH_TOKEN", "MISSING"]

[projects.host]
sandbox = false
"""


def make(tmp_path: Path, toml: str = TOML) -> Projects:
    (tmp_path / "p.toml").write_text(toml)
    s = tmp_path / "s.env"
    s.write_text("CLOUDFLARE_API_TOKEN=cf\nCLAUDE_CODE_OAUTH_TOKEN=oat\nUNUSED=x\n")
    s.chmod(0o600)
    return Projects(tmp_path / "p.toml", s)


def test_folder_merges_defaults_and_its_own(tmp_path):
    f = make(tmp_path).folder("chains-out")
    assert (f.cpus, f.memory, f.sandbox) == ("4", "4g", True)
    assert f.mounts == (str(Path.home() / ".config/.wrangler") + ":rw", "/opt/tools")
    assert f.env == {"CLOUDFLARE_API_TOKEN": "cf", "CLAUDE_CODE_OAUTH_TOKEN": "oat"}


def test_other_folders_get_only_the_defaults(tmp_path):
    p = make(tmp_path)
    assert p.folder("web").env == {"CLOUDFLARE_API_TOKEN": "cf"}
    assert p.folder("host").sandbox is False


def test_edits_apply_without_restart_and_a_broken_file_keeps_the_last_good(tmp_path):
    p = make(tmp_path)
    assert p.folder("web").cpus == "2"
    (tmp_path / "p.toml").write_text("[projects.web]\ncpus = 8\n")
    os.utime(tmp_path / "p.toml", (1, 1))
    assert p.folder("web").cpus == "8"
    (tmp_path / "p.toml").write_text("[projects.web\n")
    assert p.folder("web").cpus == "8"


def test_no_file_means_defaults(tmp_path):
    f = Projects(tmp_path / "none.toml", tmp_path / "none.env").folder("x")
    assert (f.cpus, f.memory, f.sandbox, f.mounts, f.env) == ("2", "4g", True, (), {})


@pytest.mark.parametrize("bad", [
    "[projects.x]\nenv = ['PATH']\n", "[projects.x]\nenv = ['COT_NAME']\n", "[projects.x]\nenv = ['A-B']\n",
    "[projects.x]\nlimits = 1\n", "[other]\n", "[projects.x]\nmounts = '/a'\n",
])
def test_bad_files_are_refused(bad):
    with pytest.raises(ValueError):
        projects.parse(bad)


def test_old_env_settings_become_the_same_toml(tmp_path):
    text = projects.from_env({
        "DOCKER_EXCLUDE": "a,b", "DOCKER_LIMITS": "big=4,mem=2:8g",
        "DOCKER_MOUNTS": "*=/x+/y:rw,tp=/w", "DOCKER_PATH": "/bin1:/bin2",
    })
    p = make(tmp_path, text)
    assert p.folder("a").sandbox is False and p.folder("b").sandbox is False
    assert (p.folder("big").cpus, p.folder("big").memory) == ("4", "4g")
    assert (p.folder("mem").cpus, p.folder("mem").memory) == ("2", "8g")
    assert p.folder("tp").mounts == ("/x", "/y:rw", "/w") and p.folder("z").mounts == ("/x", "/y:rw")
    assert p.folder("z").path == "/bin1:/bin2"


def test_connectors_add_to_the_defaults(tmp_path):
    p = make(tmp_path, '[defaults]\nconnectors = ["Google Calendar"]\n[projects.mail]\nconnectors = ["Gmail"]\n')
    assert p.folder("web").connectors == ("Google Calendar",)
    assert p.folder("mail").connectors == ("Google Calendar", "Gmail")
    assert Projects(tmp_path / "none.toml", tmp_path / "none.env").folder("x").connectors == ()


def test_connectors_must_be_names():
    with pytest.raises(ValueError):
        projects.parse("[defaults]\nconnectors = \"Gmail\"\n")
