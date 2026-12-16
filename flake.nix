{
  description = "Declarative GPU-aware LLM Arbiter (Strata + LM Studio + Cloud Failover)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";
  };

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      mkPackage = pkgs:
        pkgs.python3Packages.buildPythonApplication {
          pname = "llm-arbiter";
          version = "0.1.0";
          pyproject = true;
          src = ./.;

          build-system = with pkgs.python3Packages; [
            setuptools
          ];

          dependencies = [ ];

          nativeCheckInputs = with pkgs.python3Packages; [
            pytestCheckHook
          ];

          pytestFlags = [ "-q" ];

          pythonImportsCheck = [
            "llm_arbiter"
            "llm_arbiter.config"
            "llm_arbiter.gpu"
            "llm_arbiter.cloud"
            "llm_arbiter.wol"
            "llm_arbiter.server"
            "llm_arbiter.cli"
          ];

          postInstall = ''
            install -Dm644 config/arbiter.toml "$out/share/llm-arbiter/arbiter.toml"
          '';

          meta = with pkgs.lib; {
            description = "GPU-aware OpenAI arbiter with Hopscotch and OpenRouter failover";
            mainProgram = "llm-arbiter";
            platforms = platforms.linux;
          };
        };

      mkCheck = pkgs:
        let
          pkg = mkPackage pkgs;
        in
        pkgs.runCommand "llm-arbiter-check" {
          nativeBuildInputs = [
            pkgs.ruff
            pkgs.shellcheck
            (pkgs.python3.withPackages (ps: [
              ps.pytest
            ]))
          ];
        } ''
          cp -r ${./.} ./work
          chmod -R u+w ./work
          cd ./work
          ruff check src tests
          shellcheck scripts/install-wsl.sh
          python3 -W error::SyntaxWarning -m compileall -q src tests
          PYTHONPATH=src pytest -q tests
          test -x ${pkg}/bin/llm-arbiter
          test -x ${pkg}/bin/llm-arbiter-mode
          test -f ${pkg}/share/llm-arbiter/arbiter.toml
          touch "$out"
        '';
    in
    {
      packages = forAllSystems (pkgs:
        let
          pkg = mkPackage pkgs;
        in
        {
          default = pkg;
          llm-arbiter = pkg;
        });

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [
            (pkgs.python3.withPackages (ps: [
              ps.pytest
            ]))
            pkgs.ruff
            pkgs.shellcheck
            pkgs.sops
            pkgs.age
          ];
        };
      });

      checks = forAllSystems (pkgs:
        let
          checkDrv = mkCheck pkgs;
        in
        {
          default = checkDrv;
          pytest = checkDrv;
        });

      nixosModules.default = import ./nix/module.nix { inherit self; };
    };
}
