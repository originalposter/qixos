# What QixOS is

[QixOS] is a combination of [QubesOS] and [NixOS]. It is [installed] as an isolated
sub-system of Qubes. QixOS is constituted by a set of [realms], each
realm is a collection of NixOS VMs called [nubes]. Each realm has exactly 1
[`qixos-admin`][qixos-admin] nube. The `qixos-admin` creates and manages nubes
within its realm. The realm boundary is enforced by the [qrexec policy], this
makes sure the `qixos-admin` can only manage nubes that it creates.

The `qixos-admin` uses a command called [`qixos-rebuild`][qixos-rebuild] to declaratively
specify what the realm will look like. The `qixos-rebuild` command takes in a [flake]
describing a [realm config]. The realm config declares what nubes should be provisioned,
what their QubesOS properties are and what their [nube config] should be. The [nube config]
declares what NixOS configuration should be applied inside of a nube. It is written in the
realm config or in a flake of its own.

[TemplateVMs] in QixOS serve the function of building each [AppVM child's][AppVMs] nube
configuration and storing these config builds and their dependencies in the template's
[`/nix/store`][nix-store]. The template nubes do not serve the purpose of configuring the
root filesystem or services of their child app nubes. Each app nube's file system
configuration is described entirely by its nube config.

The realm config should live inside of the `qixos-admin`. A nube config that is a flake of
its own can live either [remotely in a git repo], [locally in the admin] or locally in a separate nube called
a [config vault].

QixOS aims to be highly modular, configurable and extensible. It encourages users to build
their own configurations and libraries and to share these in a [qixos-community] GitHub
repository. The community repo contains a set of pre-configured nubes that can be used and
modified in whatever way the user wishes. The community configurations utilize certain
design and usage patterns that we think work really well in QixOS. Some examples of these
are [split-ssh], [config vault], [data backup], and [test realms].

QixOS aims to uphold a [security capability at parity][security model] with QubesOS. There are some
[security practices] that should be observed when using QixOS.

QixOS is still rapidly evolving inside its alpha stage and things will change quickly for a
while. Use at your own risk.

[QixOS]: https://qixos.org/
[QubesOS]: https://www.qubes-os.org/
[NixOS]: https://nixos.org/
[installed]: installing.md
[nubes]: concepts.md#nubes
[realms]: concepts.md#realms
[qixos-admin]: concepts.md#realms
[qrexec policy]: qrexec-policy.md
[qixos-rebuild]: qixos-rebuild.md
[flake]: concepts.md#flakes
[realm config]: concepts.md#realm-config-and-nube-config
[nube config]: concepts.md#realm-config-and-nube-config
[TemplateVMs]: concepts.md#template-families
[AppVMs]: concepts.md#template-families
[nix-store]: https://nix.dev/manual/nix/stable/store/
[remotely in a git repo]: local-and-remote-flakes.md#remoteflake
[locally in the admin]: local-and-remote-flakes.md#localflake
[config vault]: config-vaults.md
[qixos-community]: https://github.com/originalposter/qixos-community
[split-ssh]: split-ssh.md
[data backup]: backups.md
[security practices]: security.md
[security model]: security-model.md
[test realms]: test-realms.md
