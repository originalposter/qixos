# The realm config

A realm config is one `qixosConfigurations.<name>` entry in a flake on the admin. This page
lists everything it can hold. A name that is not on this page is an error, so a misspelled
option fails the `apply` rather than doing nothing.

```nix
qixosConfigurations.mine = {
  managementTag = "created-by-qixos-admin";
  baseTemplate = "qixos-admin-base-template";

  nubeFamilies.basic = {
    inputs = {
      nixpkgs = "nixpkgs/nixos-26.11";
      qixCore = "git+https://github.com/originalposter/qixos?ref=unstable";
      community = "git+https://github.com/originalposter/qixos-community?ref=unstable&dir=users/op";
    };

    template = {
      properties.label = "black";
      volumes.root = "40 GiB";
      nube = i: { modules = [ i.community.nixosModules.modules.profiles.basic-template ]; };
    };

    appVms.dev = {
      deleteOnRemoval = true;
      properties = {
        label = "orange";
        netvm = "sys-firewall";
        memory = 1000;
        maxmem = 8000;
      };
      volumes.private = "20 GiB";
      nube = i: {
        modules = [ ({ pkgs, ... }: { environment.systemPackages = [ pkgs.git ]; }) ];
      };
    };
  };

  standaloneNubes.builder = {
    inputs = {
      nixpkgs = "nixpkgs/nixos-26.11";
      qixCore = "git+https://github.com/originalposter/qixos?ref=unstable";
    };
    properties.label = "gray";
    nube = i: { modules = [ ]; };
  };
};
```

## The realm

| Option            | Value                 | Meaning |
|-------------------|-----------------------|---------|
| `managementTag`   | tag name              | Required. The Qubes tag the admin's qubes carry. `apply` manages the qubes with this tag and no others. |
| `baseTemplate`    | qube name             | Required. The template every new template and standalone is cloned from. |
| `nubeFamilies`    | [template families](#a-template-family) | One entry per template family. The entry's name is the name of its template. `nubeClusters` is the old name and still works. |
| `standaloneNubes` | [nubes](#a-nube)      | One entry per standalone, named after it. |

## A template family

| Option     | Value          | Meaning |
|------------|----------------|---------|
| `template` | a nube         | Required. The family's template. |
| `appVms`   | nubes          | Required. One entry per AppVM, named after it. `appVms = { }` is a family with only its template. |
| `inputs`   | flake inputs   | The flakes the family's nubes are built from. It must name `nixpkgs` and `qixCore`. |

An input is a url, written as a string or as `{ url = "..."; }`, or a directory on the
admin, written as `{ path = "./my-modules"; }`. Add `flake = false` for one that is not a
flake. [Nube configs in the realm config](inline-nube-configs.md) explains inputs and how
to lock them.

## A nube

Templates, AppVMs and standalones take the same options, apart from the two noted below
the table.

| Option            | Value                       | Meaning |
|-------------------|-----------------------------|---------|
| `properties`      | see [below](#qubesos-properties) | Required, since `label` is. The qube's QubesOS properties. |
| `volumes`         | see [below](#disk-sizes)    | Its disk sizes. |
| `nube`            | function                    | The nube config: a function that takes the family's inputs and returns its NixOS modules. |
| `deleteOnRemoval` | bool, default `false`       | Whether `apply` deletes the qube once its entry is gone from the realm config. |

A standalone has no family, so it takes `inputs` itself. A template can take `usesInputs`,
the [inputs it needs before it switches](inline-nube-configs.md#inputs-the-template-can-only-fetch-after-it-switches).

Without `deleteOnRemoval`, a qube whose entry you delete is left as it is, and you remove it
from dom0 with `qvm-remove`. With it, the next `apply` deletes the qube and everything on
it. `apply` goes by the value the entry had when it was last applied.

## Nube configs in flakes of their own

A family can instead build each nube from a flake of its own. Its nubes then have one of
these two options in place of `nube`, and the family has no `inputs`. A family's nubes all
use `nube` or none of them do.

| Option        | Value                       | Meaning |
|---------------|-----------------------------|---------|
| `remoteFlake` | `url`, `output`             | A flake url the template fetches, and the output in it to build. |
| `localFlake`  | `path`, `output`, `copyDir` | A directory on the admin that `apply` ships to the template, and the output in it to build. |

```nix
appVms.browser = {
  properties.label = "red";
  remoteFlake = {
    url = "git+https://github.com/originalposter/qixos-community?ref=unstable&dir=users/op/nubes/appvms/browser";
    output = "qixosAppConfigurations.default";
  };
};
```

A `localFlake`'s `path` is relative to the root of the git repo the realm config is in, and
that repo is what gets shipped: its files as they are on disk, uncommitted ones included,
without what `.gitignore` names. An absolute `path` ships the repo that path is in instead.
`copyDir` is for a directory that is not in a git repo. It is an absolute path, all of it is
shipped, and `path` is then relative to it.

## QubesOS properties

`apply` sets the properties you give and leaves the rest alone. Removing a line does not put
the old value back: QixOS stops managing that property and the qube keeps what it has. Any
other property you set with `qvm-prefs` in dom0, and `apply` leaves it alone.

| Property             | Value                              | Meaning |
|----------------------|------------------------------------|---------|
| `label`              | colour                             | Required. `red`, `orange`, `yellow`, `green`, `gray`, `blue`, `purple` or `black`. |
| `netvm`              | qube name, `"default"` or `"none"` | Where the qube gets its network. `"default"` is the Qubes default netvm, `"none"` no network. A named qube needs `providesNetwork`. |
| `memory`             | MiB                                | Memory the qube starts with. |
| `maxmem`             | MiB                                | The most Qubes balloons it up to. `0` turns memory balancing off. Must not be below `memory`. |
| `vcpus`              | number                             | Virtual CPUs. |
| `autostart`          | bool                               | Start the qube when the computer boots. |
| `includeInBackups`   | bool                               | Include it by default in Qubes' own backups, `qvm-backup`. [Backups](backups.md) with restic do not look at it. |
| `qrexecTimeout`      | seconds                            | How long Qubes waits for the qube's qrexec agent when starting it. |
| `shutdownTimeout`    | seconds                            | How long Qubes waits for a clean shutdown before killing it. |
| `providesNetwork`    | bool                               | Other qubes may use it as their `netvm`. |
| `templateForDispvms` | bool                               | It may be the template of disposables. |
| `defaultDispvm`      | qube name, `"default"` or `"none"` | The template of the disposables this qube starts. A named qube needs `templateForDispvms`. |

These are the Qubes properties of the same names, which `qvm-prefs` spells with
underscores: `include_in_backups`, `default_dispvm` and so on.

A template builds every nube in its family, so it is usually the one that needs more
`memory` and `maxmem`. It needs enough for its largest nube, not for the whole family.

## Disk sizes

`volumes` takes the two volumes Qubes gives a qube: `root`, which holds the system and
`/nix/store`, and `private`, which holds `/home` and `/rw`.

```nix
template = {
  properties.label = "black";
  volumes = {
    root = "40 GiB";
    private = "3 GiB";
  };
};
```

Write a number and a unit. `GiB`, `MiB`, `KiB` and `TiB` are powers of 1024, `GB`, `MB`,
`KB` and `TB` are powers of 1000. A bare number is refused, since a disk size meant as
bytes is almost always a typo.

A size is a floor. `apply` grows a volume that is smaller and leaves one that is already
bigger, so a volume you grew by hand stays as it is. QixOS never shrinks a volume. If dom0
refuses a resize, `apply` prints why and carries on.

Only templates and standalones can set `root`. An AppVM's root is a snapshot of its
template's, which Qubes will not resize, so the family's root size goes on the template.
Since the template builds the whole family into its `/nix/store`, its root is usually the
first volume to run out.
