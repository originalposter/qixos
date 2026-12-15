# Your first nube

This page takes a fresh `qixos-admin` to a running AppVM. You will write a realm config with
one template family: a template running the basic template config from qixos-community, and
an AppVM called `browser` with Brave in it, from a nube config you write yourself.

Everything below runs in `qixos-admin` unless it says dom0.

## A repo for your realm config

`qixos-rebuild` sends the git repo your realm config is in to the template, so it goes in
a repo of its own:

```
mkdir ~/realm
cd ~/realm
git init
```

## The realm config

`~/realm/flake.nix`:

```nix
{
  outputs = { ... }: {
    qixosConfigurations.mine = {
      seedTemplate.name = "qixos-admin-base-template";

      nubeFamilies.basic = {
        inputs = {
          nixpkgs = "nixpkgs/nixos-26.11";
          qixCore = "git+https://github.com/originalposter/qixos?ref=unstable";
          community = "git+https://github.com/originalposter/qixos-community?ref=unstable&dir=users/op";
        };

        template = {
          properties.label = "black";
          nube = i: { modules = [ i.community.nixosModules.modules.profiles.basic-template ]; };
        };

        appVms.browser = {
          properties = {
            label = "red";
            netvm = "sys-firewall";
          };
          nube = i: {
            modules = [
              ({ pkgs, ... }: {
                environment.systemPackages = [ pkgs.brave ];
              })
            ];
          };
        };
      };
    };
  };
}
```

The key under `nubeFamilies` names the template, so this makes a template called `basic` and
an AppVM called `browser`. Qube names are global, so if you already have a qube with either
name, pick another.

`seedTemplate.name` is the template that new templates are cloned from, under the name the
install gave it.

`inputs` are the flakes the family is built from: nixpkgs, QixOS core, and qixos-community
for its modules. Each `nube` is that nube's config, a function that gets the inputs as `i`
and returns NixOS modules. The template takes a ready-made module from qixos-community, and
`browser` has one written in place.

## Applying it

Nix only sees files git tracks, so add it first:

```
git add .
qixos-rebuild --flake .#mine diff
```

`diff` shows what `apply` would change without changing anything. Here it should list three
qubes to create: `basic`, `browser` and `qixos-admin-nix-dvm`, which every realm has and
[The realm config](realm-config.md#the-admin-the-seed-template-and-the-nix-dvm) explains.
Then:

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
