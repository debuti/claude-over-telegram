import copy
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("appd", Path(__file__).parent.parent / "appd" / "appd.py")
appd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(appd)

P = Path("/srv/proj")
LIMITS = {"deploy": {"resources": {"limits": {"cpus": 0.5, "memory": "268435456"}}}}


def cfg(**svc):
    return {"name": "x", "services": {"web": {"image": "a", **copy.deepcopy(LIMITS), **svc}}}


def ok(c):
    return appd.check(c, P, 2, 2 * 2**30)


def refused(c, text):
    with pytest.raises(appd.Refused, match=text):
        ok(c)


def test_plain_app_passes():
    ok(cfg(volumes=[{"type": "bind", "source": "/srv/proj/data", "target": "/d"}],
           network_mode="host", env_file=[{"path": "/srv/proj/.env"}], build={"context": "/srv/proj"}))


@pytest.mark.parametrize("key", ["privileged", "cap_add", "devices", "pid", "userns_mode", "container_name"])
def test_dangerous_keys_refused(key):
    refused(cfg(**{key: True}), repr(key))


def test_host_paths_refused():
    refused(cfg(volumes=[{"type": "bind", "source": "/var/run/docker.sock", "target": "/s"}]), "outside")
    refused(cfg(volumes=[{"type": "bind", "source": "/srv/proj/../other", "target": "/s"}]), "outside")
    refused(cfg(env_file=[{"path": "/srv/other/.env"}]), "outside")
    refused(cfg(build={"context": "/srv/proj", "dockerfile": "../../etc/x"}), "outside")
    refused(cfg(build={"context": "/srv/proj", "ssh": ["default"]}), "ssh")
    refused({**cfg(), "secrets": {"s": {"file": "/home/u/.ssh/id_rsa"}}}, "outside")


def test_volumes_and_networks():
    refused({**cfg(), "volumes": {"v": {"external": True}}}, "external")
    refused({**cfg(), "volumes": {"v": {"driver_opts": {"o": "bind", "device": "/"}}}}, "driver_opts")
    refused({**cfg(), "volumes": {"v": {"name": "app-other_data"}}}, "name of its own")
    refused({**cfg(), "networks": {"n": {"name": "bridge"}}}, "name of its own")
    ok({**cfg(), "volumes": {"v": {"name": "x_v"}}, "networks": {"default": {"name": "x_default"}}})
    refused(cfg(network_mode="container:other"), "network_mode")
    refused(cfg(security_opt=["seccomp=unconfined"]), "security_opt")


def test_limits_required_and_capped():
    c = cfg()
    del c["services"]["web"]["deploy"]
    refused(c, "limits")
    c = cfg()
    c["services"]["web"]["deploy"]["replicas"] = 5
    refused(c, "CPUs")


def test_harden_adds_no_new_privileges_and_pids():
    c = cfg()
    appd.harden(c)
    web = c["services"]["web"]
    assert "no-new-privileges:true" in web["security_opt"]
    assert web["deploy"]["resources"]["limits"]["pids"] == 2048


def test_profiled_services_not_counted_nor_deployed():
    c = cfg()
    c["services"]["batch"] = {"image": "a", "profiles": ["batch"],
                              "deploy": {"resources": {"limits": {"cpus": 2, "memory": "2g"}}}}
    ok(c)
    c["services"]["batch"]["privileged"] = True
    refused(c, "privileged")
    del c["services"]["batch"]["privileged"]
    appd.harden(c)
    assert list(c["services"]) == ["web"]


def test_extra_mounts_from_the_users_list(tmp_path):
    f = tmp_path / "mounts"
    f.write_text("# media\nother /srv/x\nproj /srv/media  # library\n")
    extra = appd.extra_mounts("proj", f)
    assert extra == [Path("/srv/media")]
    c = cfg(volumes=[{"type": "bind", "source": "/srv/media/tv", "target": "/m"}])
    appd.check(c, P, 2, 2 * 2**30, extra)
    refused(c, "outside")
    assert appd.extra_mounts("proj", tmp_path / "missing") == []


def test_project_limits_from_the_users_list(tmp_path):
    f = tmp_path / "limits"
    assert appd.project_limits("p", f, 2, 2 * 2**30) == (2, 2 * 2**30)
    f.write_text("# a comment\nother 4 8g\np 2 3g  # more\n")
    assert appd.project_limits("p", f, 2, 2 * 2**30) == (2.0, 3 * 2**30)
    assert appd.project_limits("q", f, 1, 5) == (1, 5)


def test_exec_needs_a_service_and_a_command(tmp_path):
    d = appd.Appd(tmp_path, tmp_path / "run", tmp_path / "state", 2, 2**31)
    p = appd.Project(d, "p", tmp_path)
    lines = []
    assert p.run("exec", ["-p", "id"], lines.append) == 2
    assert p.run("exec", ["web"], lines.append) == 2
    assert p.run("exec", ["web", "id"], lines.append) == 1 and "isn't deployed" in lines[-1]


def test_app_env_takes_its_names_from_projects_toml_and_values_from_secrets(tmp_path):
    projects, secrets = tmp_path / "projects.toml", tmp_path / "secrets.env"
    projects.write_text('[defaults]\napp_env = ["A"]\n[projects.x]\napp_env = ["B"]\nenv = ["C"]\n')
    secrets.write_text("A=1\nexport B='two words'\n# B=no\nC=3\n")
    assert appd.app_env("x", projects, secrets) == {"A": "1", "B": "two words"}
    assert appd.app_env("y", projects, secrets) == {"A": "1"}
    assert appd.app_env("x", tmp_path / "none.toml", secrets) == {}
    secrets.write_text("A=1\n")
    with pytest.raises(appd.Refused, match="B"):
        appd.app_env("x", projects, secrets)
