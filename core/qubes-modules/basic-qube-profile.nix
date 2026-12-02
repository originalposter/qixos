# Copyright (c) 2024 eV Quirk
# Copyright (C) 2026 op (op@qixos.org)
# Derived from https://github.com/evq/qubes-nixos-template (MIT)
# SPDX-License-Identifier: GPL-2.0-or-later
{
  config,
  lib,
  pkgs,
  ...
}: {
  services.qubes.qrexec.enable = true;
  services.qubes.gui.enable = true;
  services.qubes.networking.enable = true;
  services.qubes.usb.enable = true;
  services.qubes.appmenus.enable = true;

  fonts.enableDefaultPackages = true;

  # When running in PVH mode, the qubes init script will bind mount the kernel modules here
  systemd.tmpfiles.rules = [
    "d /lib/modules 0755 root root"
  ];
  # When running in PVH mode, the qubes init script expects /sbin/init to exist
  boot.loader.initScript.enable = true;

  # Don't use the GRUB 2 boot loader since it conflicts with initScript.enable
  boot.loader.grub.enable = false;

  # A qube boots dom0's initramfs, never this one, and that runs $toplevel/init. With
  # the systemd initrd enabled, $toplevel/init is bare systemd and stage 2 never
  # remounts dom0's read-only root or runs activation.
  boot.initrd.enable = false;
}
