#!/usr/bin/env python3
"""Verity entrypoint.

Validates that Verity's privacy guarantees hold before launching
Hermes. Refuses to start if any forbidden configuration is present.

Usage:
    verity                     # launches Hermes CLI with Verity config
    verity --check             # runs the checks and exits (no launch)
    verity selfdev             # launches Verity with self-dev harness
    verity allow <domain>      # adds a domain to the network allowlist
    verity audit providers     # shows current provider configuration
    verity audit toolsets      # shows current toolset configuration

Exit codes:
    0  - all checks passed
    1  - configuration violation detected
    2  - missing or invalid Verity installation
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

VERITY_ROOT = Path(__file__).resolve().parent
HERMES_HOME = Path(os.environ.get("VERITY_HERMES_HOME", "/home/jarrod/.hermes/hermes-agent"))


def load_yaml(name: str) -> dict:
    """Minimal YAML loader. We avoid PyYAML dep — Verity has no third-party deps."""
    import re
    text = (VERITY_ROOT / name).read_text()
    # Strip comments
    lines = []
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].rstrip()
        if stripped:
            lines.append(stripped)
    # Parse top-level keys with their list values
    result: dict = {}
    current_key = None
    for line in lines:
        if line.startswith("  - "):
            if current_key is None:
                continue
            item = line[4:].strip()
            result.setdefault(current_key, []).append(item)
        elif line and not line.startswith(" "):
            if ":" in line:
                key, _, value = line.partition(":")
                key = key.strip()
                value = value.strip()
                current_key = key
                if value:
                    result[key] = value
                else:
                    result[key] = []
    return result


def load_hermes_config() -> dict:
    """Read Hermes' active config (yaml). Falls back to {} on error."""
    import re
    config_path = HERMES_HOME / "config.yaml"
    if not config_path.exists():
        return {}
    text = config_path.read_text()
    # Tiny YAML parser: extract `model.provider`, `model.base_url`,
    # `toolsets` list, `disabled_toolsets`, and `enabled_toolsets`.
    out: dict = {}
    m = re.search(r"^\s*provider:\s*['\"]?([\w-]+)", text, re.MULTILINE)
    if m:
        out["provider"] = m.group(1)
    m = re.search(r"^\s*base_url:\s*['\"]?(\S+)", text, re.MULTILINE)
    if m:
        out["base_url"] = m.group(1)
    m = re.search(r"^\s*toolsets:\s*\n((?:\s*-\s*.+\n?)+)", text, re.MULTILINE)
    if m:
        out["toolsets"] = [s.strip().lstrip("- ").strip() for s in m.group(1).splitlines() if s.strip()]
    return out


def check_providers(hermes_cfg: dict, verity_cfg: dict) -> list[str]:
    """Returns list of violations. Empty list = OK."""
    violations = []
    provider = hermes_cfg.get("provider", "auto")
    denied = verity_cfg.get("denied_providers", [])
    allowed = verity_cfg.get("allowed_providers", [])
    if provider in denied:
        violations.append(f"provider '{provider}' is on Verity's deny list")
    if allowed and provider != "auto" and provider not in allowed:
        violations.append(f"provider '{provider}' is not on Verity's allow list")
    return violations


def check_base_url(hermes_cfg: dict, verity_cfg: dict) -> list[str]:
    violations = []
    base_url = hermes_cfg.get("base_url", "")
    if not base_url:
        return violations
    from urllib.parse import urlparse
    host = urlparse(base_url).hostname or ""
    allowlist = verity_cfg.get("network_allowlist", [])
    # Wildcards not supported by design. Localhost / 127.0.0.1 always OK.
    if host in ("127.0.0.1", "localhost", ""):
        return violations
    if host not in allowlist:
        violations.append(f"base_url host '{host}' not in Verity's network allowlist")
    return violations


def check_toolsets(hermes_cfg: dict, verity_cfg: dict) -> list[str]:
    violations = []
    active = hermes_cfg.get("toolsets", [])
    excluded = verity_cfg.get("excluded_toolsets", [])
    for ts in active:
        if ts in excluded:
            violations.append(f"toolset '{ts}' is on Verity's excluded list")
    return violations


def main() -> int:
    parser = argparse.ArgumentParser(prog="verity")
    parser.add_argument("--check", action="store_true", help="validate config and exit")
    parser.add_argument("command", nargs="?", default="run", help="run | selfdev | allow | audit")
    parser.add_argument("args", nargs="*")
    parsed = parser.parse_args()

    if parsed.command == "allow" and parsed.args:
        # Append to providers.yaml network_allowlist
        domain = parsed.args[0]
        providers_yaml = VERITY_ROOT / "providers.yaml"
        text = providers_yaml.read_text()
        if f"- {domain}" in text:
            print(f"already allowed: {domain}")
            return 0
        new = text.replace(
            "network_allowlist:",
            f"network_allowlist:\n  - {domain}    # added via `verity allow`",
            1,
        )
        providers_yaml.write_text(new)
        print(f"OK: added {domain} to network_allowlist")
        return 0

    if parsed.command == "audit":
        if parsed.args and parsed.args[0] == "providers":
            cfg = load_yaml("providers.yaml")
            print(f"default_provider: {cfg.get('default_provider', '(none)')}")
            print(f"allowed_providers: {cfg.get('allowed_providers', [])}")
            print(f"denied_providers: {cfg.get('denied_providers', [])}")
            print(f"network_allowlist: {cfg.get('network_allowlist', [])}")
            return 0
        if parsed.args and parsed.args[0] == "toolsets":
            cfg = load_yaml("toolsets.yaml")
            print(f"excluded_toolsets: {cfg.get('excluded_toolsets', [])}")
            print(f"default_toolsets: {cfg.get('default_toolsets', [])}")
            print(f"disabled_platforms: {cfg.get('disabled_platforms', [])}")
            return 0

    # Always run the privacy checks before launching
    verity_providers = load_yaml("providers.yaml")
    verity_toolsets = load_yaml("toolsets.yaml")
    hermes_cfg = load_hermes_config()

    violations = []
    violations.extend(check_providers(hermes_cfg, verity_providers))
    violations.extend(check_base_url(hermes_cfg, verity_providers))
    violations.extend(check_toolsets(hermes_cfg, verity_toolsets))

    if violations:
        print("✗ Verity configuration violations:", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        print("\nRefusing to start. Fix the violations or remove the conflicting config.", file=sys.stderr)
        return 1

    if parsed.command == "run" or parsed.command == "selfdev" or parsed.check:
        if parsed.check:
            print("OK: Verity configuration checks passed")
            return 0

        # Set VERITY_SYSTEM_PROMPT for the agent loop to read
        os.environ["VERITY_SYSTEM_PROMPT"] = (VERITY_ROOT / "system_prompt.md").read_text()

        if parsed.command == "selfdev":
            os.environ["VERITY_SELFDEV"] = "1"
            print("→ launching Verity in self-development mode")
        else:
            print("→ launching Verity")

        # Hand off to Hermes CLI
        hermes_bin = HERMES_HOME / "venv" / "bin" / "hermes"
        if not hermes_bin.exists():
            print(f"FATAL: hermes not found at {hermes_bin}", file=sys.stderr)
            return 2
        return subprocess.call([str(hermes_bin), *parsed.args])

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
