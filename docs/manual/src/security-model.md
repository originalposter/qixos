# Security model

QixOS aims to keep what Qubes guarantees: nothing in a realm can reach the rest of your
Qubes system beyond what you grant it. Inside a realm it adds trust relationships that
Qubes does not have, and this page lists them. [Security practices](security.md) is what to
do about them.

## The hierarchy

QubesOS arranges qubes in a hierarchy of control. dom0 controls everything. Below it are
templates and standalones, and below each template the AppVMs that boot from it. A qube
that is compromised can harm what is below it, but not what is above it or beside it,
except through qrexec policy you have written to allow it.

A realm hangs off that tree as one more branch. Its admin sits below dom0 and above every
qube it created:

![The Qubes hierarchy with a QixOS realm under dom0](hierarchy.drawio.svg)

Inside a realm, QixOS adds two paths that Qubes does not have:

- **Into the template, from whoever controls a nube config.** A template evaluates the nube
  config of every AppVM in its family, so whoever can change one of those configs, such as
  the owner of the repo it is fetched from, reaches the template at evaluation time. The
  AppVM itself has no write access to its own nube config, and an AppVM compromised while it
  runs still cannot reach its template.
- **Sideways, between siblings.** Every AppVM in a family reads the template's
  `/nix/store`, which holds every sibling's nube config and built system. Siblings can read
  each other's configs but not write to them.

## The realm boundary

dom0 automatically tags every qube the admin creates with `created-by-<admin>`, and the admin cannot put
that tag on a qube it did not create. The admin's [qrexec policy](qrexec-policy.md) grants
it rights over qubes with that tag and nothing else, apart from reading a few global
properties and a few properties of dom0 and `sys-net`. It cannot read or change your other
qubes.

Nubes are qubes. They reach the rest of the system the way any qube does: through their
netvm, and through whatever qrexec policy you write for them.

## The admin

The admin has full control of every qube in its realm. It creates and deletes them, sets
their properties, and runs `qixos.Switch` as root in every template and standalone.
Whoever controls the admin controls the realm, and nothing outside it.

The admin evaluates the realm config, which is yours. Like any standalone it also
evaluates, builds and activates its own nube config, but never another nube's. It sends
each template a description of what to build and, for local flakes, a copy of the repo
they are in. A template sends nothing back but an exit code, so a compromised template
cannot compromise the admin.

## Evaluation, build and activation times

Nix turns a config into a running system in three stages, and each runs different code
with different powers.

**Evaluation** interprets the Nix code to work out what to build. It runs in the process
doing the evaluating, outside any sandbox. It fetches flake inputs from the network, writes
what it fetches to the store, can read files that process can read, and can start builds
along the way. Nix makes no promise that evaluating untrusted code is safe. In QixOS the
admin evaluates the realm config, and a template evaluates every nube config in its
family, as root.

**Build** turns what evaluation produced into packages in the store. Each build runs in
Nix's sandbox, without network access and with only the inputs it declared. In QixOS the
template builds everything for its family.

**Activation** switches the running system to the built one: it writes `/etc`, starts
services and runs the packages. In QixOS a template activates only its own system, and
each AppVM activates its own when it boots.

So a package only an AppVM asks for is built in the template but never runs there outside
the build sandbox. Whatever that package does when it runs, it does in the AppVM that asked
for it. The nube config itself is the exception: it runs in the template, at evaluation
time. This will be improved in the future, so that a template no longer has to trust the
nube configs of its AppVMs.

## Template families

A template is only as trustworthy as the least trusted nube config in its family, since it
evaluates all of them as root.

A `localFlake` puts the whole git repo it is in into the template's store, not only the
nube config's directory, so every AppVM in that family can read the whole repo.

A disposable made from a nube runs that nube's config.

## Standalones

A standalone nube evaluates, builds and activates its own config. Only the admin and dom0
can reach it.
