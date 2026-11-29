# One node of the home LAN's DHCP/DNS service on NixOS (machines/home-lan/README.md). The same `home-lan` tool, lan.toml
# and unit design as the Debian module of bananapi-m4, as NixOS units:
#   home-lan-firewall    nftables table: the Kea control agent (tcp) and VRRP only for the nodes
#   home-lan-dns         dnsmasq, DNS only (only when this node's resolver in lan.toml is "dnsmasq")
#   home-lan-pins        first boot: pins.json from the dnsmasq-dhcp.conf of the home directory, once
#   home-lan-secret      first boot, ONLY on the node named by lan.toml [kea] secret_node and only while
#                        /etc/home-lan/agent.secret does not exist: the control agents' shared password (HTTP basic auth).
#                        (Today that is the banana: it serves first; the odroid is a joining node.) Every other node gets a
#                        copy from `home-lan-cutover sync`/`join` (ssh) and never generates one:
#                        its units wait for the file (ConditionPathExists). Not in sops: Debian nodes (the banana) have
#                        no sops, and it must be one value for all of them.
#   home-lan-kea-dhcp4   Kea DHCPv4, PASSIVE configuration (no interface: it cannot answer a client)
#   home-lan-kea-agent   Kea control agent (lease updates from the answering node arrive here)
#   home-lan-join        pulls the other nodes' leases; the node cannot win the election before
#   home-lan-score       the election's health score (keepalived track file)
#   home-lan-keepalived  the election; the active node opens its DHCP socket (`home-lan role activate`)
# `services.homeLan.dhcp = "kea"` runs all of it; "dnsmasq" runs none of the Kea/election units and leaves DHCP to the
# docker dnsmasq of modules/home-lan.nix (the rollback; never both: that module reads the same option).
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.homeLan;
  lan = builtins.fromTOML (builtins.readFile ../lan.toml);
  me = lan.nodes.${cfg.node};
  kea = lan.kea or { };
  agentPort = toString (kea.agent_port or 8000);

  homeLan = pkgs.runCommand "home-lan" { nativeBuildInputs = [ pkgs.python3 ]; } ''
    install -Dm755 ${../bin/home-lan} $out/bin/home-lan
    patchShebangs $out/bin/home-lan
  '';
  tool = "${homeLan}/bin/home-lan";
  hooks = "${pkgs.kea}/lib/kea/hooks";
  state = "/var/lib/home-lan";
  rendered = "${state}/render";
  agentSecretFile = "/etc/home-lan/agent.secret";
  secretOrigin = (kea.secret_node or "") == cfg.node;
  # the rendered Kea files are 0640 root:kea in a 0750 root:kea directory (pins.json and leases.json stay 0600 root);
  # printf needs %% in a unit: systemd expands a single % as a specifier
  renderTo =
    kind: file:
      "+${pkgs.runtimeShell} -c 'install -d -m 750 -g kea ${rendered} && out=$(${tool} render ${kind}) && printf \"%%s\\n\" \"$out\" | install -m 640 -g kea /dev/stdin ${rendered}/${file}'";

  # Every unit that could take part in serving waits for the data of the restored home (the odroid image never serves
  # from an empty home): cfg.gate is the marker file of modules/cutover-gate.nix.
  gated = lib.optionalAttrs (cfg.gate != null) { ConditionPathExists = cfg.gate; };
  withPins = {
    ConditionPathExists = [
      "${state}/pins.json"
      agentSecretFile
    ]
    ++ lib.optional (cfg.gate != null) cfg.gate;
  };
  withSwitch = {
    ConditionPathExists = [
      "/etc/home-lan/enabled"
      "${state}/pins.json"
      agentSecretFile
    ]
    ++ lib.optional (cfg.gate != null) cfg.gate;
  };
  common = {
    restartTriggers = [ (builtins.readFile ../lan.toml) ];
    environment = {
      HOME_LAN_KEA_USER = "kea";
      KEA_HOOKS_DIR = hooks;
      HOME_LAN_CONFIG = "/etc/home-lan/lan.toml";
    };
    path = [
      pkgs.iproute2
      config.systemd.package
    ];
  };
in
{
  options.services.homeLan = {
    node = lib.mkOption {
      type = lib.types.str;
      description = "This machine's name in machines/home-lan/lan.toml ([nodes.<name>]).";
    };
    dhcp = lib.mkOption {
      type = lib.types.enum [
        "kea"
        "dnsmasq"
      ];
      default = "kea";
      description = ''
        Who answers DHCP clients: "kea" is this node of the elected Kea service, "dnsmasq" is the docker dnsmasq of the
        old setup (the rollback; then no Kea unit and no election runs here).
      '';
    };
    gate = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = "A marker file every unit of this module waits for (the odroid's data-restored marker).";
    };
  };

  config = lib.mkIf (cfg.dhcp == "kea") {
    assertions = [
      {
        assertion = lan.nodes ? ${cfg.node};
        message = "services.homeLan.node = \"${cfg.node}\" is not a [nodes.*] table of machines/home-lan/lan.toml";
      }
    ];

    users.users.kea = {
      isSystemUser = true;
      group = "kea";
    };
    users.groups.kea = { };
    users.users.dnsmasq = {
      isSystemUser = true;
      group = "dnsmasq";
    };
    users.groups.dnsmasq = { };

    environment.etc."home-lan/lan.toml".source = ../lan.toml;
    environment.etc."home-lan/node".text = "${cfg.node}\n";
    environment.etc."home-lan/hooks-dir".text = "${hooks}\n";
    # `sudo home-lan secret install` (the cutover's sync) gets none of the units' environment: the Kea user is a file too
    environment.etc."home-lan/kea-user".text = "kea\n";
    # `home-lan check-config` (the cutover's sync tests new pins before it restarts Kea) finds Kea's binary in the store here
    environment.etc."home-lan/kea-dhcp4".text = "${pkgs.kea}/bin/kea-dhcp4\n";
    # the election's election/notify scripts and the units call it by this path (keepalived wants a fixed, root-owned one)
    systemd.tmpfiles.rules = [ "L+ /usr/local/sbin/home-lan - - - - ${tool}" ];
    environment.systemPackages = [ homeLan ];

    # A node with the NixOS firewall on needs the agent port and VRRP open (the home_lan table narrows both).
    networking.firewall = lib.mkIf config.networking.firewall.enable {
      allowedTCPPorts = [ (kea.agent_port or 8000) ];
      extraCommands = "iptables -A nixos-fw -p vrrp -j nixos-fw-accept";
    };

    # The cutover switch is declarative here: dhcp = "kea" is the decision (the Debian node has `home-lan enable`).
    environment.etc."home-lan/enabled".text = "enabled by services.homeLan.dhcp = \"kea\"\n";

    systemd.services = {
      home-lan-firewall = common // {
        description = "home-lan firewall table (control agent and VRRP: nodes only)";
        wantedBy = [ "multi-user.target" ];
        before = [ "network.target" ];
        unitConfig = gated;
        path = [ pkgs.nftables ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          ExecStart = "${pkgs.runtimeShell} -c 'rules=$(${tool} render nftables) && printf \"%%s\\n\" \"$rules\" | nft -f -'";
          ExecStop = "-${pkgs.nftables}/bin/nft delete table inet home_lan";
        };
      };

    }
    // lib.optionalAttrs secretOrigin {
      home-lan-secret = common // {
        description = "home-lan: the control agents' shared password (first node, once)";
        wantedBy = [ "multi-user.target" ];
        before = [
          "home-lan-kea-dhcp4.service"
          "home-lan-kea-agent.service"
        ];
        unitConfig = {
          ConditionPathExists = [ "!${agentSecretFile}" ] ++ lib.optional (cfg.gate != null) cfg.gate;
        };
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          ExecStart = "${tool} secret init --if-origin";
        };
      };
    }
    // {
      home-lan-pins = common // {
        description = "home-lan: pins.json from the dnsmasq config of the home directory (first boot)";
        wantedBy = [ "multi-user.target" ];
        unitConfig = {
          ConditionPathExists = [
            "!${state}/pins.json"
            "/home/ultra/.local/share/home-lan/dhcp/dnsmasq-dhcp.conf"
          ]
          ++ lib.optional (cfg.gate != null) cfg.gate;
        };
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          StateDirectory = "home-lan";
          ExecStart = "${tool} import-dnsmasq --conf /home/ultra/.local/share/home-lan/dhcp/dnsmasq-dhcp.conf --leases /home/ultra/.local/state/home-lan/dhcp/dnsmasq.leases --out ${state}/pins.json --leases-out ${state}/leases.json";
        };
      };

      home-lan-kea-dhcp4 = common // {
        description = "home-lan Kea DHCPv4 (passive until this node is elected)";
        wantedBy = [ "multi-user.target" ];
        after = [
          "network-online.target"
          "home-lan-pins.service"
        ];
        wants = [ "network-online.target" ];
        unitConfig = withPins;
        serviceConfig = {
          User = "kea";
          # only "kea": /var/lib/home-lan stays root's (root renders keepalived's configuration there)
          StateDirectory = "kea";
          RuntimeDirectory = "kea";
          RuntimeDirectoryMode = "0750";
          RuntimeDirectoryPreserve = "yes";
          ExecStartPre = [
            (renderTo "kea-passive" "kea-dhcp4.json")
            "${pkgs.kea}/bin/kea-dhcp4 -t ${rendered}/kea-dhcp4.json"
          ];
          ExecStart = "${pkgs.kea}/bin/kea-dhcp4 -c ${rendered}/kea-dhcp4.json";
          # a restart of Kea forgets the active configuration: the score loop re-applies it (home-lan-score)
          AmbientCapabilities = [
            "CAP_NET_BIND_SERVICE"
            "CAP_NET_RAW"
          ];
          CapabilityBoundingSet = [
            "CAP_NET_BIND_SERVICE"
            "CAP_NET_RAW"
          ];
          NoNewPrivileges = true;
          Restart = "on-failure";
          RestartSec = 5;
          MemoryMax = "96M";
        };
      };

      home-lan-kea-agent = common // {
        description = "home-lan Kea control agent";
        wantedBy = [ "multi-user.target" ];
        after = [
          "home-lan-kea-dhcp4.service"
          "home-lan-firewall.service"
        ];
        requires = [ "home-lan-firewall.service" ];
        unitConfig = withPins;
        serviceConfig = {
          User = "kea";
          RuntimeDirectory = "kea";
          RuntimeDirectoryMode = "0750";
          RuntimeDirectoryPreserve = "yes";
          ExecStartPre = renderTo "kea-ca" "kea-ctrl-agent.json";
          ExecStart = "${pkgs.kea}/bin/kea-ctrl-agent -c ${rendered}/kea-ctrl-agent.json";
          NoNewPrivileges = true;
          Restart = "on-failure";
          RestartSec = 5;
          MemoryMax = "64M";
        };
      };

      home-lan-join = common // {
        description = "home-lan: pull the other nodes' leases into this node's Kea";
        wantedBy = [ "multi-user.target" ];
        after = [ "home-lan-kea-agent.service" ];
        wants = [ "home-lan-kea-agent.service" ];
        unitConfig = withSwitch;
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          RuntimeDirectory = "home-lan";
          RuntimeDirectoryPreserve = "yes";
          ExecStart = "${tool} join --wait 60";
        };
      };

      home-lan-score = common // {
        description = "home-lan health score for the election";
        wantedBy = [ "multi-user.target" ];
        after = [ "home-lan-kea-agent.service" ];
        unitConfig = withSwitch;
        serviceConfig = {
          RuntimeDirectory = "home-lan";
          RuntimeDirectoryPreserve = "yes";
          ExecStart = "${tool} score --loop";
          ExecStopPost = "+${pkgs.runtimeShell} -c 'echo 0 >/run/home-lan/track'";
          Restart = "always";
          RestartSec = 2;
          MemoryMax = "48M";
        };
      };

      home-lan-keepalived = common // {
        description = "home-lan election (keepalived/VRRP)";
        wantedBy = [ "multi-user.target" ];
        after = [
          "network-online.target"
          "home-lan-join.service"
          "home-lan-score.service"
          "home-lan-firewall.service"
        ];
        wants = [
          "network-online.target"
          "home-lan-join.service"
          "home-lan-score.service"
          "home-lan-firewall.service"
        ];
        unitConfig = withSwitch;
        serviceConfig = {
          RuntimeDirectory = "home-lan";
          RuntimeDirectoryPreserve = "yes";
          ExecStartPre = [
            "+${pkgs.runtimeShell} -c 'install -d -m 750 -g kea ${rendered} && ${tool} render keepalived >${rendered}/keepalived.conf'"
            "${pkgs.keepalived}/bin/keepalived --config-test --use-file=${rendered}/keepalived.conf"
          ];
          ExecStart = "${pkgs.keepalived}/bin/keepalived --dont-fork --log-console --use-file=${rendered}/keepalived.conf";
          # whatever stops the election closes the DHCP socket
          ExecStopPost = "-+${tool} role deactivate";
          Restart = "on-failure";
          RestartSec = 5;
          MemoryMax = "32M";
        };
      };
    }
    // lib.optionalAttrs ((me.resolver or "dnsmasq") == "dnsmasq") {
      home-lan-dns = common // {
        description = "home-lan DNS forwarder (dnsmasq, DNS only)";
        wantedBy = [ "multi-user.target" ];
        after = [ "network-online.target" ];
        wants = [ "network-online.target" ];
        unitConfig = gated;
        serviceConfig = {
          StateDirectory = "home-lan";
          ExecStartPre = [
            "+${pkgs.runtimeShell} -c 'install -d -m 750 -g kea ${rendered} && ${tool} render dnsmasq-dns >${rendered}/dnsmasq-dns.conf'"
            "${pkgs.dnsmasq}/bin/dnsmasq --test --conf-file=${rendered}/dnsmasq-dns.conf"
          ];
          ExecStart = "${pkgs.dnsmasq}/bin/dnsmasq --keep-in-foreground --conf-file=${rendered}/dnsmasq-dns.conf";
          Restart = "on-failure";
          RestartSec = 5;
          MemoryMax = "48M";
        };
      };
    };
  };
}
