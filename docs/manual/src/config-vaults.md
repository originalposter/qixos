# Config vaults

A config vault is a nube that holds your nube configs as git repos and serves them to your
templates over qrexec. You edit your configs there rather than in the admin, and they never
leave your machine. To the realm config a vault is a `remoteFlake` like any other.

## Why use one

A nube config can live in three places. A `localFlake` lives in the admin, which we
recommend using for as little as possible, the way you would dom0. A `remoteFlake` on a
forge takes your configs off your machine, and a private repository would need credentials
in the templates that fetch it. A vault keeps your configs on your machine and out of the
admin. Templates fetch from it over qrexec with no keys, the vault itself needs no network,
and dom0 policy alone decides which nubes can read which repository.

It is also the easiest place to edit. A template fetching `refs/qixos/live` builds whatever
is on disk in the vault, so you can change a file and switch without committing or pushing
anything.

## How it works

The vault runs three qrexec services. Each takes a repository name as its argument, and
dom0 policy decides which qube may call it for which repository. There is no sshd and no
key on the vault.

- `qixos.ReadConfigVault` serves a repository for fetching, to any nube the policy allows:
  a template fetching a nube config, or a nube where you clone a repository to work on it.
- `qixos.WriteConfigVault` accepts a push, for when you edit a repository in another qube.
- `qixos.RelockConfigVault` lets `qixos-rebuild relock` on the admin update the flake
  locks in a repository.

A nube with the `qubes-git-client` module from qixos-community reaches the vault through
URLs like `git+ssh://config-vault.qube/realm`. For a host ending in `.qube`, git calls the
vault over qrexec instead of running ssh. The basic template config includes the module.

A repository with a worktree can be edited in the vault without committing anything. Each
fetch records the working tree as `refs/qixos/live`, so a template fetching that ref builds
whatever is on disk.

## Setting one up

Add the vault to your realm config. Give it no network, since nothing it does needs one,
and take its own nube config from somewhere other than itself, or whoever can push to the
vault decides what the vault runs:

```nix
appVms.config-vault = {
  properties = {
    label = "black";
    netvm = "none";
  };
  remoteFlake = {
    url = "git+https://github.com/originalposter/qixos-community?ref=unstable&dir=users/op/nubes/appvms/config-vault";
    output = "qixosAppConfigurations.default";
  };
};
```

The vault's nube config imports the `config-vault` blueprint. Your own can do the same with
`opQixCommunity.nixosModules.modules.blueprints.config-vault`.

The vault makes no repositories itself. In the vault, make one with a worktree to edit in,
or a bare one if nobody edits there:

```
git init ~/config-vault/realm
git init --bare ~/config-vault/other.git
```

Then allow reading in dom0, in a file under `/etc/qubes/policy.d/`:

```
qixos.ReadConfigVault +realm @tag:created-by-qixos-admin config-vault allow
```

This lets every nube in the realm fetch. To narrow it, name the nubes that need to
instead. For `qixos-rebuild relock`, add:

```
qixos.RelockConfigVault * qixos-admin  config-vault allow
qixos.LockFlakes        * config-vault @dispvm      allow target=@dispvm:<lock nube>
```

where `<lock nube>` is a nube with a netvm and `templateForDispvms = true`, for the
disposables that fetch the new locks.

Finally, point nube configs at the vault:

```nix
remoteFlake = {
  url = "git+ssh://config-vault.qube/realm?ref=refs/qixos/live&dir=browser";
  output = "qixosAppConfigurations.default";
};
```

Use a branch such as `?ref=master` instead of `refs/qixos/live` to build only what is
committed. `qixos-rebuild relock` then leaves that nube config alone.

## Relocking

`qixos-rebuild relock` only re-locks nube configs fetched from a vault's `refs/qixos/live`.
It writes the new locks into the vault's working tree without committing them, and only the
live ref carries the working tree. For any other nube config, such as one fetched from a
branch, a tag or a commit, it says why and leaves it alone.

## Things to know

Every qube the read line allows can read everything in that repository, and a relock sends
a repository's whole working tree to disposables with network access. Keep nothing secret
in a vault repository.

A push to the branch the vault has checked out is refused while the vault has uncommitted
edits, including locks a relock wrote. Commit or discard them in the vault, then push again.
