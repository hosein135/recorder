{
  lib,
  stdenv,
  fetchurl,
  autoreconfHook,
}:

# fdk-aac 3.0 ships both libfdk-aac (decode, including xHE-AAC) and
# libfdk-xhe-aac (encode). nixpkgs still pins 2.0.3 without the encoder lib.
stdenv.mkDerivation rec {
  pname = "fdk-aac";
  version = "3.0.0";

  src = fetchurl {
    url = "https://github.com/mstorsjo/fdk-aac/archive/refs/tags/v${version}.tar.gz";
    hash = "sha256-hTjqjw+ZFeRgwQahPhhmqeE8fuSMG2fQss97ToFZvRo=";
  };

  sourceRoot = "fdk-aac-${version}";

  nativeBuildInputs = [ autoreconfHook ];

  outputs = [
    "out"
    "dev"
  ];

  enableParallelBuilding = true;

  meta = with lib; {
    description = "Fraunhofer FDK AAC + xHE-AAC libraries";
    homepage = "https://github.com/mstorsjo/fdk-aac";
    license = licenses.fraunhofer-fdk;
    platforms = platforms.linux;
  };
}
