# Troubleshooting

A problem shows up in one of three places: the admin, the template that builds the nube,
or the AppVM as it boots.

## On the admin

`qixos-rebuild` checks the realm config before it changes anything, so mistakes such as a
`netvm` that doesn't exist, two nubes with one name, or deleting a qube another still uses
are reported there, and nothing is touched.

A failed switch says much less. The template only sends back an exit code:

| Code | Meaning |
|------|---------|
| 10 | An error the switch did not expect. The log has the traceback. |
| 13 | The template could not unpack a local flake. |
| 15 | Locking or building the template failed. |
| 16 | The template could not make a local flake into a git repo. |
| 17 | The template ran out of memory. |
| 18 | The template switched, but some of its AppVMs failed to build. |

An AppVM that fails to build keeps the system it last built, so code 18 costs only the
AppVMs that failed.

## On the template

The template writes the whole story to `/var/qixos/switch.log`. Read it from the admin:

```
qvm-run -p basic 'tail -50 /var/qixos/switch.log'
```

The flakes the template generated are next to it, in `/var/qixos/template-flake/` and
`/var/qixos/appvm-flakes/<name>/`.

## On the AppVM

An AppVM boots its template's system, and then `qixos-appvm-switch.service` switches it to
its own. Inside the AppVM:

```
systemctl status qixos-appvm-switch
journalctl -u qixos-appvm-switch
```

`No qixos config for qube: <name>` means the template has never built this AppVM. Look in
the template's `switch.log` for why.

## Common causes

**The template's disk is full.** Builds fail on trivial derivations like `etc-bashrc` with
no other message, or the admin reports a broken pipe while sending a local flake. Check
with `qvm-run -p basic 'df -h /'`. Free space with `sudo nix-collect-garbage -d` in the
template, or give it a bigger root with `volumes.root` in the realm config.

**The template runs out of memory.** A template builds one nube at a time, so it needs the
memory for its largest nube, not for the whole family. Raise its `memory` and `maxmem`.

**An AppVM didn't change.** The template has to have rebuilt and shut down before the AppVM
restarts. For a `localFlake`, check that you passed `--update` and that new files are added
to git.
