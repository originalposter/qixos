# Your first nube

This page takes a fresh `qixos-admin` to a running AppVM. You will write a realm config with
one template family: a template running the basic template config from qixos-community, and
an AppVM called `browser` with Brave in it, from a nube config you write yourself.

Everything below runs in `qixos-admin` unless it says dom0.

## A repo for your configs

`localFlake` copies a whole git repo to the template, so your realm config and your own
nube configs go in one repo:

```
mkdir -p ~/realm/browser
cd ~/realm
git init
```

Keeping nube configs in the admin is the quickest way to start. Once you are past this
page, we recommend moving them to a [config vault](config-vaults.md), a nube that holds
them so you don't edit them inside the qube that controls your realm.

## The nube config

`~/realm/browser/flake.nix`:

```nix
{
  inputs.qixCore.url = "git+https://github.com/originalposter/qixos?ref=refs/tags/v0.2.0";

  outputs = { qixCore, ... }: {
    qixosAppConfigurations.default = qixCore.lib.mkNubeApp {
      modules = [
        ({ pkgs, ... }: {
          environment.systemPackages = [ pkgs.brave ];
        })
      ];
    };
  };
}
```

## The realm config

`~/realm/flake.nix`:

```nix
{
  outputs = { ... }: {
    qixosConfigurations.mine = {
      managementTag = "created-by-qixos-admin";
      baseTemplate = "qixos-admin-base-template";

      nubeClusters.basic = {
        template = {
          properties.label = "black";
          remoteFlake = {
            url = "git+https://github.com/originalposter/qixos-community?ref=refs/tags/v0.2.0&dir=users/op/nubes/templates/basic";
            output = "qixosTemplateConfigurations.default";
          };
        };

        appVms.browser = {
          properties = {
            label = "red";
            netvm = "sys-firewall";
          };
          localFlake = {
            path = "./browser";
            output = "qixosAppConfigurations.default";
          };
        };
      };
    };
  };
}
```

The key under `nubeClusters` names the template, so this makes a template called `basic` and
an AppVM called `browser`. Qube names are global, so if you already have a qube with either
name, pick another.

## Applying it

Nix only sees files git tracks, so add them first:

```
git add .
qixos-rebuild --flake .#mine diff
```

`diff` shows what `apply` would change without changing anything. Here it should list two
qubes to create. Then:

```
qixos-rebuild --flake .#mine apply
```

`apply` clones `basic` from the seed template and creates `browser` on it. It then switches
`basic`: the template builds its own system and then `browser`'s, and shuts down. The
first time, the template has a lot to download and build, so expect it to take
a while. If it fails, [Troubleshooting](troubleshooting.md) says where to look.

## Running it

In dom0:

```
qvm-run browser brave
```

To get Brave into the app menu, open `browser`'s settings, refresh the list on the
Applications tab and add it, as for any qube.

From here, [Everyday tasks](everyday-tasks.md) covers changing `browser`, adding nubes and
updating.
