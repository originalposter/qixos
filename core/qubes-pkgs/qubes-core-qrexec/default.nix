# Copyright (c) 2024 eV Quirk
# Copyright (C) 2026 op (op@qixos.org)
# Derived from https://github.com/evq/qubes-nixos-template (MIT)
# SPDX-License-Identifier: GPL-2.0-or-later
{
  lib,
  stdenv,
  fetchFromGitHub,
  bash,
  glibc,
  lsb-release,
  pam,
  pandoc,
  pkg-config,
  python3,
  python3Packages,
  qubes-core-vchan-xen,
}:
stdenv.mkDerivation rec {
  pname = "qubes-core-qrexec";
  version = "4.3.15";

  src = fetchFromGitHub {
    owner = "QubesOS";
    repo = pname;
    rev = "v${version}";
    hash = "sha256-DrgJFtPb1YHieDffs3RD24hjxcX347eZlaZNO/3/MXk=";
  };

  nativeBuildInputs = [
    bash
    pkg-config
    python3Packages.distutils
    python3Packages.setuptools
    lsb-release
    pandoc
  ];

  buildInputs = [
    glibc
    qubes-core-vchan-xen
    python3
    pam
  ];

  buildPhase = ''
    make all-base
    make all-vm
  '';

  # FIXME
  # - need to rewrite lib/qubes-qrexec-policy-agent autostart ( `exec qrexec-policy-agent "$@"` )
  # - need to add qubes-qrexec-agent.service service
  # - need to rewrite /etc/qubes-rpc in a few places

  installPhase = ''
    make install-base DESTDIR=$out PREFIX=/ PYTHON_PREFIX_ARG="--prefix ." LIBDIR="/lib" SYSLIBDIR="/lib"
    make install-vm DESTDIR=$out PREFIX=/ PYTHON_PREFIX_ARG="--prefix ." LIBDIR="/lib" SYSLIBDIR="/lib"

    mv $out/usr/bin $out/bin
    mv $out/usr/include $out/include
    mv $out/usr/lib/qubes $out/lib/qubes
    mv $out/usr/share $out/share

    substituteInPlace "$out/etc/xdg/autostart/qrexec-policy-agent.desktop" --replace '/usr/lib/qubes/qrexec-policy-agent-autostart' "$out/lib/qubes/qrexec-policy-agent-autostart"

    # Nothing runs it: libqrexec execs a service itself (exec_qubes_rpc2), and its
    # /usr paths are wrong here anyway.
    rm "$out/lib/qubes/qubes-rpc-multiplexer"

    rm -rf $out/usr
  '';

  meta = with lib; {
    description = "The Qubes qrexec files (qube side)";
    homepage = "https://qubes-os.org";
    license = licenses.gpl2Plus;
    maintainers = [];
    platforms = platforms.linux;
  };
}
