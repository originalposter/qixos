{ qixosCore }:
let
  coreQixosModules = [
    qixosCore.nixosModules.qubesModules
    qixosCore.nixosProfiles.basicQube
    { nixpkgs.overlays = [ qixosCore.overlays.base ]; }
    ({ config, lib, pkgs, ... }:
    let
      # NOTE: qrexec endpoints belong in `services.qubes.qrexec.packages`, as packages
      # shipping `etc/qubes-rpc/<service>`. Those are merged into /etc/qubes-rpc, along
      # with any `etc/qubes/rpc-config/<service>` beside them into /etc/qubes/rpc-config.
      #
      # The below script is the script ran on all template VMs when `qixos-rebuild` pings them to switch
      # to a new flake. The qrexec call ought to be made to root (this is controlled in dom0 policy).
      #
      # qixos.LockFlakes is the disposable's side of `qixos-rebuild relock`. On every nube,
      # since a call reaches a disposable before its own switch has run, and nothing
      # reaches it without a dom0 line.
      qixosSwitchPackage = pkgs.runCommand "qixos-switch-package" {} ''
        mkdir -p $out/etc/qubes-rpc
        ln -s ${pkgs.qixos-switch}/bin/qixos-switch $out/etc/qubes-rpc/qixos.Switch
        ln -s ${pkgs.qixos-switch}/bin/qixos-lock-flakes $out/etc/qubes-rpc/qixos.LockFlakes
      '';
    in
    {
      # This qrexec endpoint is called by qixos-rebuild when switching
      # all of the templates.
      services.qubes.qrexec.packages = [ qixosSwitchPackage ];
      # qixos.Switch runs `nix flake` and `nix build` on a flake. A nube's own config must
      # not be able to leave them out, or its template's next switch fails.
      nix.settings.experimental-features = [ "nix-command" "flakes" ];

      # I believe this should be set by us? I guess at least if we build the .iso?
      # or where should this value be specified? Should all config flakes define it?
      # Should it be defined in one place by the user and then linked into their config
      # by them? by us?
      # I suppose we could just allow them not to define it. They'll get a warning
      # and we could just tell them how they should do it. (with a basic template module imported
      # by basically all nubes)
      #
      # This value determines the NixOS release from which the default
      # settings for stateful data, like file locations and database versions
      # on your system were taken. It‘s perfectly fine and recommended to leave
      # this value at the release version of the first install of this system.
      # Before changing this value read the documentation for this option
      # (e.g. man configuration.nix or on https://nixos.org/nixos/options.html).
      system.stateVersion = "26.05"; # Did you read the comment?
    })
  ];
in
coreQixosModules
