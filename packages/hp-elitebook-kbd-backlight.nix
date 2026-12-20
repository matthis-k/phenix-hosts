{
  lib,
  stdenv,
  kernel,
}:
stdenv.mkDerivation {
  pname = "hp-elitebook-kbd-backlight";
  version = "0.1.0";

  src = ./hp-elitebook-kbd-backlight.c;
  dontUnpack = true;

  nativeBuildInputs = kernel.moduleBuildDependencies;

  buildPhase = ''
    runHook preBuild
    cp "$src" hp-elitebook-kbd-backlight.c
    printf 'obj-m += hp-elitebook-kbd-backlight.o\n' > Makefile
    make -C ${kernel.dev}/lib/modules/${kernel.modDirVersion}/build M="$PWD" modules
    runHook postBuild
  '';

  installPhase = ''
    runHook preInstall
    install -Dm644 hp-elitebook-kbd-backlight.ko \
      "$out/lib/modules/${kernel.modDirVersion}/extra/hp-elitebook-kbd-backlight.ko"
    runHook postInstall
  '';

  meta = {
    description = "LED class driver for the HP EliteBook 845 G9 keyboard backlight";
    license = lib.licenses.gpl2Only;
  };
}
