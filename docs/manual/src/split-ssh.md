# Split SSH

Split SSH keeps your ssh keys in a vault nube with no network. Other nubes use the keys
without ever holding them: `ssh` or `git` in a nube asks the vault to sign, over qrexec,
and the vault asks you before it does. A compromised nube can ask for signatures while dom0
lets it, but cannot take a key away. The modules for it are in qixos-community.

## How it works

The vault runs `ssh-agent` with your keys loaded, and the qrexec service `qubes.SshAgent`,
which connects each call to that agent.

A client nube has a socket for each vault it uses, `/run/split-ssh/<vault>.sock`, that
looks like an ordinary ssh-agent. Every connection to it is a `qubes.SshAgent` call to the
vault. `SSH_AUTH_SOCK` names the default vault's socket, so `ssh`, `git` and anything else
that uses an agent work as they are.

Only the agent protocol crosses qrexec: the client asks which keys there are and asks for
signatures. For each signature the vault shows a dialog, in its own window, asking whether
to use the key.

## Setting it up

Add the vault to your realm config, with no network:

```nix
appVms.split-ssh = {
  properties = {
    label = "purple";
    netvm = "none";
  };
  remoteFlake = {
    url = "git+https://github.com/originalposter/qixos-community?ref=unstable&dir=users/op/nubes/appvms/split-ssh-nube";
    output = "qixosAppConfigurations.default";
  };
};
```

That nube config turns on the server module, and also [backs the vault up](backups.md) to
a nube called `backup-repo-nube`. Your own can turn on the server module alone:

```nix
opQixCommunity.nixosModules.modules.features.qubes-split-ssh.server
{ qubesSplitSshServer.enable = true; }
```

In the vault, make a key in `~/.ssh/keys`:

```
mkdir -p ~/.ssh/keys
ssh-keygen -t ed25519 -f ~/.ssh/keys/id_ed25519
```

The vault loads every key in that directory when it starts. For a key added later, restart
the vault or run `systemctl --user restart ssh-add-keys`. `~/.ssh/keys/id_ed25519.pub` is
the public key to give the server or forge.

Each client turns on the client module and names its vault:

```nix
opQixCommunity.nixosModules.modules.features.qubes-split-ssh.client
{ qubesSplitSsh = { enable = true; vault = "split-ssh"; }; }
```

Then allow the calls in dom0, in a file under `/etc/qubes/policy.d/`, one line per client:

```
qubes.SshAgent * dev split-ssh allow
```

The vault's dialog names the key but not the nube asking for it. With `ask` in place of
`allow`, dom0 also asks each time, and its dialog names the caller.

## More than one vault

A vault offers every key it holds to every client dom0 lets call it. To keep keys for
different purposes apart, put them in different vaults. `extraVaults` gives a client more
vaults, each with its own socket, used only by what you point at it:

```nix
qubesSplitSsh = {
  enable = true;
  vault = "split-ssh";
  extraVaults = [ "split-ssh-work" ];
};
```

Point an ssh `Host` block at one in `~/.ssh/config`:

```
Host *.work.example.com
  IdentityAgent /run/split-ssh/split-ssh-work.sock
```

or one command, with `SSH_AUTH_SOCK=/run/split-ssh/split-ssh-work.sock git push`.

## Keys that sign without asking

Something that runs unattended, such as a backup to an sftp server, cannot wait for you to
confirm. A vault's `autoKeyDirs` are directories whose keys sign without asking. Its
`keyDirs`, by default `~/.ssh/keys`, ask:

```nix
qubesSplitSshServer = {
  enable = true;
  keyDirs = [ ];
  autoKeyDirs = [ "/home/user/.ssh/keys" ];
};
```

Such a key signs for every nube dom0 lets call the vault, so give it a vault of its own and
allow only the nube that needs it.
