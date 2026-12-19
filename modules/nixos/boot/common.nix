{
  boot = {
    initrd.systemd.enable = true;
    plymouth.enable = true;

    # Keep errors visible and journaled; suppress routine boot chatter.
    consoleLogLevel = 4;
    kernelParams = [
      "quiet"
      "rd.systemd.show_status=auto"
      "systemd.show_status=auto"
      "rd.udev.log_level=3"
      "udev.log_level=3"
      "amdgpu.dcdebugmask=0x40000"
    ];
  };
}
