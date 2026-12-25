#!/bin/sh
# Prepare the bind-mount sources for the self-hosted DailyInfo stack.
#
#   sudo -E ./deploy/bootstrap.sh
#
# Requires DAILYINFO_DATA_ROOT and DAILYINFO_MCP_SECRETS_DIR in the
# environment (the same values compose.yml reads). On macOS, Docker Desktop
# maps ownership itself, so the chown/chgrp steps are skipped.
set -eu

: "${DAILYINFO_DATA_ROOT:?Set DAILYINFO_DATA_ROOT to the shared content root}"
: "${DAILYINFO_MCP_SECRETS_DIR:?Set DAILYINFO_MCP_SECRETS_DIR to the MCP auth directory}"

root="${DAILYINFO_DATA_ROOT%/}"
secrets="${DAILYINFO_MCP_SECRETS_DIR%/}"

# Compose uses create_host_path: false, so every bind source must exist before
# `docker compose up -d` or the stack refuses to start with a confusing error.
mkdir -p \
    "$root/freshrss/data" \
    "$root/briefings" \
    "$root/pushed" \
    "$root/publications" \
    "$root/deliveries" \
    "$root/state" \
    "$root/funding" \
    "$root/conference" \
    "$root/conference/stats" \
    "$secrets"

config="$root/freshrss/data/config.php"
if [ -f "$config" ] && command -v python3 >/dev/null 2>&1; then
    python3 -c 'import os,re,stat,sys,tempfile
path = sys.argv[1]
try:
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
except OSError:
    raise SystemExit(0)
pattern = re.compile(r"""[\x27"]cache_duration_max[\x27"]\s*=>\s*(\d+)""")
matches = list(pattern.finditer(text))
if len(matches) != 1 or int(matches[0].group(1)) <= 3600:
    raise SystemExit(0)
match = matches[0]
new_text = text[:match.start(1)] + "3600" + text[match.end(1):]
directory = os.path.dirname(path) or "."
fd, tmp = tempfile.mkstemp(dir=directory, prefix=".config.php.", suffix=".tmp")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(new_text)
    os.chmod(tmp, stat.S_IMODE(os.stat(path).st_mode))
    os.replace(tmp, path)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise' "$config" || echo "WARN: could not converge FreshRSS cache_duration_max in $config" >&2
fi

if [ "$(uname -s)" = "Darwin" ]; then
    echo "macOS: Docker Desktop maps ownership; skipping chown/chgrp."
    echo "Prepared $root and $secrets."
    exit 0
fi

# The producer (scheduler/collector) writes as UID 33. The MCP reads
# publications and deliveries as GID 10001 through a setgid, group-readable
# directory; its key directory belongs to UID 10001 alone.
chown -R 33:33 \
    "$root/freshrss" \
    "$root/briefings" \
    "$root/pushed" \
    "$root/publications" \
    "$root/deliveries" \
    "$root/state" \
    "$root/funding" \
    "$root/conference"
chgrp -R 10001 "$root/publications" "$root/deliveries" "$root/funding" "$root/conference/stats"
chmod -R g+rX "$root/publications" "$root/deliveries" "$root/funding" "$root/conference/stats"
find "$root/publications" "$root/deliveries" "$root/funding" "$root/conference/stats" \
    -type d -exec chmod 2755 {} +
chown 10001:10001 "$secrets"
chmod 700 "$secrets"

echo "Prepared $root and $secrets."
echo "Next: docker compose up -d"
