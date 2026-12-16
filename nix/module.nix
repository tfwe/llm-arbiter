{ self }:
{ config, lib, pkgs, ... }:

let
  cfg = config.services.llm-arbiter;
  defaultPkg = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
in
{
  options.services.llm-arbiter = {
    enable = lib.mkEnableOption "GPU-aware OpenAI arbiter gateway with Wake-on-LAN and cloud failover";

    package = lib.mkOption {
      type = lib.types.package;
      default = defaultPkg;
      description = "The llm-arbiter package to run.";
    };

    user = lib.mkOption {
      type = lib.types.str;
      default = "llm-arbiter";
      description = "Dedicated unprivileged system user (never carlo).";
    };

    group = lib.mkOption {
      type = lib.types.str;
      default = "llm-arbiter";
      description = "Dedicated primary system group for llm-arbiter.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8081;
      description = "HTTP listen port for llm-arbiter.";
    };

    role = lib.mkOption {
      type = lib.types.enum [ "gateway" "worker" ];
      default = "gateway";
      description = "Runtime role: always-on Pi gateway (WoL + cloud) or PC GPU worker.";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/llm-arbiter";
      description = "Mutable state directory for persisted WoL ownership state.";
    };

    environmentFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "SOPS-rendered EnvironmentFile supplying bind hosts, worker URL, MAC, and API keys.";
    };

    configFile = lib.mkOption {
      type = lib.types.path;
      default = "${cfg.package}/share/llm-arbiter/arbiter.toml";
      description = "Declarative arbiter.toml policy file.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.user != "carlo";
        message = "services.llm-arbiter.user must be a dedicated system account, never carlo (ADR D-42).";
      }
    ];

    users.groups.${cfg.group} = { };
    users.users.${cfg.user} = {
      isSystemUser = true;
      group = cfg.group;
      home = cfg.stateDir;
      createHome = false;
      description = "Unprivileged llm-arbiter service user";
    };

    systemd.tmpfiles.rules = [
      "d ${cfg.stateDir} 0750 ${cfg.user} ${cfg.group} -"
    ];

    systemd.services.llm-arbiter = {
      description = "Declarative GPU-Aware LLM Arbiter (${cfg.role})";
      after = [ "network-online.target" "tailscaled.service" ];
      wants = [ "network-online.target" "tailscaled.service" ];
      wantedBy = [ "multi-user.target" ];
      onFailure = [ "watchdog-alert@%n.service" ];
      serviceConfig = {
        Type = "simple";
        User = cfg.user;
        Group = cfg.group;
        WorkingDirectory = cfg.stateDir;
        ReadWritePaths = [ cfg.stateDir ];
        Environment = [
          "ARBITER_ROLE=${cfg.role}"
          "ARBITER_BIND_PORT=${toString cfg.port}"
          "ARBITER_CONFIG_TOML=${cfg.configFile}"
          "ARBITER_STATE_FILE=${cfg.stateDir}/state.json"
        ];
        EnvironmentFile = lib.optional (cfg.environmentFile != null) cfg.environmentFile;
        ExecStart = "${cfg.package}/bin/llm-arbiter";
        Restart = "always";
        RestartSec = 5;
        StandardOutput = "journal";
        StandardError = "journal";

        # ADR D-42 / D-45 / D-49 / D-54 sandbox parity baseline
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        PrivateDevices = true;
        NoNewPrivileges = true;
        UMask = "0027";
        CapabilityBoundingSet = "";
        AmbientCapabilities = "";
        RestrictNamespaces = true;
        RestrictRealtime = true;
        ProtectKernelLogs = true;
        ProtectClock = true;
        ProtectHostname = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        LockPersonality = true;
        RestrictSUIDSGID = true;
        SystemCallArchitectures = "native";
        RestrictAddressFamilies = [ "AF_UNIX" "AF_INET" "AF_INET6" ];
      };
    };
  };
}
