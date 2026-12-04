# Copyright (c) 2024 eV Quirk
# Copyright (C) 2026 op (op@qixos.org)
# Derived from https://github.com/evq/qubes-nixos-template (MIT)
# SPDX-License-Identifier: GPL-2.0-or-later
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.services.qubes.core;
in
  with lib; {
    options.services.qubes.core = {
      enable = mkEnableOption "the core qubes services";
      networking = mkEnableOption "include core qubes networking services";
      package = mkOption {
        type = types.package;
        description = "qubes-core-agent-linux package as configured by the qubes module options";
        internal = true;
      };
      allowUnsupportedNixpkgs = mkOption {
        type = types.bool;
        default = false;
        description = ''
          Build this nube against a nixpkgs release qixos core has not been checked
          against. The check exists because an option core uses may have been renamed,
          which fails loudly, or had its default changed, which does not.
        '';
      };
      username = mkOption {
        type = types.str;
        description = "the username of the primary account";
        default = "user";
      };
    };
    config = mkIf cfg.enable (
      let
        qubes-core-agent-linux =
          if cfg.networking
          then (pkgs.qubes-core-agent-linux.override {enableNetworking = true;})
          else pkgs.qubes-core-agent-linux;
      in {
        services.qubes.core.package = qubes-core-agent-linux;
        services.qubes.db.enable = true;

        users.groups = {
          qubes = {
            # supposedly this should be 98, however 995 matches the debian value
            gid = 995;
          };
          "${cfg.username}" = {
            gid = 1000;
          };
        };
        # We don't need to set shell as defaulting to bash here because nixos already does that
        users.users.${cfg.username} = {
          createHome = true;
          group = "${cfg.username}";
          extraGroups = ["qubes" "wheel"];
          home = "/home/${cfg.username}";
          isNormalUser = true;
          # Passwordless default on qubes
          password = lib.mkDefault "";
          uid = 1000;
        };
        security.sudo.wheelNeedsPassword = false;
        security.pam.services.su.text = lib.mkDefault (lib.mkBefore ''
          auth sufficient ${pkgs.linux-pam}/lib/security/pam_succeed_if.so use_uid user ingroup qubes
        '');
        # ensure qvm-console-dispvm is logged in
        services.getty.autologinUser = "${cfg.username}";

        # A nube boots at its `memory` allocation and qmemman balloons it up afterwards.
        # The kernel derives threads-max from the memory present at init and systemd takes
        # DefaultTasksMax as 15% of that, both once and neither recomputed, so a nube that
        # ends up with gigabytes still caps its user units at a few hundred tasks. Apps
        # launched through the qrexec fork server are user units, and a browser exceeds
        # that across its content processes: clone() returns EAGAIN and thread creation
        # fails somewhere that does not check for it.
        systemd.user.settings.Manager.DefaultTasksMax = "infinity";
        # The kernel's own threads-max is derived from boot memory the same way and caps
        # what TasksMax=infinity allows. The value is upstream's (misc/20-qubes-core.conf
        # in the agent, under usr/lib where NixOS does not look); set here so a live
        # switch applies it.
        boot.kernel.sysctl."kernel.threads-max" = 51200;

        fileSystems = {
          "/" = {
            device = "/dev/mapper/dmroot";
            fsType = "ext4";
          };
          "/proc/xen" = {
            device = "xen";
            fsType = "xenfs";
            noCheck = true;
            options = [ "nofail" ];
          };
          "/rw" = {
            device = "/dev/xvdb";
            fsType = "auto";
            options = [
              "noauto"
              "defaults"
              "discard"
              "nosuid"
              "nodev"
            ];
          };
        };
        systemd.tmpfiles.rules = [
          # create mount point
          "d /rw 0755 root root"
          # create mount point
          "d /usr/local 0755 root root"
          # mkdir so that first-boot-completed can be created here
          "d /var/lib/qubes 0755 root root"
        ];
        swapDevices = [
          {
            device = "/dev/xvdc1";
          }
        ];

        # qfile-unpacker needs setuid otherwise it fails during initgroups
        security.wrappers.qfile-unpacker = {
          owner = "root";
          group = "root";
          source = "${qubes-core-agent-linux}/bin/qfile-unpacker";
          setuid = true;
        };

        # adding to system packages will cause their xdg autostart files to be picked up
        environment.systemPackages = [
          qubes-core-agent-linux
          # Every nube: nix runs git for any git input a flake has, and a config vault,
          # a localFlake or a template's own flake is a git repo.
          pkgs.git
        ];
        services.udev.packages = [
          pkgs.qubes-linux-utils
          qubes-core-agent-linux
        ];
        systemd.packages = [
          pkgs.qubes-linux-utils
          qubes-core-agent-linux
        ];

        # on other distros this is added on install of the package,
        # rather than create another module we just include in core
        systemd.services.qubes-meminfo-writer = {
          # ensure the service is started on boot, since Install is ignored
          wantedBy = ["multi-user.target"];

          serviceConfig = {
            ExecStart = ["" "${pkgs.qubes-linux-utils}/bin/meminfo-writer 30000 100000 /run/meminfo-writer.pid"];
          };
        };

        systemd.services.qubes-early-vm-config = {
          # ensure the service is started on boot, since Install is ignored
          wantedBy = ["sysinit.target"];

          serviceConfig = {
            ExecStart = ["" "${qubes-core-agent-linux}/lib/qubes/init/qubes-early-vm-config.sh"];
          };
        };

        systemd.services.qubes-misc-post = {
          # ensure the service is started on boot, since Install is ignored
          wantedBy = ["multi-user.target"];

          serviceConfig = {
            ExecStart = ["" "${qubes-core-agent-linux}/lib/qubes/init/misc-post.sh"];
          };
        };

        systemd.services.qubes-mount-dirs = {
          # ensure the service is started on boot, since Install is ignored
          wantedBy = ["multi-user.target"];

          serviceConfig = {
            ExecStart = ["" "${qubes-core-agent-linux}/lib/qubes/init/mount-dirs.sh"];
          };
        };

        # mount-dirs.sh only mounts /rw and initialises /rw/home; under systemd it leaves
        # /home and /usr/local to the package's home.mount and usr-local.mount, which
        # nothing wants on its own. This unit Requires= both and then bind-mounts the
        # qubes-bind-dirs.d entries, so enabling it is what mounts /home. Upstream enables
        # it from its systemd preset, which NixOS does not apply. A unit that needs /home
        # orders after home.mount or this one, not after qubes-mount-dirs.
        systemd.services.qubes-bind-dirs = {
          wantedBy = ["multi-user.target"];

          serviceConfig = {
            ExecStart = ["" "${qubes-core-agent-linux}/lib/qubes/init/bind-dirs.sh"];
          };
        };

        systemd.services.qubes-rootfs-resize = {
          # ensure the service is started on boot, since Install is ignored
          wantedBy = ["multi-user.target"];
          unitConfig = {
            # TODO: standalones want this too, via /run/qubes/persistent-full.
            # Needs a real-qubes boot first.
            ConditionPathExists = "/run/qubes/this-is-templatevm";
          };

          serviceConfig = {
            ExecStart = ["" "${qubes-core-agent-linux}/lib/qubes/init/resize-rootfs-if-needed.sh"];
            # There are reports that this job can sometimes take about 3 minutes
            TimeoutStartSec = 300;
          };
        };

        #systemd.services.qubes-sync-time = {
        # TODO how to setup the timer?

        systemd.services.qubes-sysinit = {
          # ensure the service is started on boot, since Install is ignored
          wantedBy = ["sysinit.target"];

          serviceConfig = {
            ExecStart = ["" "${qubes-core-agent-linux}/lib/qubes/init/qubes-sysinit.sh"];
          };
        };

        systemd.sockets."qubes-updates-proxy-forwarder" = {
          # ensure the socket is activated, since Install is ignored
          wantedBy = ["multi-user.target"];
        };

        systemd.services."qubes-updates-proxy-forwarder@" = {
          serviceConfig = {
            ExecStart = ["" "${pkgs.qubes-core-qrexec}/bin/qrexec-client-vm --use-stdin-socket '' qubes.UpdatesProxy"];
          };
        };

        systemd.services.xendriverdomain = {
          serviceConfig = {
            ExecStartPre = "${pkgs.coreutils}/bin/mkdir -p /var/log/xen";
            # Note: the first "" overrides the ExecStart from the upstream unit
            ExecStart = ["" "${pkgs.xen}/bin/xl devd"];
          };
        };

        # since there is no global nix proxy setting, add aliases which will
        # inherit the proxy settings from nix-daemon set by update-proxy-configs
        environment.interactiveShellInit = ''
          __nix_with_proxy() {
            local p
            p=$(systemctl show nix-daemon -p Environment \
                | grep -oP '(?<=all_proxy=)[^ ]*')
            all_proxy=$p https_proxy=$p "$@"
          }
          alias nix='__nix_with_proxy nix'
          alias nix-shell='__nix_with_proxy nix-shell'
          alias nixos-rebuild='__nix_with_proxy nixos-rebuild'
        '';
      }
    );
  }
