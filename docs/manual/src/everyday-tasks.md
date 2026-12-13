# Everyday tasks

The commands below run in `qixos-admin`, from the repo holding your realm config, here the
`~/realm` from [Your first nube](first-nube.md). `qixos-rebuild` has three commands:

- `diff` shows what `apply` would change in qubes, and changes nothing.
- `apply` creates, deletes and changes qubes to match the realm config, then switches every
  template. `--no-switch` skips the switching.
- `switch` only switches templates. `--only basic,other` limits it to those templates.

Git only shows Nix the files it tracks, so `git add` any new file before running them.

## Changing a nube

Edit its `nube` in the realm config, then switch its template:

```
qixos-rebuild --flake .#mine switch
```

The template rebuilds, builds its AppVMs, and shuts down. Restart the AppVM and it boots
into its new system.

For a nube config in a flake of its own, edit the flake and switch with `--update`, which
makes the template take your edited copy instead of the one it locked last time.

## Changing QubesOS properties

Edit the nube's `properties` or `volumes` in the realm config and apply without switching,
since nothing inside a nube changed:

```
qixos-rebuild --flake .#mine apply --no-switch
```

[The realm config](realm-config.md) lists what you can set.

## Adding a nube

Add an `appVms` entry under the template family it belongs to, or a new entry under
`nubeFamilies` for a new family, then `apply`. `apply` creates the new qubes before it
switches, so the template builds the new AppVM in the same run.

## Removing a nube

Delete its entry and `apply`. `apply` only deletes a qube whose entry had
`deleteOnRemoval = true` the last time it was applied. Without it, the qube is left as it
is and you can remove it from dom0 with `qvm-remove`. Either way a running qube cannot be
deleted, and neither can one that another qube still uses as its `netvm` or
`default_dispvm`, so shut it down and repoint those first.

## Updating

[Updating](updating.md) has its own page.
