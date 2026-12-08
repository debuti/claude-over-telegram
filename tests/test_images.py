"""Each folder's containers run the image picked for it: Android's brings KVM."""

from pathlib import Path
from types import SimpleNamespace

from cot.bot import Bot
from cot.projects import Projects


def bot(tmp_path: Path, picked: dict[str, str]) -> Bot:
    b = object.__new__(Bot)
    b.cfg = SimpleNamespace(
        docker=True, docker_android=("4", "8g"), state_dir=tmp_path, cache_ttl="auto",
        projects=Projects(tmp_path / "projects.toml", tmp_path / "secrets.env"),
    )
    b.cli_path, b.cli_env = "/wrapper", {"COT_CLAUDE": "/claude"}
    b.images = {"basic": "cot-agent:b", "android": "cot-agent-android:a"}
    b.folder_images = picked
    b._cli_settings = lambda: {}
    return b


def test_android_folder_gets_its_image_and_kvm(tmp_path):
    env = bot(tmp_path, {"app": "android"})._runner(tmp_path / "app")["cli_env"]
    assert env["COT_IMAGE"] == "cot-agent-android:a" and env["COT_KVM"] == "1"


def test_unpicked_folder_runs_the_basic_image_without_kvm(tmp_path):
    env = bot(tmp_path, {"app": "android"})._runner(tmp_path / "web")["cli_env"]
    assert env["COT_IMAGE"] == "cot-agent:b" and "COT_KVM" not in env


def test_android_folder_gets_at_least_android_limits(tmp_path):
    b = bot(tmp_path, {"app": "android", "big": "android"})
    (tmp_path / "projects.toml").write_text('[projects.big]\ncpus = 6\nmemory = "4g"\n')
    assert b._runner(tmp_path / "app")["cli_env"]["COT_CPUS"] == "4"
    assert b._runner(tmp_path / "app")["cli_env"]["COT_MEMORY"] == str(8 * 1024**3)
    env = b._runner(tmp_path / "big")["cli_env"]
    assert (env["COT_CPUS"], env["COT_MEMORY"]) == ("6", str(8 * 1024**3))
