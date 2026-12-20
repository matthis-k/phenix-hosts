{
  imports = [ ./common.nix ];

  boot = {
    # The amdgpu custom brightness curve overflows the 16-bit PWM above 97%,
    # wrapping the panel to near-zero brightness. Use the linear curve until
    # the kernel clamps the converted brightness.
    kernelParams = [ "amdgpu.dcdebugmask=0x40000" ];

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

    resumeDevice = "/dev/system/swap";
  };
}
