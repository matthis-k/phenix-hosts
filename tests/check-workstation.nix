cfg:
let
  dm = cfg.services.displayManager;
  settings = cfg.services.greetd.settings;
  laptop = cfg.networking.hostName == "matthisk-laptop-phenix";
in
assert dm.phenix.enable && cfg.services.greetd.enable && !dm.sddm.enable;
assert dm.defaultSession == "hyprland-uwsm";
assert dm.autoLogin.enable == laptop;
assert (settings ? initial_session) == laptop;
assert !laptop || settings.initial_session.user == cfg.phenix.user.name;
assert settings.default_session.user == "greeter";
assert !laptop || settings.initial_session.command != settings.default_session.command;
assert cfg.programs.phenix-lock.enable && cfg.services.hypridle.enable;
assert !cfg.security.pam.services.greetd.allowNullPassword;
assert !cfg.security.pam.services.phenix-lock.allowNullPassword;
assert cfg.services.xserver.xkb.layout == "de";
assert
  cfg.systemd.services.greetd.environment.XKB_DEFAULT_LAYOUT == cfg.services.xserver.xkb.layout;
cfg.system.build.toplevel.drvPath
