# Backups

A nube's root is rebuilt from its nube config on every boot, so the only state worth backing
up is its private volume, `/rw`. With your configs in git and `/rw` in a backup, a nube can
be recreated on other hardware. The backup modules in qixos-community do this with
[restic](https://restic.net/), and no nube needs a network for it.

## How it works

Three kinds of nube take part.

A **repo nube** holds one restic repository per nube that backs up, and serves them over the
qrexec service `qixos.ResticBackup`. It picks the repository by the name qrexec gives the
caller, which a nube cannot choose, so each nube reaches its own repository and nothing
else. The service is append-only: a compromised nube can add snapshots but cannot delete or
prune them.

Each **nube that backs up** runs restic against that service. restic encrypts before
anything leaves the nube, so the repo nube stores data it cannot read.

A **password nube** derives every nube's backup password from one passphrase with
`qixos-backup-key`. Nothing is stored: on a new machine the passphrase and the nubes' names
are enough, and the names are in the repo nube. Each nube gets its own password, so a
compromised nube holds the key to its own backups only.

## Setting it up

The repo nube's nube config imports the repo module and turns it on:

```nix
opQixCommunity.nixosModules.modules.features.backup.repo
{ qixosBackupRepo.enable = true; }
```

Allow the calls in dom0, in a file under `/etc/qubes/policy.d/`:

```
qixos.ResticBackup * @tag:created-by-qixos-admin backup-repo allow
```

This admits every nube in the realm. To narrow it, name the nubes that back up instead.

Each nube that backs up imports the client and names the repo nube:

```nix
opQixCommunity.nixosModules.modules.features.backup.client
{ qixosBackup = { enable = true; repoNube = "backup-repo"; automatic = true; }; }
```

With `automatic` it backs up 10 minutes after boot and every 6 hours after that. Without
it, it backs up when you run `sudo qixos-backup-restic` in the nube. `paths` changes what is
backed up from the default of all of `/rw`, and `exclude` adds restic exclude patterns.
Caches are left out already: `~/.cache`, `node_modules`, and any directory with a
`CACHEDIR.TAG`.

The password nube needs `qixos-backup-key`, which the `password` profile brings:

```nix
opQixCommunity.nixosModules.modules.profiles.password
```

## Giving a nube its password

A nube's password is never in a nube config. It lives in `/rw/qixos/backup/env` in the nube.
In the password nube, write it to a file and copy it over:

```
qixos-backup-key browser > env
qvm-copy env
```

`qixos-backup-key` asks for your passphrase and prints a short fingerprint of it. Write the
fingerprint down next to the passphrase: if a later run shows another one, you mistyped.

Then in the nube, here `browser`:

```
sudo install -D -m 600 ~/QubesIncoming/<password nube>/env /rw/qixos/backup/env
sudo qixos-restore
```

## Restoring

Backups do not run in a nube until `qixos-restore` has. Otherwise a freshly created nube
would back up its empty `/rw` as the latest snapshot, and a restore of the latest would then
bring back nothing.

`sudo qixos-restore` restores the latest snapshot and turns backups on. If the repository
is empty, it only turns backups on. It keeps files that differ from the snapshot and names
them; `--overwrite` replaces them. `--new` turns backups on without restoring, and refuses
a repository that already has snapshots.

For anything else there is `restic-nube`, which is restic with the nube's repository and
password filled in:

```
sudo restic-nube snapshots
sudo restic-nube restore <id> --target /
```

## Where the backups are kept

By default the repositories are directories in the repo nube's own private volume,
`~/qixos-backup-repos/<nube>`. That already gets them off the nubes they came from, and each
is a plain restic repository: copied to a USB stick, `restic -r <copy>` reads it with no
service involved.

To pass them on to a server, set `qixosBackupRepo.storage.settings` to any storage
[rclone](https://rclone.org/) supports, such as `{ type = "sftp"; host = "..."; }`. The
settings end up in the store, so credentials go in `storage.environmentFile`, a file in the
repo nube. The append-only rule holds only on the repo nube's side, so give those
credentials append-only rights on the server too if it has them. An sftp server's host key
is trusted the first time it is seen and checked from then on.

## Things to know

Everything rests on the passphrase. Anyone with it can read every nube's backups, and
without it nobody can, you included.

A nube's name ties everything together. Its repository is the one named exactly after it,
and its password is derived from that same name. So a nube only finds its backups under the
name it had when they were made: rename it, or recreate it under another name, and it gets
an empty repository and a password that opens nothing of the old one. Likewise,
`qixos-backup-key` has to be given the nube's exact name.

Pruning is done by hand, in the repo nube, with the password of the nube whose snapshots
you are pruning.

A backup that fails is a failed unit, so a nube that never got its password shows up in
`systemctl --failed` rather than going quietly without backups.

A backup to a repo nube that was shut down can fail while that nube is still starting.
Run it again.
