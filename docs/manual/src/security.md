# Security practices

A nube is a qube and is isolated like any other. What QixOS adds are a few trust
relationships inside a realm, which the [security model](security-model.md) describes. This
page is what to do about them.

## Never put a raw secret in a Nix config

No password, key or token belongs in a nube config, the realm config or any file they
reference. A nube config ends up in its template's `/nix/store`, and every AppVM in the
family can read that store. So can anything the config references: files, strings, flake
inputs. Don't put credentials in a `remoteFlake` URL either: the URL is sent to the
template and written into its lock file.

Keep secrets in vault app nubes, in their home directories, the way
[split-ssh](split-ssh.md) keeps keys. Don't keep secrets in `qixos-admin`.

## Keep secrets out of templates

A template evaluates the nube config of every AppVM in its family, as root. While it does,
a nube config can read the template's `/home` and `/rw` and leave what it finds in the store
for the rest of the family. Keep nothing in a template you would not show every nube config
in its family.

## Group nube configs by trust

What sets a template family's trust level is its nube configs, not what its AppVMs do. As on
Qubes, an AppVM that is compromised while it runs cannot reach its template. A nube config
can, because the template evaluates every nube config in its family with Nix, as root.

Nix runs builds in a sandbox, but evaluating a config and fetching its inputs happen outside
it, in the evaluating process, and Nix makes no promise that evaluating untrusted code is
safe. A bug in the evaluator can let a malicious nube config run code as root on the template.
That persists, and reaches every AppVM the template builds from then on.

So a template is only as trustworthy as the least trusted nube config in its family. Group
nube configs by how much you trust where they come from: your own configs together, and a
config from someone you don't know in a family of its own, away from anything sensitive.

This will be improved in the future, so that a template no longer has to trust the nube
configs of its AppVMs.

## Keep the admin for administration

The admin has full control of every qube in its realm. Editing your configs there is fine,
but out of an abundance of caution we recommend using the admin for as few purposes as
possible, as you would dom0. A [config vault](config-vaults.md) takes the config
editing out of it.
