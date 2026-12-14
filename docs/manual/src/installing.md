# Installing

QixOS is installed from dom0 onto an existing Qubes system. Your existing qubes are left
alone: the install adds three qubes and a qrexec policy that lets the admin manage the
qubes it creates.

What the install does:

1. Builds a NixOS template, packaged as an `.rpm`, in a throwaway standalone qube. That
   qube needs network access and about 50 GB of disk.
2. Installs it as the `nixos` template from a second throwaway qube with `qvm-template`. A
   temporary qrexec policy lets that qube create templates and touch `nixos`, nothing else.
   The policy and both throwaway qubes are removed afterwards.
3. Clones `nixos` into `qixos-admin-seed-template`, the seed template every template in the
   realm is cloned from, and builds the admin's nube config from qixos-community on it.
4. Creates `qixos-admin` as a standalone from the seed template, so the admin starts out on
   that config. The seed template stays on it until your realm config gives it one under
   [`seedTemplate`](realm-config.md#the-admin-the-seed-template-and-the-nix-dvm).
5. Adds the admin's permanent qrexec policy, which also lets the admin start disposables of
   `qixos-admin-nix-dvm` for `relock`, and tags the admin and the seed template with
   `created-by-qixos-admin`.

Steps 1 and 2 happen once per machine. Steps 3 to 5 make one realm; for another realm you
repeat them under another admin name.

You end up with `nixos`, `qixos-admin-seed-template` and `qixos-admin`. QixOS uses `nixos`
again only to make another realm, so you can use it for anything, or delete it if you will
not make another.

## Script or by hand

[Install steps](install-steps.md) has the same 13 steps both ways. `install.sh` runs them
from dom0. A script in dom0 can do anything, so check its hash against the signed one
before you run it. It records each finished step in `/var/lib/qixos-install/` and skips it
on the next run, so after a failure you can shut down the qube the failed step was using
and run it again. `sudo bash dom0_qixos_install.sh 6` stops after step 6, and
`sudo QIXOS_ADMIN_NAME=qixos-admin-test bash dom0_qixos_install.sh` makes a second realm, such as a
[test realm](test-realms.md).

By hand takes longer, and you read every line before it goes into dom0. The parts to read
closely are the two policies: the temporary one in step 5 and the admin's in step 12.
[The qrexec policy](qrexec-policy.md) explains what the admin's allows.

The install fetches from GitHub at the `v0.2.0` tag: the template build from qixos, and the
admin's config from the author's directory in qixos-community. Those are what you are
trusting besides the script.

Once it is done, [Your first nube](first-nube.md) goes on from `qixos-admin`.
