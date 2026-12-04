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
  servicePackages =
    ["${pkgs.qubes-core-qrexec}" "${pkgs.qubes-core-agent-linux}"]
    ++ config.services.qubes.qrexec.packages;

  # Merged into the two directories qrexec reads by default rather than left as a search
  # path over store paths, so that /etc shows what the qube actually serves. Two packages
  # claiming one service name fail the build here instead of resolving by list order.
  qrexecEtc = pkgs.buildEnv {
    name = "qubes-rpc";
    paths = servicePackages;
    pathsToLink = ["/etc/qubes-rpc" "/etc/qubes/rpc-config"];
    # A service such as qubes.ConnectTCP is a link to /dev/tcp/<host>, and qrexec spots
    # one by reading the entry's own link text. buildEnv links each entry to the package's
    # file instead, which leaves qrexec reading a store path, so these entries are pointed
    # at /dev/tcp directly.
    postBuild = ''
      for entry in $out/etc/qubes-rpc/*; do
        target=$(readlink "$entry") || continue
        tcp=$(readlink "$target") || continue
        case "$tcp" in
          /dev/tcp/*) ln -sfn "$tcp" "$entry" ;;
        esac
      done
    '';
  };
in
  with lib; {
    options.services.qubes.qrexec = {
      enable = mkEnableOption "the qubes remote exec agent daemon";
      packages = mkOption {
        type = types.listOf types.path;
        default = [];
        description = ''
          List of packages containing {command}`qrexec` services.
          All files found in
          {file}`«pkg»/etc/qubes-rpc/`
          will be included, as will any per-service settings the package ships
          alongside them in {file}`«pkg»/etc/qubes/rpc-config/`.
        '';
        apply = map getBin;
      };
    };

    config = mkIf config.services.qubes.qrexec.enable {
      services.qubes.core.enable = true;

      boot.kernelModules = ["xen_evtchn" "xen_gntalloc"];

      # rpc-config carries the per-service settings qrexec reads next to a service:
      # `wait-for-session` for anything needing the GUI session up before it runs, and the
      # stream settings ConnectTCP and UpdatesProxy need to not have a service descriptor
      # written into their data.
      environment.etc."qubes-rpc".source = "${qrexecEtc}/etc/qubes-rpc";
      environment.etc."qubes/rpc-config".source = "${qrexecEtc}/etc/qubes/rpc-config";

      # adding to system packages will cause their xdg autostart files to be picked up
      environment.systemPackages = [
        pkgs.qubes-core-qrexec
      ];

      security.polkit.enable = true;
      security.pam.services.qrexec = {
        rootOK = true;
      };

      # TODO  just override parts of existing service?
      systemd.services.qubes-qrexec-agent = {
        description = "Qubes remote exec agent";
        requires = ["qubes-db.service"];
        wantedBy = ["multi-user.target"];
        after = ["systemd-modules-load.service" "xendriverdomain.service" "systemd-user-sessions.service"];
        environment = {
          QREXEC_SERVICE_PATH = "/etc/qubes-rpc";
          # By default the agent also searches /run/qubes/rpc-config and
          # /usr/local/etc/qubes/rpc-config for a service's settings, and a setting there
          # includes force-user. /run/qubes is group-qubes writable (qubes-sysinit.sh, so
          # the user's own sockets can live there) and /usr/local is /rw/usrlocal, so
          # either lets the user, or whatever runs as the user, hand a service to root
          # at its next call. Qubes does not defend user against root inside a VM;
          # core does not need to open that door either. The agent is the only process
          # that loads these (agent/qrexec-agent.c), and it honours this override like
          # the one above.
          QUBES_RPC_CONFIG_PATH = "/etc/qubes/rpc-config";
        };
        # The agent copies every service's stderr to a `logger` child it finds on PATH
        # (libqrexec/open_logger.c). NixOS gives a unit coreutils, findutils, grep, sed
        # and systemd, not util-linux, and without logger that child exits before
        # reading, leaving the service to write stderr into a pipe nobody reads.
        path = [pkgs.util-linux];

        serviceConfig = {
          Type = "notify";
          ExecStartPre = "${pkgs.coreutils}/bin/mkdir -p /var/log/qubes";
          ExecStart = "${pkgs.qubes-core-qrexec}/lib/qubes/qrexec-agent";
          KillMode = "process";
          # Every qrexec call runs in this unit's cgroup. With the default `stop`, one
          # OOM-killed call (a build in qixos.Switch) leaves the qube without qrexec.
          OOMPolicy = "continue";
          # FIXME: Does SELinux makes sense here?
          SELinuxContext = "system_u:system_r:local_login_t:s0-s0:c0.c1023";
        };
      };
    };
  }
