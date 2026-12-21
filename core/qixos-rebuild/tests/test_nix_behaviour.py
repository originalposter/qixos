"""Checks against real nix what the inline nube switch relies on nix to do.

Each test runs nix in its own store under tmp_path. It needs neither the network nor the
host's store, and nothing outside it can keep a deleted path alive. The flake inputs are
local git repositories.
"""
import io
import json
import shutil
import subprocess
import tarfile

import pytest

from qixos_rebuild import relock as relock_module
from qixos_rebuild import switch as admin_switch
from qixos_rebuild.config import eval_config
from qixos_rebuild.qrexec import lock_flakes, protocol, qixos_switch


@pytest.fixture
def nix(tmp_path, monkeypatch):
    """Run nix against a store of the test's own. The store is set in the environment, so
    the code under test uses it too when it runs nix itself."""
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
    """Make a git repository at path that holds files, committed. Returns its git+file url."""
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


def test_updating_one_input_by_name_leaves_the_others_where_they_are(nix, tmp_path):
    """`relock --input` relies on it. Both inputs have moved on since they were locked, and
    the disposable's own code is asked for one of them."""
    flake = tmp_path / "flake"
    flake.mkdir()
    urls = {name: repo(tmp_path / name, {"f.nix": '"1"\n'}) for name in ("asked", "other")}
    (flake / "flake.nix").write_text("{ inputs = { %s }; outputs = _: { }; }" % " ".join(
        f'{name} = {{ url = "{url}"; flake = false; }};' for name, url in urls.items()))
    nix("flake", "lock", str(flake))
    before = root_inputs(flake / "flake.lock")

    for name in urls:
        (tmp_path / name / "f.nix").write_text('"2"\n')
        repo(tmp_path / name, {})
    answer = io.BytesIO()
    assert lock_flakes.lock_dir(flake, ".", answer, ["asked"])
    (flake / "flake.lock").write_bytes(answer.getvalue())

    after = root_inputs(flake / "flake.lock")
    assert after["other"] == before["other"]
    assert after["asked"]["rev"] != before["asked"]["rev"]


def test_nix_neither_fetches_nor_needs_a_locked_input_it_does_not_use(nix, tmp_path):
    """The first lock step of a template with `template.usesInputs` declares inputs the
    template does not use, so that the lock keeps their pins. That costs nothing only
    because nix does not fetch an input that is locked and neither updated nor used. It
    does not fetch it to lock, to update another input, or to evaluate. This also holds
    when one of the input's own inputs follows an input that moved.

    The test deletes those inputs from the store and their repositories from disk, and
    then runs each of those commands."""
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
    # The inputs really are gone, because what uses them cannot be evaluated.
    assert nix("eval", f"{flake}#uses-late", check=False).returncode != 0
    assert all(nix("path-info", path, check=False).returncode != 0 for path in unused)


@pytest.fixture
def switch_family(tmp_path, monkeypatch):
    """Switch family `c` of a config, running the admin's half and the template's half in
    this process with real nix. Building NixOS is stubbed out. Returns the template's
    generated flake."""
    def switch(config, realm_dir):
        sent = {}
        monkeypatch.setattr(admin_switch, "switch_protocol", lambda name, blob, archives, local, print_log: sent.update(
            blob=blob, archives={d: tmp_path / f"{d}.tar" for d in blob.tar_dirs},
            copies=[shutil.copy(a, tmp_path / f"{d}.tar") for d, a in zip(blob.tar_dirs, archives)]))
        admin_switch.ping_template("c", config.nube_families["c"], realm_dir, False, "qixosConfigurations.x")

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
        monkeypatch.setattr(qixos_switch, "APPVM_BUILD_CONFIG_DIR", var / "appvm-build-config")
        monkeypatch.setattr(qixos_switch, "run_build", lambda args, what, env: switch.built.append(args))
        monkeypatch.setattr(qixos_switch, "build_appvm", lambda flake_dir, name, out_link, env: switch.built.append(["nix", "build", name]))
        monkeypatch.setattr(qixos_switch, "activate_template", lambda: None)

        # The build sandbox has no systemd, so what would run in a unit runs here.
        # test_appvm_builds checks which unit each command runs in.
        def in_place_of_the_unit(properties, env, args, what):
            own_pids = qixos_switch.OWN_PID_NAMESPACE
            if args[:len(own_pids)] == own_pids:
                args = args[len(own_pids):]
            result = subprocess.run(args, env=env, capture_output=True)
            if result.returncode != 0:
                raise protocol.NixosRebuildError(f"{what} failed: {result.stderr.decode()}")
            return result.stdout, result.stderr
        monkeypatch.setattr(qixos_switch, "run_in_unit", in_place_of_the_unit)

        qixos_switch.build_and_switch(sent["blob"])
        return var / "flake"
    switch.built = []
    return switch


def test_an_inline_family_switches_to_a_flake_nix_can_build_every_nube_from(nix, tmp_path, switch_family):
    """Runs the admin's evaluation and both lock steps of an inline switch against real
    nix, then evaluates the template's and an AppVM's configuration from the generated
    flake."""
    nixpkgs = repo(tmp_path / "nixpkgs", {"flake.nix": '{ outputs = _: { name = "the-family-nixpkgs"; }; }'})
    core = repo(tmp_path / "core", {"flake.nix": '''{
      outputs = _: { lib.mkNubeSystem = { nixpkgs }: nube: { inherit (nube) modules; pkgs = nixpkgs.name; }; };
    }'''})
    notes = repo(tmp_path / "notes", {"n.nix": '"from-the-notes"\n'})
    # A directory input whose own nixpkgs input cannot be fetched. It evaluates only if
    # that input follows the family's nixpkgs.
    work = tmp_path / "work"
    (work / "community").mkdir(parents=True)
    (work / "community" / "flake.nix").write_text('''{
      inputs.nixpkgs.url = "path:/nonexistent";
      outputs = { nixpkgs, ... }: { blueprint = "blueprint-on-${nixpkgs.name}"; };
    }''')
    (work / "realm").mkdir()
    (work / "realm" / "flake.nix").write_text(f'''{{
      outputs = _: {{
        qixosConfigurations.x = {{
          # Under the name families had before, which the template has to read as well.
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

    flake = switch_family(eval_config(f"{work / 'realm'}#x", "qixos-admin"), work / "realm")

    assert sorted(root_inputs(flake / "flake.lock")) == ["community", "nixpkgs", "notes", "qixCore", "realm"]
    template = json.loads(nix("eval", "--json", f"{flake}#nixosConfigurations.template").stdout)
    appvm = json.loads(nix("eval", "--json", f'{flake}#nixosConfigurations."a"').stdout)
    assert template == {"modules": ["blueprint-on-the-family-nixpkgs"], "pkgs": "the-family-nixpkgs"}
    assert appvm == {"modules": ["blueprint-on-the-family-nixpkgs", "from-the-notes"], "pkgs": "the-family-nixpkgs"}
    assert [args[0] for args in switch_family.built] == ["nixos-rebuild", "nix"]


@pytest.mark.parametrize("uses_inputs", ["", "usesInputs = [ ];"])
def test_a_template_starts_from_the_admins_lock_and_keeps_its_pins(nix, tmp_path, monkeypatch, switch_family, uses_inputs):
    """relock makes a family's lock from a flake that has only the family's url inputs.
    The template's flake has more inputs: the realm config and a directory. The template
    must still take each url input from the lock as it is. So an input on a branch stays
    where relock put it, and an input no nube uses can be gone without failing the switch.

    The lock is made by the disposable's own code, run here in its place."""
    nixpkgs = repo(tmp_path / "nixpkgs", {"flake.nix": '{ outputs = _: { name = "the-family-nixpkgs"; }; }'})
    core = repo(tmp_path / "core", {"flake.nix": '''{
      outputs = _: { lib.mkNubeSystem = { nixpkgs }: nube: { inherit (nube) modules; }; };
    }'''})
    notes = repo(tmp_path / "notes", {"n.nix": '"notes-when-relocked"\n'})
    spare = repo(tmp_path / "spare", {"s.nix": '"spare"\n'})
    work = tmp_path / "work"
    (work / "community").mkdir(parents=True)
    (work / "community" / "b.nix").write_text('"blueprint"\n')
    (work / "realm").mkdir()
    (work / "realm" / "flake.nix").write_text(f'''{{
      outputs = _: {{
        qixosConfigurations.x = {{
          nubeFamilies.c = {{
            inputs = {{
              nixpkgs = "{nixpkgs}";
              qixCore = "{core}";
              community = {{ path = "../community"; flake = false; }};
              notes = {{ url = "{notes}"; flake = false; }};
              spare = {{ url = "{spare}"; flake = false; }};
            }};
            template = {{
              properties.label = "black";
              {uses_inputs}
              nube = i: {{ modules = [ ]; }};
            }};
            appVms.a = {{
              properties.label = "red";
              nube = i: {{ modules = [ (import "${{i.community}}/b.nix") (import "${{i.notes}}/n.nix") ]; }};
            }};
          }};
        }};
      }};
    }}''')
    repo(work, {})
    config = eval_config(f"{work / 'realm'}#x", "qixos-admin")

    def in_place_of_the_disposable(tar, flake_dir, worktree, log, inputs=None):
        root = tmp_path / "disposable"
        with tarfile.open(tar) as archive:
            archive.extractall(root, filter="data")
        answer = io.BytesIO()
        assert lock_flakes.lock_dir(root, flake_dir, answer, inputs)
        return lock_flakes.write_flake_lock(worktree, flake_dir, answer.getvalue(), lock_flakes.flake_state_in_tar(tar, flake_dir))
    monkeypatch.setattr(relock_module, "lock_in_disposable", in_place_of_the_disposable)
    relock_module.relock(config, work / "realm", "admin")
    pinned = root_inputs(work / "realm/families/c.lock")
    assert sorted(pinned) == ["nixpkgs", "notes", "qixCore", "spare"]

    # notes moves on after the relock, and spare goes away, from disk and from the store.
    (tmp_path / "notes" / "n.nix").write_text('"notes-moved-on"\n')
    repo(tmp_path / "notes", {})
    archived = json.loads(nix("flake", "archive", "--json", str(tmp_path / "disposable")).stdout)
    spare_in_store = archived["inputs"]["spare"]["path"]
    nix("store", "delete", spare_in_store)
    shutil.move(tmp_path / "spare", tmp_path / "spare-gone")

    flake = switch_family(config, work / "realm")

    locked = root_inputs(flake / "flake.lock")
    assert sorted(locked) == ["community", "nixpkgs", "notes", "qixCore", "realm", "spare"]
    assert {name: locked[name] for name in pinned} == pinned
    appvm = json.loads(nix("eval", "--json", f'{flake}#nixosConfigurations."a"').stdout)
    assert appvm == {"modules": ["blueprint", "notes-when-relocked"]}
    assert nix("path-info", spare_in_store, check=False).returncode != 0
