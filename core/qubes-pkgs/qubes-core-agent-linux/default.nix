# Copyright (c) 2024 eV Quirk
# Copyright (C) 2026 op (op@qixos.org)
# Derived from https://github.com/evq/qubes-nixos-template (MIT)
# SPDX-License-Identifier: GPL-2.0-or-later
{
  fetchFromGitHub,
  lib,
  resholve,
  wrapGAppsNoGuiHook,
  stdenv,
  bash,
  coreutils,
  diffutils,
  e2fsprogs,
  dconf,
  desktop-file-utils,
  fakeroot,
  findutils,
  gawk,
  getent,
  gnome-packagekit,
  gnugrep,
  gobject-introspection,
  graphicsmagick,
  haveged,
  iproute2,
  kmod,
  librsvg,
  lsb-release,
  lvm2,
  mount,
  nettools,
  ntp,
  pandoc,
  parted,
  pkg-config,
  procps,
  psmisc,
  python3,
  python3Packages,
  qubes-core-qrexec,
  qubes-core-qubesdb,
  qubes-core-vchan-xen,
  qubes-linux-utils,
  gnused,
  shared-mime-info,
  socat,
  systemd,
  umount,
  util-linux,
  xdg-utils,
  libx11,
  zenity,
  # FIXME networking optional
  networkmanager,
  tinyproxy,
  nftables,
  conntrack-tools,
  enableNetworking ? false,
}: let
  scripts_using_functions = [
    "lib/qubes/init/qubes-early-vm-config.sh"
    "lib/qubes/init/qubes-sysinit.sh"
    "lib/qubes/init/misc-post.sh"
    "lib/qubes/init/mount-dirs.sh"
    "lib/qubes/init/setup-rwdev.sh"
    "lib/qubes/init/bind-dirs.sh"
    # dom0 (core-admin, qubes/vm/mix/net.py) calls this as root on a netvm after a
    # deferred netvm change, with a 10s timeout, and the script sources `functions`.
    "etc/qubes-rpc/qubes.WaitForNetworkUplink"
  ];
  scripts =
    scripts_using_functions
    ++ [
      "etc/qubes-rpc/qubes.Filecopy"
      "etc/qubes-rpc/qubes.ResizeDisk"
      "etc/qubes-rpc/qubes.VMShell"
      "etc/qubes-rpc/qubes.WaitForSession"
      # dom0 (core-admin, qubes/vm/dispvm.py) waits on this in a preloaded disposable.
      "etc/qubes-rpc/qubes.WaitForRunningSystem"
      "lib/qubes/init/functions"
      "lib/qubes/init/setup-rw.sh"
      "lib/qubes/init/resize-rootfs-if-needed.sh"
      "lib/qubes/resize-rootfs"
      "lib/qubes/update-proxy-configs"
    ];
in
  resholve.mkDerivation rec {
    version = "4.3.48";
    pname = "qubes-core-agent-linux";

    #PKG_CONFIG_SYSTEMD_SYSTEMDSYSTEMUNITDIR = "${placeholder "out"}/lib/systemd/system";

    src = fetchFromGitHub {
      owner = "QubesOS";
      repo = "qubes-core-agent-linux";
      rev = "v${version}";
      hash = "sha256-g8WjsPvGHgLYCCXWpqXKZpUt8AJkDZi7WrYo37t/ers=";
    };

    nativeBuildInputs =
      [
        bash
        desktop-file-utils
        gobject-introspection
        lsb-release
        pandoc
        pkg-config
        python3
        qubes-core-qubesdb
        qubes-core-vchan-xen
        qubes-linux-utils
        shared-mime-info
        wrapGAppsNoGuiHook
        libx11
      ]
      ++ (with python3Packages; [
        wrapPython
        distutils
        setuptools
      ]);

    buildInputs =
      [
        coreutils
        dconf
        fakeroot
        gawk
        gnome-packagekit
        gnused
        graphicsmagick
        haveged
        iproute2
        librsvg
        ntp
        parted
        procps
        python3
        qubes-core-qrexec
        qubes-core-qubesdb
        qubes-core-vchan-xen
        qubes-linux-utils
        socat
        xdg-utils
        zenity
      ]
      ++ lib.optional enableNetworking networkmanager
      ++ lib.optional enableNetworking tinyproxy
      ++ lib.optional enableNetworking nftables
      ++ lib.optional enableNetworking conntrack-tools
      ++ (with python3Packages; [
        dbus-python
        pygobject3
        pyxdg
      ]);

    postPatch = ''
      substituteInPlace Makefile --replace 'SHELL = /bin/bash' 'SHELL = ${bash}/bin/bash'

      substituteInPlace qubes-rpc/qubes.StartApp --replace '#!/usr/bin/python3 --' '#!${python3}/bin/python3 --'

      # skip installing qfile-unpacker / bin-qfile-unpacker as SUID
      sed -i 's/-m 4755/-m 755/g' qubes-rpc/Makefile
    '';

    buildPhase = ''
      # Fix for network tools paths
      # FIXME use substituteInPlace
      # sed 's:/sbin/ip:pkgs.iproute2/bin/ip:g' -i network/*
      # sed 's:/bin/grep:pkgs.grep/bin/grep:g' -i network/*

      # Fix for archlinux sbindir
      # FIXME use substituteInPlace
      # sed 's:/usr/sbin/ntpdate:/usr/bin/ntpdate:g' -i qubes-rpc/sync-ntp-clock

      for dir in qubes-rpc misc; do
          make -C "$dir"
      done
    '';

    # Don't move doc, needed in the subsequent packaging
    forceShare = ["man" "info"];

    # FIXME
    # - finish path fixup
    # - investigate which archlinux specific installs need replacement
    # - fixup services in lib/systemd/system/
    # - figure out how to adapt service dropins?
    installPhase =
      ''
        # install -D -m 0644 -- "boot/grub.qubes" "$out/etc/default/grub.qubes"
        make install-corevm \
            PYTHON_PREFIX_ARG="--prefix ." \
            DESTDIR="$out" \
            BINDIR=/bin \
            SBINDIR=/bin \
            LIBDIR=/lib \
            SYSLIBDIR=/lib \
            SYSTEM_DROPIN_DIR=/usr/lib/systemd/system \
            USER_DROPIN_DIR=/usr/lib/systemd/user \
            DIST=nixos \
            PYTHON=${python3}/bin/python3
        make -C app-menu install DESTDIR="$out" install BINDIR=/bin LIBDIR=/lib
        make -C misc install DESTDIR="$out" LIBDIR=/lib SYSLIBDIR=/lib
        make -C qubes-rpc DESTDIR="$out" BINDIR=/bin LIBDIR=/lib install
        make -C qubes-rpc/caja DESTDIR="$out" BINDIR=/bin LIBDIR=/lib install
        make -C qubes-rpc/kde DESTDIR="$out" BINDIR=/bin LIBDIR=/lib install
        make -C qubes-rpc/nautilus DESTDIR="$out" BINDIR=/bin LIBDIR=/lib QUBESLIBDIR=/lib/qubes install
        make -C qubes-rpc/thunar DESTDIR="$out" BINDIR=/bin LIBDIR=/lib install

        # fixup symlinks, noBrokenSymlinks should only fail for symlinks pointing inside the store
        IFS=; while read -r i; do \
          case ''$i in \
            ('''|'#'*) continue;; \
            (*[!A-Za-z0-9._-]*) \
              printf 'ERROR: bad data directory "%s"\n' "''$i" >&2; exit 1;;\
          esac; \
          ln -sf "/run/current-system/sw/share/''$i" $out/usr/share/qubes/xdg-override; \
        done < misc/data-dirs
        rm $out/usr/share/applications/defaults.list

        # install cron bindmount
        mkdir -p "$out/lib/qubes-bind-dirs.d"
        install -m 0644 "filesystem/30_cron.conf" "$out/lib/qubes-bind-dirs.d/30_cron.conf"

        # nixos does not have /etc/skel, initialize_home() requires it
        substituteInPlace "$out/lib/qubes/init/functions" --replace "/etc/skel" "/var/empty"

        # Fixup paths
        substituteInPlace "$out/bin/qubes-session-autostart" --replace "QUBES_XDG_CONFIG_DROPINS = '/etc/qubes/autostart'" "QUBES_XDG_CONFIG_DROPINS = \"$out/etc/qubes/autostart\""

        # use suid wrapper we will create in the module
        substituteInPlace "$out/etc/qubes-rpc/qubes.Filecopy" --replace "/usr/lib/qubes/qfile-unpacker" "/run/wrappers/bin/qfile-unpacker"

        for path in ${lib.concatStringsSep " " scripts_using_functions}; do
          substituteInPlace "$out/$path" --replace '/usr/lib/qubes/init/functions' "functions"
        done

        # A path test resholve leaves alone; the fallback writes /etc/hostname, a store
        # symlink here.
        substituteInPlace "$out/lib/qubes/init/qubes-early-vm-config.sh" \
          --replace-fail '[ -f /usr/bin/hostname ]' '[ -f ${nettools}/bin/hostname ]'

        # Where bind-dirs.sh looks for its .conf files; the cron one installed above lives
        # in this package rather than /usr/lib.
        substituteInPlace "$out/lib/qubes/init/bind-dirs.sh" --replace-fail '"/usr/lib/qubes-bind-dirs.d"' "\"$out/lib/qubes-bind-dirs.d\""

        # Install systemd script allowing to automount /lib/modules
        # install -m 644 "archlinux/PKGBUILD.qubes-ensure-lib-modules.service" "$out/usr/lib/systemd/system/qubes-ensure-lib-modules.service"

        # Install pacman hook to update desktop icons
        # mkdir -p "$out/usr/share/libalpm/hooks/"
        # install -m 644 "archlinux/PKGBUILD.qubes-update-desktop-icons.hook" "$out/usr/share/libalpm/hooks/qubes-update-desktop-icons.hook"

        # Install pacman hook to notify dom0 about successful upgrade
        # install -m 644 "archlinux/PKGBUILD.qubes-post-upgrade.hook" "$out/usr/share/libalpm/hooks/qubes-post-upgrade.hook"

        # Install pacman.d drop-ins (at least 1 drop-in must be installed or pacman will fail)
        # mkdir -p -m 0755 "$out/etc/pacman.d"
        # install -m 644 "archlinux/PKGBUILD-qubes-pacman-options.conf" "$out/etc/pacman.d/10-qubes-options.conf"

        # remove the default VMExec definition since we need to modify it's PATH based on user args in the updates module
        rm "$out/etc/qubes-rpc/qubes.VMExec"
        # also remove VMExecGUI since it points to VMExec and will be a dangling link
        rm "$out/etc/qubes-rpc/qubes.VMExecGUI"
        # VMRootExec is `exec /usr/bin/qubes-vmexec`, a path that does not exist here; dom0
        # only calls it once a qube advertises supported-rpc.qubes.VMRootExec, which none does.
        rm "$out/etc/qubes-rpc/qubes.VMRootExec" "$out/etc/qubes/rpc-config/qubes.VMRootExec"

        mv "$out/usr/bin/qubes-vmexec" "$out/bin/"
        ${lib.optionalString enableNetworking ''
          # The firewall daemon's launcher, written by setup.py beside qubes-vmexec's.
          mv "$out/usr/bin/qubes-firewall" "$out/bin/"
        ''}
        mv "$out/usr/share" "$out/share"
        mv "$out/etc/systemd/system/xendriverdomain.service" "$out/lib/systemd/system/"

        rm -rf "$out/usr/bin"
        rm -rf "$out/var/run"
      ''
      + lib.optionalString (!enableNetworking) ''
        # mock update-proxy-configs with an empty script
        echo "#!${bash}/bin/sh" > "$out/lib/qubes/update-proxy-configs"
        chmod +x "$out/lib/qubes/update-proxy-configs"
      ''
      + lib.optionalString enableNetworking ''
        make -C network install \
            PYTHON_PREFIX_ARG="--prefix ." \
            DESTDIR="$out" \
            BINDIR=/bin \
            SBINDIR=/bin \
            LIBDIR=/lib \
            SYSLIBDIR=/lib \
            SYSTEM_DROPIN_DIR=/usr/lib/systemd/system \
            USER_DROPIN_DIR=/usr/lib/systemd/user \
            DIST=nixos
        make install-netvm \
            PYTHON_PREFIX_ARG="--prefix ." \
            DESTDIR="$out" \
            BINDIR=/bin \
            SBINDIR=/bin \
            LIBDIR=/lib \
            SYSLIBDIR=/lib \
            SYSTEM_DROPIN_DIR=/usr/lib/systemd/system \
            USER_DROPIN_DIR=/usr/lib/systemd/user \
            DIST=nixos

        # overwrite the broken symlink created by make install-netvm
        ln -sf ../../lib/qubes/qubes-setup-dnat-to-ns $out/etc/dhclient.d/qubes-setup-dnat-to-ns.sh

        for path in lib/qubes/init/network-uplink-wait.sh lib/qubes/setup-ip lib/qubes/update-proxy-configs ; do
          substituteInPlace "$out/$path" --replace '/usr/lib/qubes/init/functions' "functions"
        done

        # The netvm side's hardcoded /usr and /sbin paths. $out is the unresholved output,
        # which the resholved one keeps as a dependency.
        substituteInPlace "$out/lib/qubes/init/network-proxy-setup.sh" \
          --replace-fail '/usr/lib/qubes/init/functions' "$out/lib/qubes/init/functions" \
          --replace-fail '/usr/lib/qubes/qubes-setup-dnat-to-ns' "$out/lib/qubes/qubes-setup-dnat-to-ns"
        # qubes-iptables wants nft at /sbin/nft and its rules in /etc/qubes.
        substituteInPlace "$out/lib/qubes/init/qubes-iptables" \
          --replace-fail '/sbin/$IPTABLES' '${nftables}/bin/$IPTABLES' \
          --replace-fail 'IPTABLES_DATA_DIR=/etc/qubes' "IPTABLES_DATA_DIR=$out/etc/qubes"
        # setup-ip gives systemd-resolved the qubes nameservers behind
        # `[ -x /usr/bin/resolvectl ]`. resholve rewrites commands, not paths in such tests,
        # so the test is pointed at the resolvectl the call after it runs.
        substituteInPlace "$out/lib/qubes/setup-ip" \
          --replace-fail '[ -x /usr/bin/resolvectl ]' '[ -x ${systemd}/bin/resolvectl ]'
        # Used with the harden-network-interfaces qubes service on.
        substituteInPlace "$out/etc/xen/scripts/vif-route-qubes" \
          --replace-fail '/usr/lib/systemd/systemd-sysctl' '${systemd}/lib/systemd/systemd-sysctl' \
          --replace-fail '/etc/sysctl.d/81-qubes.conf.optional' "$out/etc/sysctl.d/81-qubes.conf.optional"

        cat >> "$out/lib/qubes/update-proxy-configs" <<EOT

        # NixOS
        if [ -d /run/current-system ]; then
            # setup for anything using nix-daemon
            # A fixed-output build gets every proxy variable the daemon lacks as an empty
            # string, and git takes an empty http_proxy or https_proxy as no proxy, whatever
            # all_proxy says.
            mkdir -p /run/systemd/system/nix-daemon.service.d
            cat > /run/systemd/system/nix-daemon.service.d/override.conf <<EOF
        # This file is automatically generated by Qubes (\$0 script).
        # All modifications here will be lost.
        [Service]
        Environment="all_proxy=\$PROXY_ADDR"
        Environment="http_proxy=\$PROXY_ADDR"
        Environment="https_proxy=\$PROXY_ADDR"
        EOF

            # also setup the proxy for our updates check explicitly since some downloads
            # (e.g. flake updates) do not go through the nix daemon
            mkdir -p /run/systemd/system/qubes-update-check.service.d
            cp /run/systemd/system/nix-daemon.service.d/override.conf /run/systemd/system/qubes-update-check.service.d/override.conf

            systemctl daemon-reload
            systemctl restart nix-daemon
        fi
        EOT

        substituteInPlace "$out/etc/udev/rules.d/99-qubes-network.rules" --replace '/usr/bin/systemctl' '${systemd}/bin/systemctl'

        mv "$out/etc/udev/rules.d/99-qubes-network.rules" "$out/lib/udev/rules.d/"
      '';

    solutions = {
      default = {
        scripts =
          scripts
          ++ lib.optional enableNetworking "lib/qubes/init/network-uplink-wait.sh"
          ++ lib.optional enableNetworking "lib/qubes/setup-ip";
        interpreter = "none";
        fake.external =
          # guarded by check for /sys/fs/selinux
          ["restorecon" "chcon"]
          ++ lib.optional (!enableNetworking) "ip";
        fix = {
          "/bin/bash" = true;
          "/usr/bin/qubes-vmexec" = true;
          "/usr/bin/qubesdb-read" = true;
          "/usr/lib/qubes/init/setup-rw.sh" = true;
          "/usr/lib/qubes/init/setup-rwdev.sh" = true;
          "/usr/lib/qubes/qubes-setup-dnat-to-ns" = true;
          "/usr/lib/qubes/qvm_nautilus_bookmark.sh" = true;
          "/usr/lib/qubes/resize-rootfs" = true;
          "/usr/lib/qubes/update-proxy-configs" = true;
          "/lib/systemd/systemd-sysctl" = true;
          "/sbin/ip" = true;
          umount = true;
          mount = true;
        };
        inputs =
          [
            "bin"
            "lib/qubes"
            "lib/qubes/init"
            "${qubes-core-qrexec}/lib/qubes"
            "${systemd}/lib/systemd"
            bash
            coreutils
            diffutils
            e2fsprogs
            findutils
            gawk
            getent
            gnugrep
            gnused
            kmod
            lvm2
            mount
            nettools
            networkmanager
            parted
            procps
            psmisc
            qubes-core-qrexec
            qubes-core-qubesdb
            stdenv.cc.libc
            systemd
            umount
            util-linux
          ]
          ++ lib.optional enableNetworking iproute2;
        keep = {
          source = ["$file_name"];
          "$rc" = true;
          # mount-dirs.sh runs `if $mount_home` and `if $mount_usr_local`, variables that
          # are only ever `true` or `false`, which resholve cannot see.
          "$mount_home" = true;
          "$mount_usr_local" = true;
          "/rw/config/qubes_ip_change_hook" = enableNetworking;
          "/rw/config/qubes-ip-change-hook" = enableNetworking;
          "/run/wrappers/bin/qfile-unpacker" = true;
        };
        execer =
          [
            "cannot:${e2fsprogs}/bin/fsck.ext4"
            "cannot:${e2fsprogs}/bin/mkfs.ext4"
            "cannot:${kmod}/bin/modprobe"
            "cannot:${lib.getBin lvm2}/bin/dmsetup"
            "cannot:${networkmanager}/bin/nmcli"
            "cannot:${systemd}/bin/systemctl"
            "cannot:${systemd}/bin/udevadm"
            "cannot:bin/qubes-vmexec"
            "cannot:lib/qubes/qfile-unpacker"
          ]
          ++ lib.optional enableNetworking "cannot:${iproute2}/bin/ip";
      };
    };

    pythonPath = with python3Packages; [dbus-python pygobject3 pyxdg qubes-core-qubesdb];

    dontWrapGApps = true;

    preFixup =
      ''
        makeWrapperArgs+=("''${gappsWrapperArgs[@]}")

        agentPythonPath="${lib.concatMapStringsSep ":" (p: "${p}/${python3.sitePackages}") pythonPath}:$out/${python3.sitePackages}"
        wrapProgram "$out/etc/qubes-rpc/qubes.StartApp" --prefix PYTHONPATH : "$agentPythonPath"
      ''
      # Imports dbus and qubesdb, and lives outside bin, where wrapPythonPrograms looks.
      + lib.optionalString enableNetworking ''
        wrapProgram "$out/lib/qubes/qubes-setup-dnat-to-ns" --prefix PYTHONPATH : "$agentPythonPath"
      '';

    # wrapPythonPrograms leaves its site list empty in this derivation, cause unknown, so
    # the programs in bin could not import qubesagent. Filled in here rather than exported
    # as PYTHONPATH, which qubes-vmexec would pass on to every program it runs.
    postFixup = ''
      wrapPythonPrograms

      IFS=: read -ra siteDirs <<< "$agentPythonPath"
      sites=$(printf "'%s'," "''${siteDirs[@]}")
      for wrapped in "$out"/bin/.*-wrapped; do
        substituteInPlace "$wrapped" --replace-fail \
          "site.addsitedir(p, k), [], " "site.addsitedir(p, k), [$sites], "
      done
    '';

    meta = with lib; {
      description = "The Qubes core files for installation inside a Qubes VM";
      homepage = "https://qubes-os.org";
      license = licenses.gpl2Plus;
      maintainers = [];
      platforms = platforms.linux;
    };
  }
