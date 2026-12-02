{
  description = "Window recorder — AV2 video (libavm-av2) + xHE-AAC audio (libfdk_xhe_aac)";

  nixConfig = {
    extra-experimental-features = "nix-command flakes";
  };

  # Package versions are pinned in ./.tack (tack). This flake has no inputs of
  # its own, so `nix flake update` cannot move nixpkgs.
  outputs =
    { self, ... }@args:
    let
      inputs = (import ./.tack) {
        overrides = args.tackOverrides or { };
      };
      inherit (inputs) nixpkgs;

      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];

      eachSystem =
        f:
        nixpkgs.lib.genAttrs systems (
          system:
          f {
            inherit system;
            pkgs = import nixpkgs {
              inherit system;
              # fdk-aac / ffmpeg-av2 are Fraunhofer + GPL/nonfree combo.
              config.allowUnfree = true;
            };
          }
        );

      recorderPackages =
        pkgs:
        let
          libavm = pkgs.callPackage ./nix/libavm.nix { };
          fdk_aac = pkgs.callPackage ./nix/fdk-aac.nix { };
          ffmpegAv2 = pkgs.callPackage ./nix/ffmpeg-av2.nix {
            inherit libavm;
            fdk_aac = fdk_aac;
          };
        in
        {
          inherit libavm fdk_aac;
          ffmpeg-av2 = ffmpegAv2;
        };

      # The GUI, capture and audio code import numpy, soundcard (which needs
      # cffi) and tkinter. Pinning them here means run.sh never calls pip.
      recorderPython =
        pkgs:
        pkgs.python3Full.withPackages (ps: [
          ps.numpy
          ps.cffi
          ps.soundcard
        ]);

      # Tk + SoundCard + scripts/x11.py load these through the dynamic linker
      # (and ctypes), so they must be on LD_LIBRARY_PATH inside the shell/apps.
      runtimeLibs =
        pkgs:
        let
          rp = recorderPackages pkgs;
        in
        with pkgs;
        [
          libpulseaudio
          xorg.libX11
          xorg.libXext
          xorg.libXrender
          xorg.libXft
          xorg.libXi
          xorg.libXrandr
          xorg.libXfixes
          xorg.libxcb
          xorg.libXcursor
          libGL
          fontconfig
          freetype
          zlib
          SDL2
          rp.libavm
          rp.fdk_aac
        ];

      withFfmpegEnv =
        pkgs: body:
        let
          rp = recorderPackages pkgs;
          ld = pkgs.lib.makeLibraryPath (runtimeLibs pkgs);
        in
        ''
          set -eu
          export FFMPEG="${rp.ffmpeg-av2}/bin/ffmpeg"
          export RECORDER_FFPLAY="${rp.ffmpeg-av2}/bin/ffplay"
          export RECORDER_FILE_MANAGER="${pkgs.pcmanfm}/bin/pcmanfm"
          export PATH="${rp.ffmpeg-av2}/bin:${pkgs.pcmanfm}/bin:$PATH"
          export LD_LIBRARY_PATH="${ld}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
          ${body}
        '';

      recorderScript =
        pkgs:
        let
          python = recorderPython pkgs;
        in
        pkgs.writeShellScript "recorder" (
          withFfmpegEnv pkgs ''
            if [ "$#" -eq 0 ]; then
              set -- "$PWD/scripts/gui.py"
            fi
            exec ${python}/bin/python3 "$@"
          ''
        );

      filesScript =
        pkgs:
        pkgs.writeShellScript "recorder-files" ''
          set -eu
          dir="''${1:-$PWD/recordings}"
          mkdir -p "$dir"
          exec ${pkgs.pcmanfm}/bin/pcmanfm "$dir"
        '';

      playerScript =
        pkgs:
        let
          rp = recorderPackages pkgs;
        in
        pkgs.writeShellScript "recorder-player" (
          withFfmpegEnv pkgs ''
            if [ "$#" -eq 0 ]; then
              echo "usage: recorder-player FILE..." >&2
              exit 2
            fi
            exec "${rp.ffmpeg-av2}/bin/ffplay" -autoexit "$@"
          ''
        );
    in
    {
      devShells = eachSystem (
        { pkgs, ... }:
        let
          rp = recorderPackages pkgs;
        in
        {
          default = pkgs.mkShell {
            packages = [
              (recorderPython pkgs)
              rp.ffmpeg-av2
              pkgs.pcmanfm
              pkgs.xdg-utils
              pkgs.pciutils
              pkgs.pulseaudio # pactl: host Pulse/PipeWire diagnostics
              pkgs.xorg.xauth
              pkgs.xorg.xset
            ];
            env = {
              PYTHONPATH = "scripts";
              FFMPEG = "${rp.ffmpeg-av2}/bin/ffmpeg";
              LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath (runtimeLibs pkgs);
            };
            shellHook = ''
              export FFMPEG="${rp.ffmpeg-av2}/bin/ffmpeg"
              export RECORDER_FFPLAY="${rp.ffmpeg-av2}/bin/ffplay"
              export RECORDER_FILE_MANAGER="${pkgs.pcmanfm}/bin/pcmanfm"
              export PATH="${rp.ffmpeg-av2}/bin:${pkgs.pcmanfm}/bin:$PATH"
              if [ -z "''${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$(id -u)" ]; then
                export XDG_RUNTIME_DIR="/run/user/$(id -u)"
              fi
              if [ -z "''${PULSE_SERVER:-}" ] && [ -n "''${XDG_RUNTIME_DIR:-}" ] \
                  && [ -S "''${XDG_RUNTIME_DIR}/pulse/native" ]; then
                export PULSE_SERVER="unix:''${XDG_RUNTIME_DIR}/pulse/native"
              fi
              echo "recorder shell ready."
              echo "  python: $(python3 --version 2>&1)"
              echo "  FFMPEG=$FFMPEG"
              echo "  DISPLAY=''${DISPLAY:-unset}"
              echo "  XDG_RUNTIME_DIR=''${XDG_RUNTIME_DIR:-unset}"
              echo "  PULSE_SERVER=''${PULSE_SERVER:-unset}"
              echo "  player=$RECORDER_FFPLAY"
              echo "  files=$RECORDER_FILE_MANAGER"
              echo ""
              echo "Playback: ./run.sh --play recordings/<file>"
              echo "Folders : ./run.sh --files"
              echo ""
            '';
          };
        }
      );

      apps = eachSystem (
        { pkgs, ... }:
        {
          default = {
            type = "app";
            program = "${recorderScript pkgs}";
          };
          check = {
            type = "app";
            program = toString (
              pkgs.writeShellScript "recorder-check" (
                withFfmpegEnv pkgs ''
                  exec ${recorderPython pkgs}/bin/python3 "$PWD/scripts/hw_detect.py" "$@"
                ''
              )
            );
          };
          player = {
            type = "app";
            program = "${playerScript pkgs}";
          };
          files = {
            type = "app";
            program = "${filesScript pkgs}";
          };
        }
      );

      packages = eachSystem (
        { pkgs, ... }:
        let
          rp = recorderPackages pkgs;
        in
        {
          default = pkgs.writeShellApplication {
            name = "recorder";
            runtimeInputs = [
              (recorderPython pkgs)
              rp.ffmpeg-av2
            ];
            text = ''
              export FFMPEG="${rp.ffmpeg-av2}/bin/ffmpeg"
              export LD_LIBRARY_PATH="${pkgs.lib.makeLibraryPath (runtimeLibs pkgs)}''${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
              exec python3 "$PWD/scripts/gui.py" "$@"
            '';
          };
          ffmpeg-av2 = rp.ffmpeg-av2;
          libavm = rp.libavm;
          fdk-aac = rp.fdk_aac;
        }
      );
    };
}
