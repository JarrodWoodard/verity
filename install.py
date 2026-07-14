#!/usr/bin/env python3
"""verity install — bootstrap Verity against a Hermes installation.

Detects where Hermes is, applies the patch set, installs the netlock
auto-load, and writes a manifest. Idempotent: refuses to run if
already installed (use --force to re-apply).

Usage:
    verity install                    # detect, apply, manifest
    verity install --check            # dry-run; show what would happen
    verity install --force            # re-apply over existing install
    verity install --hermes-home DIR  # explicit Hermes location

What it does:
    1. Locate Hermes source tree (auto-detect or --hermes-home)
    2. Verify it's a git checkout and not already patched
    3. Apply all 11 patches in order (9 real, 2 no-op/placeholder)
    4. Install netlock .pth in the venv's site-packages
    5. Mirror ~/.hermes/.env to ~/.verity/.env (with permission)
    6. Write ~/.hermes/.verity-manifest.json with patch list + timestamp
    7. Print summary + next-steps

The manifest at ~/.hermes/.verity-manifest.json is what makes the
install detectable. Future runs see it and refuse (unless --force).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

VERITY_ROOT = Path(__file__).resolve().parent
HERMES_HOME_DEFAULT = Path.home() / ".hermes" / "hermes-agent"
VERITY_HOME_DEFAULT = Path.home() / ".verity"
MANIFEST_NAME = ".verity-manifest.json"

# Patches that are real (apply to Hermes source). Skipping 0007 (noop) and
# 0010 (placeholder documentation).
REAL_PATCHES = [
    "0001-kill-nous-subscription-prompt.patch",
    "0002-disable-nous-account-fetch.patch",
    "0003-disable-nous-billing-request.patch",
    "0004-disable-dashboard-register.patch",
    "0005-disable-diagnostics-upload.patch",
    "0006-disable-gateway-enroll.patch",
    "0008-disable-pypi-update-check.patch",
    "0009-gate-windows-node-heal.patch",
    "0011-verity-system-prompt-hook.patch",
]


class InstallError(RuntimeError):
    pass


def _ok(msg):
    print(f"  ok: {msg}")


def _fail(msg):
    print(f"  FAIL: {msg}")
    raise InstallError(msg)


def find_hermes_home(explicit: str | None) -> Path:
    """Locate the Hermes source tree."""
    if explicit:
        h = Path(explicit).expanduser().resolve()
    else:
        h = HERMES_HOME_DEFAULT

    if not h.exists():
        _fail(f"Hermes source not found at {h}. Use --hermes-home DIR or install Hermes first.")
    if not (h / ".git").exists():
        _fail(f"{h} is not a git checkout. Verity expects a Hermes git repo.")
    return h


def check_already_installed(hermes_home: Path) -> dict | None:
    """Return the existing manifest if present."""
    manifest_path = hermes_home / MANIFEST_NAME
    if manifest_path.exists():
        return json.loads(manifest_path.read_text())
    return None


def apply_patches(hermes_home: Path, dry_run: bool = False) -> list[dict]:
    """Apply each real patch. Returns a list of {patch, status} dicts."""
    results = []
    patches_dir = VERITY_ROOT / "patches"
    if not patches_dir.exists():
        _fail(f"patches directory not found at {patches_dir}")
    for patch_name in REAL_PATCHES:
        patch = patches_dir / patch_name
        if not patch.exists():
            _fail(f"missing patch: {patch}")
        # Check
        r = subprocess.run(["git", "apply", "--check", str(patch)],
                           cwd=hermes_home, capture_output=True, text=True)
        if r.returncode == 0:
            if not dry_run:
                subprocess.run(["git", "apply", str(patch)], cwd=hermes_home, check=True)
            results.append({"patch": patch_name, "status": "applied"})
            print(f"    {patch_name}: applied cleanly")
        else:
            results.append({"patch": patch_name, "status": "conflict",
                            "detail": r.stderr[:200]})
            print(f"    {patch_name}: CONFLICT — {r.stderr.splitlines()[0][:80]}")
    return results


def install_netlock_pth(hermes_home: Path, dry_run: bool = False) -> bool:
    """Install the netlock auto-load .pth into the venv's site-packages."""
    # Find the venv's site-packages
    candidates = [
        hermes_home / "venv" / "lib" / "python3.11" / "site-packages",
        hermes_home / "venv" / "lib" / "python3.12" / "site-packages",
        hermes_home / "venv" / "lib" / "python3.10" / "site-packages",
    ]
    site_packages = None
    for c in candidates:
        if c.exists():
            site_packages = c
            break
    if site_packages is None:
        print(f"    warn: no venv site-packages found at standard paths")
        print(f"           (looked in: {', '.join(str(c) for c in candidates)})")
        print(f"           netlock will only work when run via verity/main.py")
        return False

    pth = site_packages / "verity_netlock.pth"
    if pth.exists():
        print(f"    ok: {pth} already exists")
        return True

    if dry_run:
        print(f"    would write: {pth}")
        return True

    content = (
        'import sys; sys.path.insert(0, "' + str(VERITY_ROOT) + '")\n'
        "import netlock; netlock.install()\n"
    )
    pth.write_text(content)
    pth.chmod(0o644)
    _ok(f"wrote {pth}")
    return True


def mirror_env(hermes_home: Path, dry_run: bool = False) -> bool:
    """Copy ~/.hermes/.env to ~/.verity/.env if not already present."""
    src = hermes_home.parent / ".env"  # ~/.hermes/.env
    dst = VERITY_HOME_DEFAULT / ".env"
    if dst.exists():
        print(f"    ok: {dst} already exists")
        return True
    if not src.exists():
        print(f"    skip: {src} not found (no api keys to mirror)")
        return False
    if dry_run:
        print(f"    would copy {src} -> {dst}")
        return True
    VERITY_HOME_DEFAULT.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    dst.chmod(0o600)
    _ok(f"copied {src} -> {dst} (mode 0600)")
    return True


def write_manifest(hermes_home: Path, results: list[dict], netlock_ok: bool, env_ok: bool) -> None:
    """Write ~/.hermes/.verity-manifest.json with install details."""
    manifest = {
        "verity_root": str(VERITY_ROOT),
        "installed_at": __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime()),
        "hermes_pin": (VERITY_ROOT / "scripts" / "PINNED-REF").read_text().strip(),
        "patches_applied": results,
        "netlock_pth_installed": netlock_ok,
        "env_mirrored": env_ok,
    }
    (hermes_home / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2))
    _ok(f"wrote {hermes_home / MANIFEST_NAME}")


def cmd_check(args):
    hermes_home = find_hermes_home(args.hermes_home)
    print(f"=== verity install --check ===")
    print(f"hermes home: {hermes_home}")
    existing = check_already_installed(hermes_home)
    if existing:
        print(f"  status: ALREADY INSTALLED at {existing['installed_at']}")
        print(f"          (use --force to re-apply)")
        return 0
    print(f"  status: NOT INSTALLED")
    print(f"  would apply {len(REAL_PATCHES)} patches")
    print(f"  would install netlock auto-load")
    print(f"  would mirror ~/.hermes/.env -> ~/.verity/.env")
    return 0


def cmd_install(args):
    hermes_home = find_hermes_home(args.hermes_home)
    print(f"=== verity install ===")
    print(f"hermes home: {hermes_home}")
    print(f"verity root: {VERITY_ROOT}")

    # Idempotency check
    pin = (VERITY_ROOT / "scripts" / "PINNED-REF").read_text().strip()
    if not args.force:
        existing = check_already_installed(hermes_home)
        if existing:
            _fail(f"already installed at {existing['installed_at']}. Use --force to re-apply (after `git reset --hard " + pin[:12] + "` to clean source).")

    # Verify we're at the pinned Hermes ref
    r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=hermes_home,
                       capture_output=True, text=True)
    if r.stdout.strip() != pin:
        print(f"  warn: hermes HEAD {r.stdout.strip()[:12]} != PINNED-REF {pin[:12]}")
        print(f"         install will proceed but Verity's tested patches target {pin[:12]}")

    print()
    print("=== applying patches ===")
    results = apply_patches(hermes_home, dry_run=args.check)
    conflicts = [r for r in results if r["status"] == "conflict"]
    if conflicts:
        _fail(f"{len(conflicts)} patch conflicts. Resolve manually or update patches.")

    print()
    print("=== installing netlock auto-load ===")
    netlock_ok = install_netlock_pth(hermes_home, dry_run=args.check)

    print()
    print("=== mirroring ~/.hermes/.env to ~/.verity/.env ===")
    env_ok = mirror_env(hermes_home, dry_run=args.check)

    if not args.check:
        print()
        print("=== writing manifest ===")
        write_manifest(hermes_home, results, netlock_ok, env_ok)

    print()
    print("=== summary ===")
    print(f"  applied:    {sum(1 for r in results if r['status'] == 'applied')} patches")
    print(f"  conflicts:  {len(conflicts)}")
    print(f"  netlock:    {'installed' if netlock_ok else 'manual install needed'}")
    print(f"  env:        {'mirrored' if env_ok else 'not found, skipping'}")
    if not args.check:
        print(f"  manifest:   {hermes_home / MANIFEST_NAME}")
    print()
    print("=== next steps ===")
    print(f"  python3 {VERITY_ROOT / 'main.py'} --check     # validate config")
    print(f"  python3 {VERITY_ROOT / 'main.py'}             # launch Hermes through Verity")
    print(f"  bash {VERITY_ROOT / 'scripts' / 'airgap.sh'} --check   # verify namespace setup")
    if not netlock_ok:
        print(f"  # install netlock manually:")
        print(f"  echo 'import sys; sys.path.insert(0, \"{VERITY_ROOT}\")' > <venv>/lib/python*/site-packages/verity_netlock.pth")
        print(f"  echo 'import netlock; netlock.install()' >> <venv>/lib/python*/site-packages/verity_netlock.pth")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="verity install")
    parser.add_argument("--check", action="store_true",
                       help="dry-run; show what would happen without changing anything")
    parser.add_argument("--force", action="store_true",
                       help="re-apply even if already installed")
    parser.add_argument("--hermes-home", default=None,
                       help="explicit path to Hermes source (default: ~/.hermes/hermes-agent)")
    parsed = parser.parse_args()
    try:
        if parsed.check:
            return cmd_check(parsed)
        return cmd_install(parsed)
    except InstallError as e:
        return 1


if __name__ == "__main__":
    sys.exit(main())
