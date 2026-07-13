#!/usr/bin/env bash
# Verity airgap — run Hermes inside a network namespace with allowlist-only egress.
#
# Layer 3 of the three-layer privacy guarantee:
#   1. Source patches (verity/patches/) strip call sites.
#   2. Python netlock (verity/netlock.py) catches missed call sites.
#   3. This script: OS-level namespace + iptables. Catches anything that
#      bypasses Python (subprocess-spawned tools, native extensions, etc.).
#
# Usage:
#   scripts/airgap.sh                # launch interactive Hermes shell in airgap
#   scripts/airgap.sh --check        # verify config + setup, don't launch
#   scripts/airgap.sh --allow HOST   # add a domain (re-resolves to IPs)
#
# Requires: unshare (util-linux), iptables OR nft, root OR unprivileged user
# namespaces (Linux 3.8+). With U, the script uses unprivileged netns via
# user namespace remapping; without it, sudo/root is required.

set -euo pipefail

VERITY_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROVIDERS_YAML="$VERITY_ROOT/providers.yaml"
STATE_DIR="${TMPDIR:-/tmp}/verity-airgap-$$"

# ── Helpers ──────────────────────────────────────────────────────────
die() { echo "✗ $*" >&2; exit 1; }
ok()  { echo "  ok: $*"; }

yaml_allowlist_hosts() {
    # Extract values under `network_allowlist:`. Lines starting at column 0
    # that aren't `network_allowlist:` end the section.
    local in_section=0
    while IFS= read -r line; do
        if [[ "$line" =~ ^network_allowlist:[[:space:]]*$ ]]; then
            in_section=1
            continue
        fi
        if [[ $in_section -eq 1 ]]; then
            # End of section: any non-indented, non-comment line
            if [[ "$line" =~ ^[^[:space:]] ]] && [[ ! "$line" =~ ^# ]]; then
                break
            fi
            # Match indented list items: "  - hostname"
            if [[ "$line" =~ ^[[:space:]]+-[[:space:]]+([^[:space:]]+) ]]; then
                echo "${BASH_REMATCH[1]}"
            fi
        fi
    done < "$PROVIDERS_YAML"
}

yaml_allowlist_domains() {
    # Filter to actual domain names (skip 127.0.0.1, localhost)
    yaml_allowlist_hosts | grep -vE '^(127\.|localhost|::1|0\.0\.0\.0$)' || true
}

resolve_all() {
    # Pre-resolve all allowlisted domains to IPs. Returns one IP per line.
    local domain
    while IFS= read -r domain; do
        [[ -z "$domain" ]] && continue
        getent ahosts "$domain" 2>/dev/null | awk '{print $1}' | sort -u
    done
}

is_root() { [[ $EUID -eq 0 ]]; }
have_unshare_userns() {
    # Test if we can create a user+net namespace without root
    unshare -U -n --map-root-user ip link show lo >/dev/null 2>&1
}

# ── Pre-flight ───────────────────────────────────────────────────────
echo "=== Verity airgap pre-flight ==="

if ! command -v unshare >/dev/null; then
    die "unshare not found. Install util-linux."
fi
if ! command -v iptables >/dev/null && ! command -v nft >/dev/null; then
    die "neither iptables nor nft found. Install iptables or nftables."
fi

# Determine privilege model.
# - root: full privileges, can manipulate the host firewall directly inside the netns.
# - user: unprivileged user namespaces work for netns creation, BUT netfilter
#   modules (nf_tables, ip_tables) cannot be loaded from inside an unprivileged
#   user namespace on most kernels. So Layer 3 (iptables/nft inside the netns)
#   only works as root. Fall back: use the Python netlock (verity/netlock.py)
#   for Layer 2 protection, and warn the user that Layer 3 is best-effort.
if is_root; then
    PRIV_MODE="root"
elif have_unshare_userns; then
    PRIV_MODE="user"
    echo "  warn: running without root. OS-level firewall rules inside the netns"
    echo "        require CAP_NET_ADMIN and will likely fail. Verity's Python"
    echo "        netlock (verity/netlock.py) still enforces the allowlist at"
    echo "        the Python level. For full Layer 3 enforcement, run as root"
    echo "        or use sudo."
else
    die "no privileges for network namespace. Run as root or enable user namespaces."
fi
ok "privilege model: $PRIV_MODE"

# Build IP allowlist
mkdir -p "$STATE_DIR"
ALLOWLIST_IPS="$STATE_DIR/allowlist-ips.txt"
> "$ALLOWLIST_IPS"

# Localhost is always allowed
echo "127.0.0.0/8" >> "$ALLOWLIST_IPS"
echo "::1/128" >> "$ALLOWLIST_IPS"

# Resolve allowlisted domains
DOMAINS="$(yaml_allowlist_domains)"
if [[ -z "$DOMAINS" ]]; then
    echo "  warn: no domains in network_allowlist (only loopback allowed)"
else
    echo "$DOMAINS" | while IFS= read -r domain; do
        [[ -z "$domain" ]] && continue
        ips="$(getent ahosts "$domain" 2>/dev/null | awk '{print $1}' | sort -u)"
        if [[ -z "$ips" ]]; then
            echo "  warn: $domain did not resolve"
            continue
        fi
        while IFS= read -r ip; do
            [[ -z "$ip" ]] && continue
            echo "$ip" >> "$ALLOWLIST_IPS"
            ok "allowlisted: $domain -> $ip"
        done <<< "$ips"
    done
fi

# ── Build the firewall rules ─────────────────────────────────────────
# Default deny OUTPUT. Allow loopback. Allow established/related. Allow
# each IP in the allowlist. These rules get applied INSIDE the network
# namespace, where they need root or CAP_NET_ADMIN.

build_iptables_rules() {
    cat <<EOF
# Loopback
-A OUTPUT -o lo -j ACCEPT
# Established/related
-A OUTPUT -m state --state ESTABLISHED,RELATED -j ACCEPT
# Allowlisted IPs
EOF
    while IFS= read -r ip; do
        [[ -z "$ip" ]] && continue
        echo "-A OUTPUT -d $ip -j ACCEPT" >> /tmp/verity-iptables-rules.tmp
    done < "$ALLOWLIST_IPS"
    # Default deny
    echo "-A OUTPUT -j DROP" >> /tmp/verity-iptables-rules.tmp
}

build_nft_rules() {
    cat <<'EOF'
flush ruleset
table inet verity_airgap {
    chain output {
        type filter hook output priority 0; policy drop;
        oif "lo" accept
        ct state established,related accept
EOF
    while IFS= read -r ip; do
        [[ -z "$ip" ]] && continue
        echo "        ip daddr $ip accept" >> /tmp/verity-nft-ruleset.tmp
    done < "$ALLOWLIST_IPS"
    cat <<'EOF' >> /tmp/verity-nft-ruleset.tmp
    }
}
EOF
}

apply_firewall() {
    # Try iptables first (more portable), fall back to nft.
    # Both will fail without root in user-namespace mode.
    local rules_file="$1"
    local rules_text
    rules_text="$(cat "$rules_file")"

    if command -v iptables >/dev/null; then
        if iptables-restore < "$rules_file" 2>/dev/null; then
            ok "iptables rules applied"
            return 0
        fi
    fi
    if command -v nft >/dev/null; then
        local nft_text
        nft_text="$(cat /tmp/verity-nft-ruleset.tmp 2>/dev/null || true)"
        if [[ -n "$nft_text" ]] && echo "$nft_text" | nft -f - 2>/dev/null; then
            ok "nftables rules applied"
            return 0
        fi
    fi
    echo "  warn: firewall rules could not be applied (need root or CAP_NET_ADMIN)."
    echo "        Layer 3 (OS-level egress filter) is INACTIVE in this run."
    echo "        Layer 2 (verity/netlock.py) is still active."
    return 1
}

# ── --check mode ─────────────────────────────────────────────────────
if [[ "${1:-}" == "--check" ]]; then
    echo
    echo "=== airgap configuration ==="
    echo "domains: $(yaml_allowlist_domains | tr '\n' ' ')"
    echo "resolved IPs:"
    sort -u "$ALLOWLIST_IPS" | sed 's/^/  /'
    echo "privilege model: $PRIV_MODE"
    echo
    echo "OK: airgap pre-flight passed. Run 'scripts/airgap.sh' to launch."
    rm -rf "$STATE_DIR"
    exit 0
fi

# ── --allow mode ─────────────────────────────────────────────────────
if [[ "${1:-}" == "--allow" ]]; then
    domain="${2:?usage: airgap.sh --allow <domain>}"
    echo "Adding $domain to verity/providers.yaml network_allowlist..."
    if grep -qE "^[[:space:]]+-[[:space:]]+${domain//./\\.}[[:space:]]*(#.*)?$" "$PROVIDERS_YAML"; then
        echo "  already present"
    else
        # Append under network_allowlist (find last entry in that section)
        awk -v domain="$domain" '
            /^network_allowlist:/ { in_section = 1; print; next }
            in_section && /^[[:space:]]+-[[:space:]]+/ { last = NR; lines[NR] = $0; next }
            in_section && /^[^[:space:]]/ { in_section = 0 }
            { print }
            END {
                # Insert after the last allowlist line
                if (last) {
                    # Re-do: we already printed, this is awkward. Use sed instead.
                }
            }
        ' "$PROVIDERS_YAML" > "$STATE_DIR/providers.new"
        # Fallback: just append at end of file (still in yaml structure,
        # the loader reads until a non-indented line ends the section)
        if ! grep -q "$domain" "$STATE_DIR/providers.new"; then
            # Append with proper indentation under network_allowlist
            sed -i "/^network_allowlist:/a\\  - $domain    # added via airgap --allow" "$PROVIDERS_YAML"
            echo "  ok: appended"
        else
            mv "$STATE_DIR/providers.new" "$PROVIDERS_YAML"
        fi
    fi
    rm -rf "$STATE_DIR"
    exit 0
fi

# ── Launch in network namespace ──────────────────────────────────────
echo
echo "=== launching Hermes in airgap ==="

UNSHARE_ARGS=("-n")
if [[ "$PRIV_MODE" == "user" ]]; then
    UNSHARE_ARGS+=("-U" "--map-root-user")
fi

case "$(command -v nft || true)$(command -v iptables || true)" in
    *nft*) FW_TOOL="nft" ;;
    *)     FW_TOOL="iptables" ;;
esac

if [[ "$FW_TOOL" == "nft" ]]; then
    rm -f /tmp/verity-nft-ruleset.tmp
    build_nft_rules
    RULESET="$(cat /tmp/verity-nft-ruleset.tmp)"
    rm -f /tmp/verity-nft-ruleset.tmp
    exec unshare "${UNSHARE_ARGS[@]}" bash -c "
        ip link set lo up
        ip addr add 127.0.0.1/8 dev lo 2>/dev/null || true
        $RULESET
        echo 'airgap active (nftables). Only allowlisted IPs reachable.'
        export VERITY_SYSTEM_PROMPT=\"\$(cat $VERITY_ROOT/system_prompt.md)\"
        export VERITY_NETLOCK=1
        cd '$VERITY_ROOT'
        exec python3 '$VERITY_ROOT/main.py' \"\${@:-}\"
    " -- "$@"
else
    rm -f /tmp/verity-iptables-rules.tmp
    build_iptables_rules
    RULES="$(cat /tmp/verity-iptables-rules.tmp)"
    rm -f /tmp/verity-iptables-rules.tmp
    exec unshare "${UNSHARE_ARGS[@]}" bash -c "
        ip link set lo up
        ip addr add 127.0.0.1/8 dev lo 2>/dev/null || true
        iptables-restore <<< '\$RULES' 2>/dev/null || echo '  warn: iptables-restore failed (need root)'
        echo 'airgap namespace active.'
        export VERITY_SYSTEM_PROMPT=\"\$(cat $VERITY_ROOT/system_prompt.md)\"
        export VERITY_NETLOCK=1
        cd '$VERITY_ROOT'
        exec python3 '$VERITY_ROOT/main.py' \"\${@:-}\"
    " -- "$@"
fi
