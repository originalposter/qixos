{
  lib,
  git,
  nixos-rebuild,
  util-linux,
  nix,
  python3Packages,
  qubes-core-admin-client ? null
}:
let
  # One builder for both variants rather than an overrideAttrs of one by the other.
  # buildPythonPackage rewrites `checkPhase` into `installCheckPhase` from the attrs it is
  # given, which happens before any override, so a checkPhase added by overrideAttrs is
  # carried on the derivation and never run.
  mkQixosRebuild = {
    extraDeps ? [ ],
    extraCheckInputs ? [ ],
    extraChecks ? "",
  }: python3Packages.buildPythonPackage {
    # Both variants are the same distribution, so this has to stay the `name` from
    # pyproject.toml. Nixpkgs looks the installed metadata up by pname, and a mismatch
    # fails the build with PackageNotFoundError rather than with anything naming pname.
    pname = "qixos-rebuild";
    version = "0.3.0";
    src = ./.;
    propagatedBuildInputs = [ python3Packages.pydantic ] ++ extraDeps;
    pyproject = true;
    build-system = [ python3Packages.hatchling ];
    nativeCheckInputs = [ python3Packages.flake8 ] ++ extraCheckInputs;
    checkPhase = ''
      flake8 --ignore E501,W503 src/ tests/
      ${extraChecks}
    '';
    # git for all of them: qixos-rebuild finds a localFlake by its git root, qixos-switch
    # makes a local repo into a git repo for nix, and nix itself runs git for every git
    # input the other two lock or build. util-linux for the unshare qixos-switch runs
    # root's locks under.
    postFixup = ''
      for prog in $out/bin/*; do
        wrapProgram "$prog" --prefix PATH : ${lib.makeBinPath [ nixos-rebuild git util-linux ]}
      done
    '';
  };
in
{
  # Basic build that only builds the qixos.Switch script
  qixosSwitch = mkQixosRebuild { };

  # Same code-base and build system as qixos.Switch but needs admin dependency for qixos-rebuild.
  # The pytest suite runs here rather than in the switch build because it covers admin-side
  # code: switch.py imports qubesadmin at module level, which only this variant has.
  qixosRebuild = mkQixosRebuild {
    extraDeps = [ qubes-core-admin-client ];
    # git, since a localFlake's tree is found by its git root, as on the admin.
    # nix, because some tests run real nix. They need no store outside their tmp_path.
    extraCheckInputs = [ python3Packages.pytest git nix ];
    extraChecks = "PYTHONPATH=$PWD/src:$PYTHONPATH pytest tests/";
  };
}
