# The realm config

A realm config is one `qixosConfigurations.<name>` entry in a flake on the admin. This page
lists everything it can hold. A name that is not on this page is an error, so a misspelled
option fails the `apply` rather than doing nothing.

```nix
qixosConfigurations.mine = {
  managementTag = "created-by-qixos-admin";
  baseTemplate = "qixos-admin-base-template";

  nubeFamilies.basic = {
    template = {
      properties.label = "black";
      volumes.root = "40 GiB";
      localFlake = {
        path = "./templates/basic";
        output = "qixosTemplateConfigurations.default";
      };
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
      remoteFlake = {
        url = "git+https://github.com/originalposter/qixos-community?dir=users/op/nubes/appvms/dev-nube";
        output = "qixosAppConfigurations.default";
      };
    };
  };

  standaloneNubes.builder = {
    properties.label = "gray";
    localFlake = {
      path = "./standalones/builder";
      output = "qixosStandaloneConfigurations.default";
    };
  };
};
```

## The realm

| Option            | Value                 | Meaning |
|-------------------|-----------------------|---------|
| `managementTag`   | tag name              | Required. The Qubes tag the admin's qubes carry. `apply` manages the qubes with this tag and no others. |
| `baseTemplate`    | qube name             | Required. The template every new template and standalone is cloned from. |
| `nubeFamilies`    | template families     | One entry per template family. The entry's name is the name of its template. `nubeClusters` is the old name and still works. |
| `standaloneNubes` | nubes                 | One entry per standalone, named after it. |

A template family has two required options: `template`, which is a nube, and `appVms`,
which holds one nube per AppVM, named after it. `appVms = { }` is a family with only its
template. A family whose nube configs are
[written in the realm config](inline-nube-configs.md) also has `inputs`, the flake inputs
its nubes are built with.

## A nube

Templates, AppVMs and standalones take the same options, apart from the two noted below
the table.

| Option            | Value                       | Meaning |
|-------------------|-----------------------------|---------|
| `properties`      | see [below](#qubesos-properties) | Required, since `label` is. The qube's QubesOS properties. |
| `volumes`         | see [below](#disk-sizes)    | Its disk sizes. |
| `remoteFlake`     | `url`, `output`             | The nube config, as a flake url the template fetches, and the output in it to build. |
| `localFlake`      | `path`, `output`, `copyDir` | The nube config, as a directory on the admin that `apply` ships to the template. |
| `nube`            | function                    | The nube config, [written in the realm config](inline-nube-configs.md). |
| `deleteOnRemoval` | bool, default `false`       | Whether `apply` deletes the qube once its entry is gone from the realm config. |

A nube has exactly one of `remoteFlake`, `localFlake` and `nube`, and a family's nubes all
use `nube` or none of them do. With `nube`, a standalone takes `inputs` like a family, and
a template can take `usesInputs`, the
[inputs it needs before it switches](inline-nube-configs.md#inputs-the-template-can-only-fetch-after-it-switches).

A `localFlake`'s `path` is relative to the root of the git repo the realm config is in, and
that repo is what gets shipped: its files as they are on disk, uncommitted ones included,
without what `.gitignore` names. An absolute `path` ships the repo that path is in instead.
`copyDir` is for a directory that is not in a git repo. It is an absolute path, all of it is
shipped, and `path` is then relative to it.

Without `deleteOnRemoval`, a qube whose entry you delete is left as it is, and you remove it
from dom0 with `qvm-remove`. With it, the next `apply` deletes the qube and everything on
it. `apply` goes by the value the entry had when it was last applied.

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
