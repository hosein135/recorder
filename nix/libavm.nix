{
  lib,
  stdenv,
  fetchurl,
  cmake,
  ninja,
  nasm,
  perl,
  pkg-config,
}:

stdenv.mkDerivation rec {
  pname = "libavm";
  version = "1.0.0";

  src = fetchurl {
    url = "https://github.com/AOMediaCodec/avm/archive/refs/tags/v${version}.tar.gz";
    hash = "sha256-Bz/A+SoDapewBnthc+Y2fxzzSeD82fy2pkG21XIFkaw=";
  };

  sourceRoot = "avm-${version}";

  nativeBuildInputs = [
    cmake
    ninja
    nasm
    perl
    pkg-config
  ];

  # Skip TFLite / ML experiments so the build stays offline and linkable.
  cmakeFlags = [
    "-GNinja"
    "-DCMAKE_BUILD_TYPE=Release"
    "-DBUILD_SHARED_LIBS=ON"
    "-DENABLE_TESTS=0"
    "-DENABLE_TESTDATA=0"
    "-DCONFIG_ML_PART_SPLIT=0"
    "-DCONFIG_DIP_EXT_PRUNING=0"
  ];

  # AVM installs headers under include/avm and libavm.so + avm.pc.
  postInstall = ''
    if [ ! -f "$out/lib/pkgconfig/avm.pc" ]; then
      mkdir -p "$out/lib/pkgconfig"
      cat > "$out/lib/pkgconfig/avm.pc" <<EOF
prefix=$out
exec_prefix=\''${prefix}
libdir=\''${prefix}/lib
includedir=\''${prefix}/include

Name: avm
Description: AOMedia Video Model (AV2 reference)
Version: ${version}
Libs: -L\''${libdir} -lavm
Cflags: -I\''${includedir}
EOF
    fi
  '';

  meta = with lib; {
    description = "AOMedia Video Model (AV2) reference library";
    homepage = "https://github.com/AOMediaCodec/avm";
    license = licenses.bsd3;
    platforms = platforms.linux;
  };
}
