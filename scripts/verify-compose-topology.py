"""Check resolved Compose security and migration-order invariants."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def compose(*arguments: str) -> str:
    result = subprocess.run(
        ["docker", "compose", "--env-file", ".env.docker.example", *arguments],
        cwd=ROOT,
        capture_output=True,
        check=False,
        text=True,
    )
    if result.returncode != 0:
        raise SystemExit("Compose topology check failed while resolving configuration")
    return result.stdout


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"Compose topology check failed: {message}")


def no_published_ports(service: dict[str, Any]) -> bool:
    return not service.get("ports")


def main() -> None:
    config = json.loads(compose("config", "--format", "json"))
    services: dict[str, dict[str, Any]] = config["services"]
    networks: dict[str, dict[str, Any]] = config["networks"]
    policy_config = json.loads(
        compose("--profile", "policy-migrations", "config", "--format", "json")
    )
    policy_services_config: dict[str, dict[str, Any]] = policy_config["services"]

    required = {
        "db",
        "ai-migrate",
        "ai-policy-migrate",
        "ai-service",
        "ai-parser-worker",
        "api",
        "web",
    }
    required.remove("ai-policy-migrate")
    require(required.issubset(services), "expected default services are missing")
    require(
        all(service.get("privileged") is not True for service in services.values()),
        "no Compose service may run in privileged mode",
    )
    default_services = set(compose("config", "--services").splitlines())
    policy_services = set(
        compose(
            "--profile",
            "policy-migrations",
            "config",
            "--services",
        ).splitlines()
    )
    require(
        "ai-policy-migrate" not in default_services,
        "vector-dependent migration must not be in the default service set",
    )
    require(
        "ai-policy-migrate" in policy_services,
        "policy migration must be opt-in through its profile",
    )

    baseline = services["ai-migrate"]
    require(
        "ai-policy-migrate" in policy_services_config,
        "policy migration service is missing from its opt-in profile",
    )
    policy_migration = policy_services_config["ai-policy-migrate"]
    ai_service = services["ai-service"]
    parser = services["ai-parser-worker"]
    require(
        baseline.get("command") == ["alembic", "upgrade", "20261227_0002"],
        "default AI migration must stop at the pgvector-free Phase 2 baseline",
    )
    require(
        policy_migration.get("command") == ["alembic", "upgrade", "head"],
        "opt-in policy migration must upgrade to head",
    )
    require(
        policy_migration.get("profiles") == ["policy-migrations"],
        "policy migration must require the policy-migrations profile",
    )
    require(
        policy_migration.get("depends_on", {}).get("ai-migrate", {}).get("condition")
        == "service_completed_successfully",
        "policy migration must wait for the safe Phase 2 baseline",
    )
    require(
        "ai-policy-migrate" not in ai_service.get("depends_on", {}),
        "AI runtime must not start or trigger vector migration automatically",
    )
    require(
        ai_service.get("depends_on", {}).get("ai-migrate", {}).get("condition")
        == "service_completed_successfully",
        "AI runtime must wait for the safe baseline migration",
    )
    require(
        ai_service.get("depends_on", {}).get("db", {}).get("condition")
        == "service_healthy"
        and ai_service.get("depends_on", {}).get("api", {}).get("condition")
        == "service_healthy",
        "AI runtime must wait for healthy PostgreSQL and Express",
    )
    require(
        all(
            services["web"].get("depends_on", {}).get(name, {}).get("condition")
            == "service_healthy"
            for name in ("api", "ai-service")
        ),
        "Nginx must wait for healthy API and AI services",
    )
    require(
        set(ai_service.get("networks", {}))
        == {"ai-database", "ai-resolver", "ai-browser"},
        "FastAPI must remain on only its three internal AI networks",
    )
    require(
        set(policy_migration.get("networks", {})) == {"ai-database"},
        "policy migration must connect only to the AI database network",
    )
    ai_runtime_secrets = {item["source"] for item in ai_service.get("secrets", [])}
    migration_secrets = {item["source"] for item in policy_migration.get("secrets", [])}
    require(
        "aegiscore_ai_runtime_database_url" in ai_runtime_secrets
        and "aegiscore_ai_migration_database_url" not in ai_runtime_secrets,
        "FastAPI must receive only the runtime DSN secret",
    )
    require(
        migration_secrets == {"aegiscore_ai_migration_database_url"},
        "policy migration must receive only the migration DSN secret",
    )
    for service_name in ("ai-service", "ai-migrate", "ai-policy-migrate"):
        service = (
            policy_migration
            if service_name == "ai-policy-migrate"
            else services[service_name]
        )
        require(
            service.get("read_only") is True
            and "ALL" in service.get("cap_drop", [])
            and "no-new-privileges:true" in service.get("security_opt", []),
            f"{service_name} must retain restricted runtime privileges",
        )

    for service_name in ("api", "ai-migrate", "ai-service"):
        require(
            no_published_ports(services[service_name]),
            f"{service_name} must not publish a host port",
        )
    require(
        no_published_ports(policy_migration),
        "ai-policy-migrate must not publish a host port",
    )
    web_dockerfile = (ROOT / "apps" / "web" / "Dockerfile").read_text(encoding="utf-8")
    require(
        "/healthz" in str(services["api"].get("healthcheck", {}).get("test"))
        and "/readyz" in str(ai_service.get("healthcheck", {}).get("test"))
        and "HEALTHCHECK" in web_dockerfile
        and "/healthz" in web_dockerfile,
        "API, AI, and web health checks must target their expected endpoints",
    )
    web_ports = services["web"].get("ports")
    require(
        web_ports is not None
        and len(web_ports) > 0
        and all(port.get("host_ip") == "127.0.0.1" for port in web_ports),
        "Nginx must be the only public web entry and bind only to loopback",
    )
    database_ports = services["db"].get("ports")
    require(
        database_ports is not None
        and len(database_ports) > 0
        and all(port.get("host_ip") == "127.0.0.1" for port in database_ports),
        "development PostgreSQL must remain loopback-only",
    )
    require(
        parser.get("network_mode") == "none" and not parser.get("secrets"),
        "parser worker must have no network and no secrets",
    )
    require(
        parser.get("read_only") is True and "ALL" in parser.get("cap_drop", []),
        "parser worker must retain its restricted container settings",
    )
    require(
        all(
            networks[name].get("internal") is True
            for name in ("ai-database", "ai-resolver", "ai-browser")
        ),
        "AI networks must remain internal",
    )
    print(
        "Compose topology: migration order, ports, network isolation, parser, "
        "and web entry checks passed"
    )


if __name__ == "__main__":
    main()
