# Changelog

## Unreleased

### AppVM builds can fetch git sources again
Since AppVM builds run unprivileged, a template could not fetch a git source missing from
the binary cache for an AppVM, and its switch failed with "Could not resolve host". A
template has the fix once it has booted its new configuration. If the first switch after
this update still fails that way, shut the template down and switch again.

### A template whose switch fails is left running
After an AppVM build error (18), a network error (19) or a full disk (20), `qixos-rebuild`
now leaves the template running, as it did after every other failure. Its AppVMs, those
that did build included, get what it built once you shut it down.

### Seeing a template's log from the admin
`qixos-rebuild apply` and `switch` take `--print-from-templates`, which prints what each
template and standalone logs while it switches. It is the same text as its
`/var/qixos/switch.log`. Without the flag nothing a template writes is shown, as before.
A template prints its log from its second switch on, once it runs the new `qixos.Switch`.

### apply deletes qubes that the config moves other qubes off
Moving AppVMs to another family and removing their old one in the same config made every
`apply` fail with "could not delete <template>, each still in use", until the AppVMs' templates
were changed by hand. Moving a nube's `netvm` or `defaultDispvm` off a qube the same config
removes was refused too. `apply` now moves them first and deletes after.

### Nubes can use sys-firewall as their netvm
`apply` refused a nube with `netvm = "sys-firewall"`, saying the netvm could not be found,
because the admin was allowed to see `sys-net` but not `sys-firewall`. A new install lets
the admin read the same three things of both. On an existing install, add these lines to
`/etc/qubes/policy.d/55-<admin>.policy` in dom0:

    admin.vm.List + <admin> sys-firewall allow
    admin.vm.tag.Get +created-by-<admin> <admin> sys-firewall allow target=dom0
    admin.vm.property.Get +provides_network <admin> sys-firewall allow target=dom0

### Nubes use the keyboard layout set in Qubes
A nube now types in the layout Qubes gives it, the qube's `keyboard_layout` property, as a
stock Qubes VM does, and a change to that property applies while the nube runs. Before,
every nube used `us` whatever the property said.

### AppVMs are built as a throwaway user
A template now evaluates and builds each AppVM's config as a throwaway user that exists
only for that AppVM's build, with no access to `/rw`, `/home`, `/usr/local`, qrexec, the
system bus, or the template's X server. A bug in nix's evaluator that an AppVM's config
sets off is no longer root on the template. Locks are still made by root, and the template
copies every locked input into the store before its AppVMs build.

- No lock a switch makes, on a template or a standalone, can read `/rw`, `/home` or
  `/usr/local` any more, so a `path:` input naming one fails to lock.
- nix's caches no longer carry over between AppVM builds.
- Keeping the throwaway users off the X server needs a kernel with Landlock version 6 or
  later (Linux 6.12), as the kernels Qubes gives its VMs have. A template that boots an
  older kernel of its own builds no AppVM, and its switch.log says why.
- A template whose `nix.settings.allowed-users` leaves out some users, as nixpkgs' hardened
  profile does, builds no AppVM, since the throwaway users cannot reach the nix daemon.

### The realm config manages the admin, the seed template and the nix-dvm
The template that new templates are cloned from is now called the seed template. The
realm config has three new keys, all optional:

    seedTemplate = { name = "qixos-admin-base-template"; properties = ...; nube = ...; };
    nixDvm = { properties = ...; nube = ...; };
    admin = { properties.label = "black"; inputs = ...; nube = ...; };

Each takes a config the way a nube does, `nube` or a flake. The seed template and the
nix-dvm are a family: `seedTemplate.inputs` are its inputs and the nix-dvm is its AppVM.

- `baseTemplate` is gone and a config that sets it is refused. The seed template is
  `<admin>-seed-template` unless `seedTemplate.name` says otherwise. An install made
  before this release has `<admin>-base-template`. Either set `seedTemplate.name` to
  that, or have the admin make the seed template under its new name, in two applies:

  1. Set `seedTemplate.name = "<admin>-base-template"` and add this family, then run
     `qixos-rebuild apply --no-switch`. Its config is a placeholder that is never built:

         nubeFamilies."<admin>-seed-template" = {
           template = { properties.label = "black"; remoteFlake = { url = "github:example/unused"; output = "unused"; }; };
           appVms = { };
         };

  2. Remove that family and `seedTemplate.name`, and apply again.

  Do not rename the qube in dom0. Qubes renames by cloning and deleting, and a clone made
  in dom0 does not carry the `created-by-<admin>` tag. The old `<admin>-base-template`
  stays, and can be removed in dom0.
- `managementTag` is no longer needed. It is always `created-by-<admin>`, and a config
  that sets anything else is refused.
- `apply` now creates `<admin>-nix-dvm`, an AppVM of the seed template with
  `templateForDispvms` and the default netvm. Point the `qixos.LockFlakes` policy line at
  it. Without `nixDvm` it runs the seed template's system.
- No nube can be called `<admin>`, `<admin>-nix-dvm` or the seed template's name.
- With `admin` set, every `switch` also switches the admin, last and without shutting it
  down, and then tries to activate the new configuration. A `qixos-rebuild` that changed
  is used from the next run. Without `admin` the admin is left as it is.
- An `admin` written with `nube` goes in the realm config's `flake.nix` or in
  `families/<admin>.nix`, like a standalone.
- The seed template is switched only when `seedTemplate` gives it a config, after every
  nube and before the admin. It is then started and built on every `switch`. Without a
  config it is left as it is, and `nixDvm` cannot have a config either.
- The relock disposables run the seed template's system and can read its store. A
  `seedTemplate` or `nixDvm` written with `nube` sends it the realm config's `flake.nix`,
  as for any inline family.
- A seed template from before inline nubes refuses a `nube`. The `switch` then fails after
  everything else has switched. Give `seedTemplate` a `remoteFlake` on this release for
  one switch, and then the `nube`.

### A nube config no longer has to enable flakes
Core now sets `nix.settings.experimental-features = [ "nix-command" "flakes" ]` on every
nube. A template whose config left it out switched once and then failed every later
switch at `nix flake lock`. A config that also sets it keeps working.

A template already in that state cannot switch to the fix. Roll it back first, as root
in it: `nix-env -p /nix/var/nix/profiles/system --rollback`, then
`/nix/var/nix/profiles/system/bin/switch-to-configuration switch`.

### Families and the realm config
`qixos-rebuild` now uses the manual's names in its messages: a template and its AppVMs are
a family, not a cluster, and the outer config is the realm config. In the realm config,
`nubeFamilies` is the new name of `nubeClusters`.

- `nubeClusters` still works.
- An inline family's own file is read from `families/<template name>.nix`. If you kept one
  in `clusters/`, move it.
- An inline family can no longer name an input `realm`.

### A failed switch says what went wrong
`qixos-rebuild` now follows a failed switch's exit status with what it means and what to
do about it, for every status a switch can end with, qrexec's 125 to 127 included. Two
statuses are new. 19 means a lock or build failed because a download could not reach the
network. 20 means something failed with the template's root volume nearly full. Both used
to show as a broken config or a failed untar. After a 19 or 20 the admin goes on to the
next family or standalone, as it does after an 18. A template reports them from its second
switch on, once it runs the new `qixos.Switch`. A failed git step in a switch now exits 16
as documented, rather than 13. An apply that would remove a qube other qubes still point to,
or one dom0 uses as a qubes-wide default, now says so instead of ending in a traceback.

### Nube configs can be written in the realm config
A family can now keep its nubes' configuration in the realm config instead of a flake
per nube. It names its flake inputs under `inputs`, and each nube's `nube` is a function
from those inputs to its `modules`. The manual's page on nube configs in the realm config
has an example and the rules for versions, local directories and config vaults.

- The admin never calls a `nube` and fetches none of a family's `inputs`. It does fetch
  the realm config's own top-level inputs, so keep everything a nube uses in its
  family's `inputs`.
- Every nube of an inline family can read the realm config's `flake.nix`. Put a family
  in `families/<template name>.nix` to keep it from the others.
- A template takes an inline family only after it has switched once to this release
  from a flake. New inline families need a base template on this release.
- The generated flake moved from `/var/qixos/template-flake` to `/var/qixos/flake`. The
  old directory stays until you delete it.

### A lock for an inline family's inputs
`qixos-rebuild relock` now locks the url inputs of each family written in the realm
config, in a disposable, and writes the lock to `families/<template name>.lock` beside the
realm config. Each switch sends that file to the template, which builds from the versions
in it. `relock --input <name>` moves one input and keeps the others. The manual's page on
nube configs in the realm config has the details.

- `relock` now starts a disposable for every inline family, so a realm with inline
  families needs a lock nube and the `qixos.LockFlakes` policy line. The disposable has to
  reach every url input of the family. An input only the template can fetch, such as a
  private repo behind split-ssh, fails that family's relock.
- A template uses the lock only once it runs this release. Until then a switch still
  succeeds and builds from the template's own lock, so move `qixCore` there once with
  `switch --update`. A family cloned from an older base template needs the same.
- `relock --input` needs the lock nube to run this release.
- `relock` no longer prints what its disposables print, for localFlakes as well. Pass
  `--print-from-disposable` to see it, for example when a relock fails.
- A family with a lock goes back to the lock on the switch after a `switch --update`.
  Use `relock` to move its inputs.

### Qubes agents updated to the Qubes 4.3 release
The Qubes packages in every nube now match a Qubes 4.3 dom0.

- **Migration:** update the nubes first by updating the each templates `flake.lock` and running
  `qixos-rebuild apply`, then `nixos-rebuild` the admin and reboot it.

### Core no longer refuses a nixpkgs release
Core used to fail a nube's evaluation unless its nixpkgs reported release 26.11. That
check is gone, and so is the `services.qubes.core.allowUnsupportedNixpkgs` option.

### Pin nixpkgs to version 26.11 and bump it
Switch the repo flake and install flake to follow nixpkgs-26.11 and also bump their flake.lock.

### Every nube has git
`git` is now part of every nube's system packages, and `qixos-rebuild`, `qixos.Switch`
and `qixos.LockFlakes` carry their own. A template, a lock nube or an admin no longer
needs it in its own config for a `localFlake`, a config vault or a flake with git inputs
to build.

### Nubes no longer build a NixOS initrd
Core sets `boot.initrd.enable = false` where it used to pin the scripted initrd with
`boot.initrd.systemd.enable = false`, which nixpkgs now warns is deprecated. A qube boots from the kernel and initramfs dom0
gives it, so the initrd was never used and is no longer built.

- A nube config that sets `boot.initrd.enable = true` now conflicts with core and fails
  to evaluate.

### `qixos-rebuild relock` re-locks localFlakes and the flakes a config vault serves
`qixos-rebuild --flake <outer config> relock` bumps the `flake.lock` of every nube built
from a `localFlake` or from a config vault's `refs/qixos/live` (qixos-community's
`blueprints.config-vault`), and `switch --update` or `apply --update` then builds them.
Neither the admin nor the vault runs nix on an inner config: each flake goes to a
disposable of its own over `qixos.LockFlakes`, which every nube now has, and the lock it
sends back is checked and written into the admin's checkout or the vault's worktree. The
admin does not show what a disposable prints unless you pass
`relock --print-from-disposable`. A vault keeps it in
`~/.local/state/qixos/relock-<repo>.log`, which ends saying which flakes were
re-locked and which were not, and why. Every other nube is listed with the reason it was
left alone: a flake on a forge, or one on a branch, tag or rev. Only each nube's own
`flake.lock` moves: a flake it reaches by a relative `path:` input keeps its own pins.

Each `flake.lock` is re-locked in a disposable of `<admin>-nix-dvm`, which `apply` creates.
A new install lets the admin start these disposables in
`/etc/qubes/policy.d/55-<admin>.policy`. On an existing install, add this line there:

    qixos.LockFlakes * <admin> @dispvm allow target=@dispvm:<admin>-nix-dvm

Each flake costs a disposable started and its inputs fetched from scratch, so a relock
takes a while. The nix-dvm, and a vault, need a `qixCore` that includes this change. A
nix-dvm without a config runs the seed template's system, which on an install from before
this release predates it, so give `seedTemplate` a config first.

### A localFlake is built as `git add -A` would record it
A localFlake's git root used to reach its template whole, `.git` included, and the build
saw only the files git tracked, so a new file failed the switch with "is not tracked by
Git" until someone ran `git add`. It is now sent as `git add -A` would record it, leaving
your index alone: untracked files are built, and what the tree's own `.gitignore` files
name, and the history, stay on the admin. `qixos-rebuild relock` sends its disposables the
same tree.

- An untracked file now lands in the template's `/nix/store`, readable by every nube in
  the cluster, as a committed one always has. Keep anything that must not out with a
  `.gitignore` in the tree: the checkout's `.git` is not read, so neither
  `.git/info/exclude` nor a global excludes file applies, and a file force-added despite a
  `.gitignore` is left out.
- A `result` link that a `.gitignore` in the tree names no longer fails the switch.
- `self.rev` is no longer set for a localFlake, since the template's copy has no commit.
  It was set only when the checkout had no uncommitted change.

### DNS in nubes answers at once
Name lookups in a nube no longer take about five seconds each: systemd-resolved now gets
the qube's nameservers.

### Nubes can be network VMs
A nube with `providesNetwork = true` in the outer config can be other qubes' `netvm`, in
the place of sys-firewall or a VPN qube, not sys-net. Its inner config needs nothing for
it. One whose NixOS nftables ruleset flushes everything on load will not forward: set
`networking.nftables.flushRuleset = false`.

`qixos-rebuild apply` now gives a qube it creates a `netvm` naming another qube at the
end of the apply rather than when creating it.

`qubes.VMExec` works in nubes, and a standalone nube's `qixos-appvm-switch.service` no
longer fails on every boot.

### Nubes play audio
Every nube with the gui agent now runs PipeWire with the Qubes audio module, so sound goes
to the audio qube (dom0 or sys-audio) the same way it does from a stock Qubes template.
Applications speaking PulseAudio or ALSA work too.

Set `services.qubes.audio.enable = false` in a nube that should stay silent.

A nube that set up PulseAudio itself (`services.pulseaudio.enable = true`) no longer
evaluates, since NixOS will not run PulseAudio beside PipeWire's replacement for it.
Remove that setting, or set `services.qubes.audio.enable = false` to keep your own.

### A template is built before its AppVMs, and each AppVM on its own
A switch used to build a template and every AppVM of its cluster as one nix build. It now
builds the template, activates it, and then builds the AppVMs one after another.

- **Switch twice after upgrading.** The switch that brings a template onto this version
  is still carried out by the old code, which builds the template and nothing else. Until
  the second switch its AppVMs have no configuration of their own, and boot as the
  template with `qixos-appvm-switch.service` failed.
- **A template needs less memory.** It evaluates one configuration at a time rather than
  the whole cluster at once, so a `memory` raised to get a large cluster through a switch
  can likely come down.
- **One AppVM failing no longer fails its cluster.** The template and the AppVMs that did
  build are switched as usual. The one that failed keeps the configuration it last built
  successfully, and unless an AppVM build was killed for memory, `qixos-rebuild` carries on
  with the remaining clusters and then exits non-zero, naming the template whose
  `/var/qixos/switch.log` says which AppVM it was.
  The switch exits with 18 in this case.
- **An AppVM's inputs are fetched by the template's new configuration.** What a template
  module provides for fetching, split-ssh for a private repo for instance, is running by
  the time the AppVMs are fetched. If the new configuration cannot be activated without a
  reboot the AppVMs are built anyway, and one that needed it fails by itself.
- The template's generated flake is now `/var/qixos/template-flake/flake.nix` and describes
  the template alone, no longer `/var/qixos/current-flake/flake.nix`. Each AppVM has a
  generated flake of its own at `/var/qixos/appvm-flakes/<name>/flake.nix`, which builds it
  against the same `nixpkgs` and `qixCore` the template was built from.
- An AppVM's configuration is found at `/var/qixos/activation/<name>/nixos` rather than
  under `/run/qixos/activation`.
- The copies of `localFlake` directories shipped to a template are kept in
  `/var/qixos/local-repos` rather than `/var/qixos/current-flake/local-repos`.
- Nothing reads `/var/qixos/current-flake` any more, and an upgraded template keeps it.
  Delete it by hand if you want the space back.

### Log lines say when, and how long since the last one
Every line `qixos-rebuild` logs now starts with the time and with how long ago the previous
line was, as in `+63s`. `/var/qixos/switch.log` and the template's journal carry the same
gap, and the switch logs a line as the template and each AppVM finishes building, so the
gap on it is how long that build took.

### Other qubes can reach a nube over qubes.ConnectTCP
A `qubes.ConnectTCP` call into a nube failed every time: the caller got exit status 127 and
the nube's journal said `Service not found: qubes.ConnectTCP+<port>`, even with the
service installed and something listening on the port. `qubes.UpdatesProxy` had the same
fault for any qube using a nube as its updates proxy. Both now work.

A switch to this version fixes it, for an AppVM once it has rebooted. Calls into a nube
still need their own line in dom0's qrexec policy, as before.

### The qrexec agent is updated to 4.2.25
Every nube's qrexec agent moves from 4.2.21 to 4.2.25, on the same Qubes 4.2 branch.

### Bug fixes
- **A nube stays reachable after a process is killed for memory.** When the kernel
  killed a process started over qrexec for memory, a nix build in `qixos.Switch` for
  instance, systemd stopped the qrexec agent with it, and the qube answered no qrexec
  call until it was restarted. The next switch of such a template failed with a
  `BrokenPipeError` and no error code. The agent now keeps running.
- **An AppVM's first boot no longer reports its switch failed.**
  `qixos-appvm-switch.service` sometimes failed with status 4 on boot, although the
  AppVM had switched to its own configuration. The console login now waits for the
  switch to finish, which removes the race.

## v0.2.0

### Security
Three issues are fixed in this release.

- **AppVMs inherited their template's ssh host keys**. An AppVM's root volume is a fresh
  snapshot of its template's, so a host key written to the template's `/etc/ssh` was present
  in every nube of the cluster, and sshd used the key it found rather than generating one.
  Every nube answered ssh as the same machine and held every other nube's private host key.
  Any of them could impersonate the rest, and anything keyed to the host identity, `agenix`
  and `sops-nix` included, was decryptable across the cluster. The keys now live under
  `/rw/qixos/ssh` on the private volume, which is the only per-nube storage there is. See
  "Host ssh keys no longer stored in /etc/ssh".
- **qixos.Switch wrote output to qixos-admin**. `qixos-rebuild` inherited
  the switch's stdout and stderr, and the switch runs on a template evaluating configs qixos-admin
  does not trust. This was an unnecessary attack surface into the admin that has been closed.


### Nube properties
`memory`, `maxmem`, `vcpus`, `autostart`, `includeInBackups`, `qrexecTimeout`,
`shutdownTimeout` and `defaultDispvm` can now be set on a nube. `memory` was accepted and
silently ignored before, so a config declaring it did nothing.

A property qixos does not know is now an error rather than being dropped, which catches a
misspelling and a property from a newer qixos alike.

`defaultDispvm` must name a qube that exists or that the same config declares, and that
sets `templateForDispvms`. Standalone nubes are validated the same way as the rest, which
they were not before.


### netvm is left alone when a config says nothing about it
Omitting `netvm` used to put a qube back on the qubes default. It now leaves the qube as
it is, like every other property.

To ask for the default, say so: `netvm = "default"`. `netvm = "none"` still means no
network, and existing declarations of it are unaffected. The same three states work for
`defaultDispvm`.


### Core says which nixpkgs release it supports
A nube picks its own nixpkgs and core's modules are evaluated against it. Core names the
release it is built and checked against, 26.11, and refuses the rest at evaluation rather
than failing later in a way that is hard to attribute. An option core uses that was renamed
fails loudly on its own, but one whose default moved does not, and this is what catches the
second kind. To build against another release anyway, set
`services.qubes.core.allowUnsupportedNixpkgs = true` in the nube's config.


### nixpkgs 26.11
Core is built against nixpkgs 26.11, having been on 26.05.


### User units are no longer capped by the memory a nube booted with
A nube boots at its `memory` allocation and balloons up afterwards, but the kernel fixes
`threads-max` from the memory present at boot and systemd derives `DefaultTasksMax` from
that, neither recomputed. A nube that ended up with gigabytes still capped its user units
at a few hundred tasks, and a browser exceeds that across its content processes: thread
creation fails and the process dies. `DefaultTasksMax` is now unset.


### qixos.Switch tells the admin nothing but an exit status
A template evaluates and builds inner configs qixos does not trust, and qrexec connects a
service's stdout and stderr to the caller. Both are now closed, so a template cannot put
bytes of its choosing in front of the admin.

The switch logs to the template's journal and to `/var/qixos/switch.log` instead, and
`qixos-rebuild` prints that path on every switch.


### An out-of-memory kill during a switch is reported as one
Building a template's configuration is the largest thing that happens in a cluster, and a
template that runs out of memory takes the nix build with it rather than `nixos-rebuild`,
which then exits with an ordinary failure that says nothing about memory. The switch now asks
the kernel instead of reading the exit status: it compares the `oom_kill` counter in
`/proc/vmstat` from before the build, and reports an out-of-memory kill on that.

The build also raises its own `oom_score_adj` so the kernel prefers it to the switch
machinery around it, which is what lets the report be made at all rather than dying with it.


### Disposable nubes boot app-templates configuration
A disposable is named when it starts, so the switch job found no configuration under that
name, gave up, and left the qube running the template's system. It now looks itself up
under the nube it was disposed from.

There is no way to give a disposable a configuration distinct from its app-templates', and a
named disposable behaves no differently: its own name is never consulted.


### qrexec endpoints are served from /etc/qubes-rpc
Services were found through `QREXEC_SERVICE_PATH`, one store path per package, which left
`/etc/qubes-rpc` empty on every nube. They are now merged into the directory qrexec reads
by default, and two packages claiming one service name fail the build rather than
resolving by list order. `services.qubes.qrexec.packages` is unchanged.

`/etc/qubes/rpc-config` is now installed, having been missing entirely. It carries the
per-service settings qrexec reads beside a service, so nine services a nube already
implements change behaviour: `qubes.OpenInVM`, `qubes.StartApp`, `qubes.OpenURL`,
`qubes.SelectFile`, `qubes.SelectDirectory`, `qubes.ShowInTerminal` and
`qubes.InstallUpdatesGUI` now wait for the GUI session, and `qubes.ConnectTCP` and
`qubes.UpdatesProxy` no longer have a service descriptor written into their data.

`qubes.VMExecGUI` is restored. It was removed from the agent package along with
`qubes.VMExec`, which it symlinks to, and never recreated. Without it a GUI command run in
a disposable started before the session existed and found no `DISPLAY`.


### Removing nubes that name each other
Qubes refuses to remove a qube another one still points at, through `netvm` or
`defaultDispvm`. An apply removing both ends now retries until the order works out rather
than failing on whichever it reached first.

Removing only the qube being pointed at is refused before anything is deleted, since a
config that cannot be applied should not cost a qube on the way to saying so. Naming a
qube the qubes-wide default points at is reported separately, because the fix for that one
is in dom0 rather than in the config.


### systemd no longer breaks an ordering cycle while booting a nube
`qubes-rootfs-resize` was ordered after `qubes-qrexec-agent`, which put `local-fs.target`
behind units that run late in boot and closed a loop back through it. systemd resolves an
ordering cycle by deleting a job from the loop and booting anyway, so every boot dropped a
unit without failing, and which unit depended on where systemd entered the loop:
`local-fs.target` itself on some boots, `systemd-tmpfiles-setup`, `nss-user-lookup.target`,
`systemd-update-utmp` or `network.target` on others.

The ordering that unit actually needs is already declared in the unit qubes ships, so the
added edge is gone. Ordering is computed before conditions, so this cost a unit on AppVMs too,
where `qubes-rootfs-resize` never runs.


### Nubes keep the qubes nameservers across a switch
Nix and Qubes fought over control of `/etc/resolv.conf` which resulted in dns being broken in a nube
if it switched. Now Qubes alone owns `/etc/resolv.conf` and dns does not break on a switch.


### App nubes follow their template's qixCore
App nubes now use their templates nixpkgs and qixCore versions instead of having their own.
The exception is if the `directBuild` option is used.
This lets the template save on disk space by only building 1 version of packages.


### The user's default.target waits for a session
A nube started the user's `default.target` whether or not a graphical session existed, so
units that assume one failed at boot in a nube that has none. It starts when a session does.


### Home-manager no longer runs privileged
Home-manager carried a privileged status it does not need. Configurations follow the
de-privileged format.

Users are encouraged to use the nixos module for home-manager instead.


### An installed template builds the release it was installed from
The flake shipped to a template's `/etc/nixos` named no ref for qixos core and took nixpkgs
from `nixos-unstable`, and no lock shipped beside it. So the first rebuild after an install
resolved both afresh: core's default branch rather than the release, and whatever
nixos-unstable was that day. Two installs of the same version produced different systems.

Core is now pinned to the release tag there, and nixpkgs follows core's own, so the template
is built against the nixpkgs core is checked against rather than a second choice that can
disagree with it.


### The installed template declares its stateVersion
The template the installer builds now sets `system.stateVersion = "26.05"`, the value core
gives every nube. Left unset, nixpkgs defaults it to its own release, so it moved whenever
the lock did.

It matters because the built `nixos` template is where a cluster's state begins.
Every qixos-created template is downstream of the `qixos-admin-base-template` which is downstream
of `nixos`. Now `stateVersion` is consistently `26.05` throughout the entire creation process.


### Fixes
- Protocol error codes no longer exceed 255, so they survive a process exit. The
  out-of-memory report could not previously fire because its code arrived truncated.
- A nube created by an apply gets its properties on that same run rather than the next.
- A nube with two properties to change gets both. Only one was applied, and which one
  depended on field order.


### Nube disk sizes are declarative
A nube can now say how big its volumes should be, in a `volumes` block next to
`properties`:

```nix
volumes = {
  root = "20 GiB";
  private = "3 GiB";
};
```

`apply` grows a volume that is below the declared size. Sizes are floors, so a volume
already at or above one is left alone, and shrinking is not supported. `root` belongs to
templates and standalones; an AppVM's root is a snapshot of its template's, which qubes
will not resize.

Growing the volume of a running nube also grows the filesystem on it now. The
`qubes.ResizeDisk` endpoint dom0 calls to do that shipped with unresolved paths and
failed on any nube, leaving the growth stuck at the block device until the next boot.


### Host ssh keys no longer stored in /etc/ssh
Fixed an issue where the default `host_*` ssh keys were stored in `/etc/ssh/`.

This meant that all appVMs shared the same host ssh keys.
This is especially problematic because `agenix` and `nix-sops` use the host to decrypt secrets from the nix store.

Turning this off, for anyone planting host keys from a secrets store instead, is
`services.qubes.sshHostKeys.enable = false`.


### Project
QixOS has the GPL-2-or-later LICENSE.

The repository moved from codeberg.org to github.com.

Significant parts of the project are now being built with the help of LLMs.

The signing key's fingerprint is published so release tags can be verified.
