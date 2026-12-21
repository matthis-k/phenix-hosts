{
  imports = [ ./common.nix ];

  boot = {
    loader = {
      efi.canTouchEfiVariables = true;
      grub = {
        enable = true;
        efiSupport = true;
        device = "nodev";
        useOSProber = true;
        default = "saved";
      };
    };

  };

  # zram is preferred; the disk swapfile is a fallback for large builds.
  swapDevices = [
    {
      device = "/swapfile";
      size = 16384;
      priority = 10;
    }
  ];

  zramSwap = {
    enable = true;
    algorithm = "zstd";
    memoryPercent = 25;
    priority = 100;
  };
}
