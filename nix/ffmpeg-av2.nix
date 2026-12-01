{
  lib,
  stdenv,
  fetchurl,
  pkg-config,
  yasm,
  nasm,
  libavm,
  fdk_aac,
  SDL2,
  xorg,
  libpulseaudio,
  zlib,
  bzip2,
  xz,
}:

# FFmpeg fork with libavm-av2 (AV2) plus Fraunhofer xHE-AAC encode/decode.
# Used by the recorder for both encode and ffplay playback.
stdenv.mkDerivation rec {
  pname = "ffmpeg-av2";
  version = "av2-3fce2c6";

  src = fetchurl {
    url = "https://github.com/xygnal/FFmpeg-av2/archive/3fce2c6a394d76dee7edb73bbda6e0cdc3664316.tar.gz";
    hash = "sha256-mexQthZOD49xlqsnwYIVLeJl0bkDL+z/zmvYWdOkrJ0=";
  };

  sourceRoot = "FFmpeg-av2-3fce2c6a394d76dee7edb73bbda6e0cdc3664316";

  nativeBuildInputs = [
    pkg-config
    yasm
    nasm
  ];

  buildInputs = [
    libavm
    fdk_aac
    SDL2
    xorg.libX11
    xorg.libxcb
    xorg.libXext
    xorg.libXv
    libpulseaudio
    zlib
    bzip2
    xz
  ];

  configurePlatforms = [ ];
  configureFlags = [
    "--disable-static"
    "--enable-shared"
    "--enable-pic"
    "--enable-gpl"
    "--enable-version3"
    "--enable-nonfree"
    "--enable-libavm"
    "--enable-libfdk-aac"
    "--enable-libfdk-xhe-aac"
    "--enable-ffplay"
    "--enable-ffprobe"
    "--enable-avfilter"
    "--enable-libxcb"
    "--enable-libxcb-shm"
    "--enable-libxcb-xfixes"
    "--enable-libxcb-shape"
    "--enable-xlib"
    "--enable-sdl2"
    "--disable-doc"
    "--disable-htmlpages"
    "--disable-manpages"
    "--disable-podpages"
    "--disable-txtpages"
  ];

  enableParallelBuilding = true;

  meta = with lib; {
    description = "FFmpeg with AV2 (libavm-av2) and xHE-AAC (libfdk_xhe_aac)";
    homepage = "https://github.com/xygnal/FFmpeg-av2";
    license = with licenses; [
      gpl3Plus
      unfreeRedistributable
    ];
    platforms = platforms.linux;
    mainProgram = "ffmpeg";
  };
}
