"""What the inline nube switch relies on nix to do, checked against real nix.

Everything runs in a store of its own under the test's tmp_path, so it needs neither
the network nor the host's store, and nothing outside it can keep a deleted path alive.
The flake inputs are local git repositories.
"""
import json
import shutil
import subprocess
import tarfile

import pytest

from qixos_rebuild import switch as admin_switch
from qixos_rebuild.config import eval_config
from qixos_rebuild.qrexec import qixos_switch


@pytest.fixture
def nix(tmp_path, monkeypatch):
    """Run nix against a store of the test's own. Set in the environment, so the code under
    test, which runs nix itself, uses the same store."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("NIX_CONFIG", f"experimental-features = nix-command flakes\nstore = {tmp_path / 'store'}")

    def run(*args, check=True):
        result = subprocess.run(["nix", *args], capture_output=True, text=True)
        if check:
            assert result.returncode == 0, result.stderr
        return result
    return run


def repo(path, files):
    """A git repository at path holding files, committed. Returns its git+file url."""
    path.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (path / name).write_text(text)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "c"], check=True)
    return f"git+file://{path}"


def root_inputs(lock_path):
    lock = json.loads(lock_path.read_text())
    return {name: lock["nodes"][node]["locked"] for name, node in lock["nodes"][lock["root"]]["inputs"].items()}


def test_nix_neither_fetches_nor_needs_a_locked_input_it_does_not_use(nix, tmp_path):
    """The first lock step of a template with `template.usesInputs` declares inputs it will not
    use, so that the lock keeps their pins. That costs nothing only because nix does not
    fetch an input that is locked and neither updated nor used: not to lock, not to update
    another input, not to evaluate, also when one of its inputs follows one that moved.

    Shown by deleting those inputs from the store and their repositories from disk."""
    early = repo(tmp_path / "early", {"e.nix": '"early-1"\n'})
    late = repo(tmp_path / "late", {"l.nix": '"late"\n'})
    dep = repo(tmp_path / "dep", {"d.nix": '"dep"\n'})
    later = repo(tmp_path / "later", {"flake.nix": f'''{{
      inputs.dep = {{ url = "{dep}"; flake = false; }};
      outputs = {{ dep, ... }}: {{ v = import "${{dep}}/d.nix"; }};
    }}'''})
    flake = tmp_path / "flake"
    flake.mkdir()
    (flake / "flake.nix").write_text(f'''{{
      inputs = {{
        early = {{ url = "{early}"; flake = false; }};
        late = {{ url = "{late}"; flake = false; }};
        later.url = "{later}";
        later.inputs.dep.follows = "early";
      }};
      outputs = {{ early, late, later, ... }}: {{
        uses-early = import "${{early}}/e.nix";
        uses-late = import "${{late}}/l.nix" + later.v;
      }};
    }}''')
    nix("flake", "lock", str(flake))
    pinned = root_inputs(flake / "flake.lock")

    archive = json.loads(nix("flake", "archive", "--json", str(flake)).stdout)
    unused = [archive["inputs"][name]["path"] for name in ("late", "later")]
    for path in unused:
        nix("store", "delete", path)
    for name in ("late", "later", "dep"):
        shutil.move(tmp_path / name, tmp_path / f"{name}-gone")
    assert all(nix("path-info", path, check=False).returncode != 0 for path in unused)

    nix("flake", "lock", str(flake))
    assert root_inputs(flake / "flake.lock") == pinned

    (tmp_path / "early" / "e.nix").write_text('"early-2"\n')
    repo(tmp_path / "early", {})
    nix("flake", "update", "early", "--flake", str(flake))
    moved = root_inputs(flake / "flake.lock")
    assert moved["early"] != pinned["early"]
    assert moved["late"] == pinned["late"] and moved["later"] == pinned["later"]

    assert nix("eval", "--raw", f"{flake}#uses-early").stdout == "early-2"
    # And they really are gone: what uses them cannot be evaluated.
    assert nix("eval", f"{flake}#uses-late", check=False).returncode != 0
    assert all(nix("path-info", path, check=False).returncode != 0 for path in unused)


def test_an_inline_cluster_switches_to_a_flake_nix_can_build_every_nube_from(nix, tmp_path, monkeypatch):
    """The admin's evaluation, what it ships, and the template's two lock steps around its
    switch, against real nix: the generated flake has to be valid nix, lock, and give each
    nube its configuration from the cluster's inputs, the flake inputs following the
    cluster's nixpkgs and the plain ones read as files. Only building NixOS is left out."""
    nixpkgs = repo(tmp_path / "nixpkgs", {"flake.nix": '{ outputs = _: { name = "the-cluster-nixpkgs"; }; }'})
    core = repo(tmp_path / "core", {"flake.nix": '''{
      outputs = _: { lib.mkNubeSystem = { nixpkgs }: nube: { inherit (nube) modules; pkgs = nixpkgs.name; }; };
    }'''})
    notes = repo(tmp_path / "notes", {"n.nix": '"from-the-notes"\n'})
    # A directory input with an input of its own, which nothing can fetch: following the
    # cluster's nixpkgs is the only way it evaluates.
    work = tmp_path / "work"
    (work / "community").mkdir(parents=True)
    (work / "community" / "flake.nix").write_text('''{
      inputs.nixpkgs.url = "path:/nonexistent";
      outputs = { nixpkgs, ... }: { blueprint = "blueprint-on-${nixpkgs.name}"; };
    }''')
    (work / "outer").mkdir()
    (work / "outer" / "flake.nix").write_text(f'''{{
      outputs = _: {{
        qixosConfigurations.x = {{
          managementTag = "t";
          baseTemplate = "b";
          nubeClusters.c = {{
            inputs = {{
              nixpkgs = "{nixpkgs}";
              qixCore = "{core}";
              community = {{ path = "../community"; }};
              notes = {{ url = "{notes}"; flake = false; }};
            }};
            template = {{
              properties.label = "black";
              usesInputs = [ "community" ];
              nube = i: {{ modules = [ i.community.blueprint ]; }};
            }};
            appVms.a = {{
              properties.label = "red";
              nube = i: {{ modules = [ i.community.blueprint (import "${{i.notes}}/n.nix") ]; }};
            }};
          }};
        }};
      }};
    }}''')
    repo(work, {})

    config = eval_config(f"{work / 'outer'}#x")
    sent = {}
    monkeypatch.setattr(admin_switch, "switch_protocol", lambda name, blob, archives: sent.update(
        blob=blob, archives={d: tmp_path / f"{d}.tar" for d in blob.tar_dirs},
        copies=[shutil.copy(a, tmp_path / f"{d}.tar") for d, a in zip(blob.tar_dirs, archives)]))
    admin_switch.ping_template("c", config.nube_clusters["c"], work / "outer", False, "qixosConfigurations.x")
    blob = sent["blob"]

    var = tmp_path / "var"
    monkeypatch.setattr(qixos_switch, "LOCAL_REPOS_DIR", var / "local-repos")
    monkeypatch.setattr(qixos_switch, "FLAKE_DIR", str(var / "flake"))
    monkeypatch.setattr(qixos_switch, "FLAKE_PATH", str(var / "flake" / "flake.nix"))
    monkeypatch.setattr(qixos_switch, "APPVM_FLAKES_DIR", var / "appvm-flakes")
    monkeypatch.setattr(qixos_switch, "ACTIVATION_DIR", var / "activation")
    monkeypatch.setattr(qixos_switch, "QUBES_HTTP_PROXY_URL", "")
    # As read_protocol unpacks them.
    for dir_name, archive in sent["archives"].items():
        with tarfile.open(archive) as tar:
            tar.extractall(var / "local-repos" / dir_name, filter="data")
        qixos_switch.make_git(var / "local-repos" / dir_name)
    built = []
    monkeypatch.setattr(qixos_switch, "run_build", lambda args, what, env: built.append(args))
    monkeypatch.setattr(qixos_switch, "activate_template", lambda: None)

    qixos_switch.build_and_switch(blob)

    flake = var / "flake"
    assert sorted(root_inputs(flake / "flake.lock")) == ["community", "nixpkgs", "notes", "outer", "qixCore"]
    template = json.loads(nix("eval", "--json", f"{flake}#nixosConfigurations.template").stdout)
    appvm = json.loads(nix("eval", "--json", f'{flake}#nixosConfigurations."a"').stdout)
    assert template == {"modules": ["blueprint-on-the-cluster-nixpkgs"], "pkgs": "the-cluster-nixpkgs"}
    assert appvm == {"modules": ["blueprint-on-the-cluster-nixpkgs", "from-the-notes"], "pkgs": "the-cluster-nixpkgs"}
    assert [args[0] for args in built] == ["nixos-rebuild", "nix"]
