# Troubleshooting

A problem shows up in one of three places: the admin, the template that builds the nube,
or the AppVM as it boots.

## On the admin

`qixos-rebuild` checks the realm config before it changes anything, so mistakes such as a
`netvm` that doesn't exist, two nubes with one name, or deleting a qube another still uses
are reported there, and nothing is touched.

A failed switch says much less. The template only sends back an exit code, which
`qixos-rebuild` prints with what it means:

| Code | Meaning |
|------|---------|
| 10 | An error the switch did not expect. The log has the traceback. |
| 13 | The template could not unpack a local flake. |
| 15 | Locking or building the template failed. |
| 16 | The template could not make a local flake into a git repo. |
| 17 | The template ran out of memory. |
| 18 | The template switched, but some of its AppVMs failed to build. |
| 19 | The template could not reach the network, so a download failed. |
| 20 | Something failed with the template's disk nearly full. |
| 125 | qrexec itself failed, so the switch may have stopped part way. |
| 126 | dom0 refused the call, or could not start the template, usually for lack of memory. |
| 127 | The template has no `qixos.Switch`, so it is not running QixOS. |

An AppVM that fails to build keeps the system it last built. After an 18, 19 or 20,
`qixos-rebuild` goes on to the next template or standalone. After any failure the template is
left running, and its AppVMs, those that did build included, get what it built once you shut
it down.

## On the template

The template writes the whole story to `/var/qixos/switch.log`. Read it from the admin:

```
qvm-run -p basic 'tail -50 /var/qixos/switch.log'
```

Or pass `--print-from-templates` to `apply` or `switch` and the log is printed as the
switch runs.

The flakes the template generated are next to it. `/var/qixos/flake/` holds the template's,
and for a family [written in the realm config](inline-nube-configs.md) that one flake holds
every nube. A family built from flakes also has one per AppVM in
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

**The template's disk is full.** The switch usually exits 20. Otherwise builds fail on
trivial derivations like `etc-bashrc` with no other message, or the admin reports a broken
pipe while sending a local flake. Check with `qvm-run -p basic 'df -h /'`. Free space with
`sudo nix-collect-garbage -d` in the template, or give it a bigger root with `volumes.root`
in the realm config.

**The template runs out of memory.** The switch exits 17. A template builds one nube at a
time, so it needs the memory for its largest nube, not for the whole family. Raise its
`memory` and `maxmem`.

**The template can't reach the network.** The switch exits 19. A template downloads
through the updates proxy, so check that its proxy qube, which dom0's `qubes.UpdatesProxy`
policy names, is running and online. A standalone downloads through its netvm.

**An AppVM didn't change.** The template has to have rebuilt and shut down before the AppVM
restarts. For a `localFlake`, check that you passed `--update` and that new files are added
to git.
