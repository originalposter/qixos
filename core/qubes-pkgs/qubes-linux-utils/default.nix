# Copyright (c) 2024 eV Quirk
# Copyright (C) 2026 op (op@qixos.org)
# Derived from https://github.com/evq/qubes-nixos-template (MIT)
# SPDX-License-Identifier: GPL-2.0-or-later
{
  lib,
  stdenv,
  fetchFromGitHub,
  resholve,
  coreutils,
  gnugrep,
  icu,
  lsb-release,
  kmod,
  graphicsmagick,
  pkg-config,
  python3Packages,
  qubes-core-vchan-xen,
  qubes-core-qubesdb,
  xen,
}: let
  version = "4.3.19";
  name = "qubes-linux-utils";
  resholved = resholve.mkDerivation rec {
    inherit version;
    pname = "${name}-resholved";

    src = fetchFromGitHub {
      owner = "QubesOS";
      repo = name;
      rev = "v${version}";
      hash = "sha256-GWo/AxETIDBsDMvn18zhz44cBLj6Xrdn/rdLnsTT+u8=";
    };

    nativeBuildInputs =
      [
        icu
        pkg-config
        qubes-core-vchan-xen
        xen
      ]
      ++ (with python3Packages; [
        distutils
        setuptools
      ]);

    buildInputs =
      [
        graphicsmagick
        icu
      ]
      ++ (with python3Packages; [
        pycairo
        pillow
        numpy
      ]);

    postPatch = ''
      substituteInPlace qmemman/Makefile --replace '_XENSTORE_H=$(shell ls /usr/include/xenstore.h)' '_XENSTORE_H=1'
    '';

    buildPhase = ''
      make all
    '';

    # qmemman installs meminfo-writer under BINDIR, and anything left under $out/usr is
    # deleted below, so BINDIR has to be given here.
    installPhase = ''
      make install \
          PYTHON_PREFIX_ARG="--prefix ." \
          DESTDIR="$out" \
          LIBDIR=/lib \
          SYSLIBDIR=/lib \
          BINDIR=/bin \
          SCRIPTSDIR=/lib/qubes \
          INCLUDEDIR=/include


      mv "$out/usr/lib/systemd" "$out/lib/systemd"

      rm -rf "$out/usr"
    '';

    solutions = {
      default = {
        scripts = [
          "lib/qubes/udev-usb-add-change"
          "lib/qubes/udev-usb-remove"
        ];
        interpreter = "none";
        fix = {
          "/sbin/modprobe" = true;
        };
        inputs = [
          coreutils
          gnugrep
          kmod
          qubes-core-qubesdb
        ];
        execer = [
          "cannot:${kmod}/bin/modprobe"
        ];
      };
    };

    meta = with lib; {
      description = "Common Linux files for Qubes VM.";
      homepage = "https://qubes-os.org";
      license = licenses.gpl2Plus;
      maintainers = [];
      platforms = platforms.linux;
    };
  };
in
  # FIXME stupid hack, can't figure out how to do these fixups otherwise
  lib.extendDerivation true {} (stdenv.mkDerivation {
    src = resholved;
    inherit version;
    pname = name;

    dontConfigure = true;
    dontBuild = true;

    installPhase = ''
      cp -R $src $out
      substituteInPlace "$out/lib/udev/rules.d/99-qubes-usb.rules" --replace '/usr/lib/qubes/' "${resholved}/lib/qubes/"
      substituteInPlace "$out/lib/udev/rules.d/99-qubes-block.rules" --replace '/usr/lib/qubes/' "${resholved}/lib/qubes/"
    '';
  })
