# Updating

A nube changes only when its locks do. Updating means moving those locks and then
switching.

A family [written in the realm config](inline-nube-configs.md) has one lock for all its
`inputs`, and [Locking a family's inputs](inline-nube-configs.md#locking-a-familys-inputs)
says how to make it and move it. The `relock` below does that too.

For a family built from flakes, the software comes from the nixpkgs revision in the
template's `flake.lock`, and the family's AppVMs follow the template's `nixpkgs` and
`qixCore`. Every other input, such as a repo of shared modules, is pinned in each nube
config's own `flake.lock`. The rest of this page is about those.

## Re-locking local and vault configs

For nube configs built from a `localFlake` or from a [config vault](config-vaults.md)'s
`refs/qixos/live`, the admin does it for you:

```
qixos-rebuild --flake .#mine relock
qixos-rebuild --flake .#mine switch --update
```

`relock` updates the `flake.lock` of each of those nube configs, and `switch --update` then
builds them. It prints which nube configs it re-locked and, for every other one, why it
left it alone. If a nube config uses another flake in the same repo through a `path:`
input, that flake's own `flake.lock` is not re-locked.

This is done in disposables for security. Locking a flake means running Nix on it and
fetching whatever its inputs name, and [evaluation](security-model.md#evaluation-build-and-activation-times)
is not safe to run on code you don't trust. The admin controls your whole realm and a vault
holds your configs, so neither runs Nix on a nube config. Instead each flake is sent to a
fresh disposable of its own, which fetches the inputs, works out the new lock and sends back
only that. The lock is checked before it is written, and a malicious flake can attack only
that disposable, which is thrown away afterwards, not the admin or the vault. The cost is
speed: every flake starts a disposable and fetches its inputs from scratch.

The admin does not show what a disposable prints while it works, since that is text from a
qube that fetched from the network. When a relock fails and you need to see why, run it
again with `--print-from-disposable`.

### Setting it up

The disposables come from `qixos-admin-nix-dvm`, which `apply` creates in every realm, as
[The realm config](realm-config.md#the-admin-the-seed-template-and-the-nix-dvm) explains.
The install lets the admin start them. An install from before v0.3.0 needs this line added
in dom0, in `/etc/qubes/policy.d/55-qixos-admin.policy`:

```
qixos.LockFlakes * qixos-admin @dispvm allow target=@dispvm:qixos-admin-nix-dvm
```

Such an install also has to give `seedTemplate` a config. The nix-dvm runs the seed
template's system unless `nixDvm` gives it one, and the system that install left on the seed
template predates relocking.

A config vault needs two more lines, which [Config vaults](config-vaults.md) gives.

## Remote configs

`relock` leaves nube configs on a forge alone, since their lock lives in their own repo.

- For your own repo, update the lock there, for example with `nix flake update`, and push.
- For one pinned to a tag, change `ref` in the realm config to a newer tag.
- For one following a branch, there is nothing to change.

Then `qixos-rebuild --flake .#mine switch --update` fetches the new revision and builds it.

## QixOS core

`qixCore` is an input like any other, so a template family moves to a new QixOS core when
its lock does. For a pin to a tag, `?ref=refs/tags/<tag>`, change the tag first, then relock
or update as above.

A template runs the `qixos.Switch` its last switch installed. When the new core changes the
switch itself, the first switch installs it and builds the AppVMs with the old one, so
switch twice.

The admin and the seed template update with the realm once the realm config gives them a
config, under [`admin` and `seedTemplate`](realm-config.md#the-admin-the-seed-template-and-the-nix-dvm).
Without one, each stays as the install left it, and the admin keeps the `qixos-rebuild` its
install built. To move such an admin by hand, run this in it with the admin config the
install used, at the new tag, and restart it:

```
sudo nixos-rebuild boot --flake "git+https://github.com/originalposter/qixos-community?ref=refs/tags/<tag>&dir=users/op/nubes/standalones/qixos-admin#default"
```

A new template family starts on the seed template's `qixos.Switch`, so while the seed
template is behind, a new family needs the second switch too.
