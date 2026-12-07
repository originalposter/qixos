# Concepts

## Nubes

Qubes calls its virtual machines
[qubes](https://doc.qubes-os.org/en/latest/user/reference/glossary.html#term-qube). A nube
(nix qube) is a qube running NixOS whose configuration lives in Nix files rather
than in the qube. To Qubes it is an ordinary qube with a label, a netvm and a template,
and it shows up in `qvm-ls` and the Qube Manager like any other. You change it by editing
its config and running `qixos-rebuild`, not by installing things inside it.

## Realms

A realm is a `qixos-admin` and the nubes it has created. You can have more than one realm on
the same Qubes system, each with its own admin.

Nubes are created by `qixos-admin`, a qube which has been given [qrexec policy](qrexec-policy.md) permission to
create new qubes and to manage the qubes it creates. `qixos-admin` is unable to manage qubes
that it has not created, so qubes you create through the normal QubesOS interface remain
outside of the scope of QixOS.

## Realm config and nube config

You describe your system with two kinds of config, both written in Nix.

The **realm config** says which nubes exist and sets their QubesOS properties: label, netvm,
memory, disk sizes. It also says where each nube's nube config is. `qixos-rebuild` reads it
on the admin. It covers what you would otherwise do with `qvm-create` and `qvm-prefs`.

A **nube config** is what runs inside a nube: packages, services, users, files in `/etc`. It
is an ordinary NixOS configuration made of
[NixOS modules](https://nixos.org/manual/nixos/stable/#sec-writing-modules), so most of what
you find written for NixOS works as it is. The admin never builds a nube config; the
nube's template does.

If you would set something with `qvm-prefs`, it goes in the realm config. If you would set
it from inside the qube, it goes in the nube config.

A **realm config** with one template family:

```nix
{
  outputs = { ... }: {
    qixosConfigurations.example = {
      managementTag = "created-by-qixos-admin";
      baseTemplate = "qixos-admin-base-template";

      nubeClusters.basic = {
        template = {
          properties.label = "black";
          localFlake = {
            path = "./templates/basic";
            output = "qixosTemplateConfigurations.default";
          };
        };

        appVms.browser = {
          properties = {
            label = "red";
            netvm = "sys-firewall";
          };
          remoteFlake = {
            url = "git+https://github.com/originalposter/qixos-community?dir=users/op/nubes/appvms/browser";
            output = "qixosAppConfigurations.default";
          };
        };
      };
    };
  };
}
```

This `flake.nix` sits at the root of a git repo, with the template's nube config in
`templates/basic`. `localFlake` paths are relative to the root of the repo.

`managementTag` and `baseTemplate` name the admin's tag and the template new templates are
cloned from. You set them once.

The nube config for `browser`, cut down to one package:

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

The template's looks the same, except that it also has a `nixpkgs` input. When the template
builds an AppVM it overrides the AppVM's `nixpkgs` and `qixCore` inputs to follow its own,
so the whole family runs the template's versions of both, whatever the AppVM's flake pins.
This only works for inputs named exactly `nixpkgs` and `qixCore`. An AppVM that names them
anything else keeps its own pin, and Nix only prints a warning.

The template's nube config:

```nix
qixosTemplateConfigurations.default = qixCore.lib.mkNubeTemplate { inherit nixpkgs; } {
  modules = [ ];
};
```

## Template families

A template family is a TemplateVM and its child AppVMs, as in Qubes. The difference
is what an AppVM gets from its template.

In Qubes every AppVM boots its template's root filesystem as it is, and a change you make to
it is gone after a restart unless you set up [bind-dirs](https://doc.qubes-os.org/en/latest/user/advanced-topics/bind-dirs.html).
In QixOS each AppVM boots into a system of its own, built from its nube config. The AppVM
neither builds that system nor changes its config. The template builds the system of every
AppVM in the family into its `/nix/store`, and an AppVM that boots switches from the
template's system to the one built for it. Two AppVMs on the same template can differ
in anything NixOS configures, such as their packages, services or `/etc`.

Since the template does all the building, it needs the disk and memory for it. A change to
an AppVM's nube config reaches it once the template has rebuilt and shut down and the AppVM has
restarted. The whole family runs one version of nixpkgs and of QixOS core, the template's.

Every AppVM in a family shares the template's `/nix/store`, and so can read every other
AppVM's nube config. Keep secrets out of nube configs. [Security practices](security.md) has more on
this.

There are also standalone nubes, which build and run their own config with no template, like
a StandaloneVM in Qubes. The admin is one.

## Flakes

A [flake](https://nix.dev/concepts/flakes) is a directory with a `flake.nix` that lists its
inputs, such as nixpkgs or a repo of shared modules, and its outputs, here nube configs.
Next to it, `flake.lock` pins each input to an exact revision, so a flake with the same lock
builds the same thing wherever you build it.

Your realm config is a flake, and so is each nube config. The realm config points at a nube
config in one of two ways.

A `remoteFlake` gives a
[flake URL](https://nix.dev/manual/nix/stable/command-ref/new-cli/nix3-flake.html#flake-references),
usually a git repo on a forge such as GitHub, with `?dir=` for a flake in a subdirectory and
`?ref=` for a branch or tag. The template fetches it itself, and the admin never sees what
is in it. This is how you use a config from qixos-community or anyone else's repo, and how
you share your own.

A `localFlake` gives a directory on the admin. `qixos-rebuild` copies the whole git repo
that directory is in to the template on every switch, so you can edit a nube config on the
admin and switch without pushing it anywhere. As with any flake in a git repo, Nix only
sees the files git tracks, so `git add` a new file before you switch.

A [config vault](config-vaults.md) sits between the two: a nube that serves git repos to
your templates over qrexec, so your configs stay on your machine without living in the
admin. To the realm config it is a `remoteFlake` like any other.

The lock is also how updates work. A Qubes template gets new software when you run its
package manager. The software in a template family comes from the nixpkgs revision in the
template's `flake.lock`, and it changes when you update that lock and rebuild, not
otherwise. [Everyday tasks](everyday-tasks.md) shows how.
