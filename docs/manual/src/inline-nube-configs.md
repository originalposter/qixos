# Nube configs in the realm config

Instead of giving each nube its own flake, you can write a template family's nube configs in
the realm config. The family lists the flake inputs its nubes need under `inputs`, and each
nube gets a `nube` function that takes those inputs and returns its modules.

```nix
nubeFamilies.general = {
  inputs = {
    nixpkgs = "nixpkgs/nixos-unstable";
    qixCore = "git+https://github.com/originalposter/qixos?ref=unstable";
    community = "git+https://github.com/originalposter/qixos-community?ref=unstable&dir=users/op";
    notes = { url = "git+ssh://config-vault.qube/notes?ref=refs/qixos/live"; flake = false; };
  };
  template = {
    properties.label = "black";
    nube = i: { modules = [ i.community.nixosModules.modules.profiles.basic-template ]; };
  };
  appVms.dev-nube = {
    properties.label = "orange";
    nube = i: {
      modules = [
        i.community.nixosModules.modules.profiles.basic-template
        "${i.notes}/dev.nix"
        { time.timeZone = "Europe/Stockholm"; }
      ];
    };
  };
};
```

A family written this way needs `nixpkgs` and `qixCore` among its inputs, and all its nubes
are built with those two. A family is either written this way or built from flakes, not a
mix of both. Standalone nubes work the same way, with `inputs` and `nube` on the standalone.

## Inputs

An input is usually a url, written as a string or as `{ url = "..."; }`. It can also be a
directory on the admin, written as `{ path = "./my-modules"; }` relative to the realm
config. Files ignored by git are left out when it is sent.

QixOS treats every input as a flake. If an input is a repo of plain nix files, add
`flake = false`. The nube then gets the path to its files, like `notes` in the example.

To pin an input, put a tag or a commit in its url, or [lock the family](#locking-a-familys-inputs).
Without a lock, an input on a branch stays at the commit the template first fetched until
you switch with `--update`. Directory inputs and inputs on a config vault's
`refs/qixos/live` are read again on every switch, so an edit there shows up on the next
switch.

## Locking a family's inputs

```
qixos-rebuild --flake .#mine relock
```

`relock` resolves each family's url inputs in a disposable, the way it
[re-locks nube configs](updating.md), and writes the result to
`families/<template name>.lock` beside the realm config. Keep that file with the realm
config. Every switch sends it to the template, which builds from the versions in it. A
template you recreate then gets the same versions, and the lock also pins what the inputs
themselves depend on. The file is named after the template, so rename it when you rename
the template.

`relock` moves every input to its newest version. To move one and keep the rest, name it:

```
qixos-rebuild --flake .#mine relock --input community
```

The lock is not a `flake.lock` you can run `nix flake update` on. The admin never fetches
a family's inputs, so `relock` is the only way to change it.

The disposable has to reach every url input. An input only the template can fetch, such
as a private repo that needs split-ssh, makes the family's relock fail.

An input you added or changed after the last relock is not in the lock. The template
resolves it by itself on every switch until you relock. Directory inputs and inputs on a
vault's `refs/qixos/live` are never in it.

With a lock, `switch --update` moves the inputs for that one switch only. The next switch
starts from the lock again.

## What the admin runs

The admin never calls a `nube` function and never fetches a family's inputs. It only reads
them as text. A realm config can also have inputs of its own at the top, like any flake, but
the admin fetches those when it reads the config. Keep them to what the realm config itself
needs, such as nixpkgs for `lib`, and put everything your nubes use in the family's
`inputs`.

Don't use a `nube` outside of it either. If a property is computed from a `nube`, the admin
has to call it to read the property.

## What the nubes can see

Every nube in a family can read the realm config's `flake.nix`, so it can see every family
written in it. To keep a family's config away from the others, put it in
`families/<template name>.nix` and import it from `flake.nix`. That file is only sent to
that family's template.

## Inputs the template can only fetch after it switches

A template fetches all its family's inputs before it switches. Sometimes it can only reach
an input after the switch, for example a private repo that needs the split-ssh its new
config sets up. Then list the inputs the template itself uses:

```nix
template.usesInputs = [ "community" ];
```

The template is built with those, `nixpkgs` and `qixCore`, and fetches the rest after it has
switched. Its own `nube` can only use the inputs you listed.

If the family has a [lock](#locking-a-familys-inputs), relock after you change the url of
an input that is not in this list. Until you do, the template fetches that input before it
switches.
