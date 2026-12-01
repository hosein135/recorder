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

  # Relative install dirs only. Absolute CMAKE_INSTALL_*DIR values make AVM
  # write $out/$out/... and break avm.pc with "${prefix}//nix/store/...".
  # See https://github.com/NixOS/nixpkgs/issues/144170
  cmakeFlags = [
    "-GNinja"
    "-DCMAKE_BUILD_TYPE=Release"
    "-DBUILD_SHARED_LIBS=ON"
    "-DENABLE_TESTS=0"
    "-DENABLE_TESTDATA=0"
    "-DCONFIG_ML_PART_SPLIT=0"
    "-DCONFIG_DIP_EXT_PRUNING=0"
    "-DCMAKE_INSTALL_BINDIR=bin"
    "-DCMAKE_INSTALL_LIBDIR=lib"
    "-DCMAKE_INSTALL_INCLUDEDIR=include"
  ];

  # Nix's cmake hook can still bake absolute dirs into CMakeCache.txt; force
  # relative values before the build so install() does not prefix $out twice.
  postConfigure = ''
    for cache in CMakeCache.txt */CMakeCache.txt; do
      [ -f "$cache" ] || continue
      sed -i \
        -e 's|^CMAKE_INSTALL_BINDIR:PATH=.*|CMAKE_INSTALL_BINDIR:PATH=bin|' \
        -e 's|^CMAKE_INSTALL_LIBDIR:PATH=.*|CMAKE_INSTALL_LIBDIR:PATH=lib|' \
        -e 's|^CMAKE_INSTALL_INCLUDEDIR:PATH=.*|CMAKE_INSTALL_INCLUDEDIR:PATH=include|' \
        -e 's|^CMAKE_INSTALL_FULL_BINDIR:PATH=.*|CMAKE_INSTALL_FULL_BINDIR:PATH='"''${out}"'/bin|' \
        -e 's|^CMAKE_INSTALL_FULL_LIBDIR:PATH=.*|CMAKE_INSTALL_FULL_LIBDIR:PATH='"''${out}"'/lib|' \
        -e 's|^CMAKE_INSTALL_FULL_INCLUDEDIR:PATH=.*|CMAKE_INSTALL_FULL_INCLUDEDIR:PATH='"''${out}"'/include|' \
        "$cache"
    done
  '';

  # If install still nested under $out/nix/store, lift it. Always rewrite
  # avm.pc with relative ${prefix} paths before validatePkgConfig runs.
  postInstall = ''
    if [ -d "$out/nix/store" ]; then
      nested="$(find "$out/nix/store" -mindepth 1 -maxdepth 1 -type d | head -n1)"
      if [ -n "$nested" ]; then
        cp -a "$nested"/. "$out"/
      fi
      rm -rf "$out/nix"
    fi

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

    test -e "$out/lib/libavm.so" || test -e "$out/lib/libavm.a"
    test -d "$out/include"
  '';

  meta = with lib; {
    description = "AOMedia Video Model (AV2) reference library";
    homepage = "https://github.com/AOMediaCodec/avm";
    license = licenses.bsd3;
    platforms = platforms.linux;
  };
}
