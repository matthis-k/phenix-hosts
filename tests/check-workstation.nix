role: configurations:
let
  host = (import ../modules/inventory.nix).hosts.${role};
  cfg = configurations.${host.hostName}.config;
  dm = cfg.services.displayManager;
  settings = cfg.services.greetd.settings;
  laptop = host.role == "laptop";
  account = cfg.users.users.${cfg.phenix.user.name};
  hashName = if laptop then "laptop_login_hash" else "desktop_login_hash";
  hashFile = ../secrets + "/${hashName}";
  secret = cfg.sops.secrets.${hashName};
in
assert host.role == role && (laptop || role == "desktop");
assert cfg.phenix.host.role == host.role;
assert cfg.networking.hostName == host.hostName;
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
assert cfg.services.oo7.enable && !cfg.services.gnome.gnome-keyring.enable;
assert !cfg.services.gnome.gcr-ssh-agent.enable;
assert cfg.security.pam.services.login.oo7.enable;
assert account.password == null;
assert cfg.users.mutableUsers == !(builtins.pathExists hashFile);
assert !cfg.services.openssh.settings.PasswordAuthentication;
assert
  if cfg.users.mutableUsers then
    account.hashedPassword == null
    && account.hashedPasswordFile == null
    && !(builtins.hasAttr hashName cfg.sops.secrets)
  else if builtins.pathExists hashFile then
    account.hashedPassword == null
    && account.hashedPasswordFile == "/run/secrets-for-users/${hashName}"
    && secret.neededForUsers
    && secret.mode == "0400"
    && secret.format == "binary"
    && builtins.baseNameOf secret.sopsFile == hashName
  else
    account.hashedPassword == "!"
    && account.hashedPasswordFile == null
    && !(builtins.hasAttr hashName cfg.sops.secrets);
assert cfg.services.xserver.xkb.layout == "de";
assert
  cfg.systemd.services.greetd.environment.XKB_DEFAULT_LAYOUT == cfg.services.xserver.xkb.layout;
assert builtins.elem "amdgpu.dcdebugmask=0x40000" cfg.boot.kernelParams == laptop;
cfg.system.build.toplevel.drvPath
