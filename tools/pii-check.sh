#!/usr/bin/env bash
# Personal-data and secret check over the files that would be published: what git tracks or would add
# (outside a repo: every file .gitignore does not exclude). Exit 1 when something matches.
#   tools/pii-check.sh
# Your own words (names, host names, domains, your LAN range ...) go one per line, as extended regexes, in
# .pii-words at the top of the repo. That file is ignored by git, so the list itself is never published;
# CI runs without it and checks the generic patterns only. PII_EXTRA='a|b' adds more for one run.
set -uo pipefail
cd "$(dirname "$0")/.."

ROOT="$PWD"
if [[ -n "${PII_STAGED:-}" ]] && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  # The pre-commit hook: check exactly what is staged, not the working tree.
  STAGE="$(mktemp -d)"
  trap 'rm -rf "$STAGE"' EXIT
  git checkout-index -a -f --prefix="$STAGE/"
  mapfile -t FILES < <(git ls-files --cached)
  cd "$STAGE"
elif git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  mapfile -t FILES < <(git ls-files --cached --others --exclude-standard | while read -r f; do [[ -f "$f" ]] && echo "$f"; done)
else
  mapfile -t FILES < <(find . -type f -not -path './.git/*' -not -path './.venv/*' -not -path './build/*' -not -path './dist/*' \
    -not -path './.pytest_cache/*' -not -path './.ruff_cache/*' -not -path './*.egg-info/*' -not -path '*/__pycache__/*' \
    -not -path './runbooks.local/*' -not -name '*.local.md' -not -name 'AGENTS.md' -not -name 'config.toml' \
    -not -name '.sessions.json' -not -name '.pii-words' | sed 's#^\./##' | sort)
fi
# Never publish these, whatever .gitignore says.
for f in "${FILES[@]}"; do
  case "$f" in
    .pii-words|*.local.md|runbooks.local/*|AGENTS.md|config.toml|*/config.toml|.sessions.json|*.pem|*.key|.env)
      echo "== must not be published: $f"; BAD_FILE=1 ;;
  esac
done

# Private IPv4 ranges (the documentation ranges 192.0.2/24, 198.51.100/24, 203.0.113/24 are fine).
IP='\b(10\.[0-9]{1,3}|172\.(1[6-9]|2[0-9]|3[01])|192\.168)\.[0-9]{1,3}\.[0-9]{1,3}\b'
PATTERNS=(
  "$IP"
  '/home/[a-z]'
  '/mnt/[a-z]'
  '[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[a-z]{2,}\b'                # e-mail addresses
  '([0-9a-fA-F]{2}:){19}[0-9a-fA-F]{2}'                                         # a certificate fingerprint (SHA-1 or longer)
  '\b([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b'                                    # a MAC address (VM configs, NICs)
  '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'               # a UUID (Proxmox token secrets look like this)
  '(PRIVATE KEY-----|BEGIN CERTIFICATE)'
  '(ghp|gho|github_pat|glpat|xox[bp])_[A-Za-z0-9_]{10,}'                         # access tokens
  '(password|secret)[a-z_]* *= *"[^"$<]{6,}"'
)
if [[ -f "$ROOT/.pii-words" ]]; then
  while IFS= read -r w; do [[ -n "$w" && "$w" != \#* ]] && PATTERNS+=("$w"); done < "$ROOT/.pii-words"
fi
[[ -n "${PII_EXTRA:-}" ]] && PATTERNS+=("$PII_EXTRA")

# Allowed on purpose, compared with the match itself (grep -o: "file:line:match"), never the whole line:
# example domains, the two example LAN addresses in the installer prompt, GitHub noreply addresses.
ALLOW=':(192\.168\.1\.1[01]|[^:]*example\.(com|org|net)|[^:]*users\.noreply\.github\.com)$|^tools/pii-check\.sh:'
# This repository's own address (owner/name, from the git remote) may appear: it is public anyway. A
# .pii-words entry for the owner's name should then match the whole "owner/name" (see .pii-words).
SLUG="$(git -C "$ROOT" remote get-url origin 2>/dev/null | sed -nE 's#^.*github\.com[:/]([^/]+/[^/.]+)(\.git)?$#\1#p')"
[[ -n "$SLUG" ]] && ALLOW+="|:${SLUG//./\\.}\$"
found=0
for p in "${PATTERNS[@]}"; do
  out="$(grep -noIEi -- "$p" "${FILES[@]}" 2>/dev/null | grep -vE "$ALLOW" || true)"
  # Test fixtures use made-up secrets on purpose; only the secret pattern skips them.
  [[ "$p" == *secret* ]] && out="$(grep -v '^tests/' <<<"$out" || true)"
  if [[ -n "$out" ]]; then
    echo "== matches: $p"
    echo "$out" | cut -c1-200
    found=1
  fi
done

# Images: metadata (camera, GPS, author, comments) is refused; the pictures themselves need a look by eye.
mapfile -t IMAGES < <(printf '%s\n' "${FILES[@]}" | grep -iE '\.(png|jpe?g|gif|webp)$')
if (( ${#IMAGES[@]} )); then
  if ! python3 - "${IMAGES[@]}" <<'EOF'
import sys
bad = 0
for path in sys.argv[1:]:
    data = open(path, "rb").read()
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        i, chunks = 8, set()
        while i + 8 <= len(data):
            n = int.from_bytes(data[i:i + 4], "big")
            chunks.add(data[i + 4:i + 8].decode("latin-1"))
            i += 12 + n
        extra = chunks & {"tEXt", "zTXt", "iTXt", "eXIf", "tIME"}
        if extra:
            print(f"== image metadata in {path}: {sorted(extra)}")
            bad = 1
    elif b"Exif" in data[:65536] or b"<x:xmpmeta" in data:
        print(f"== image metadata (EXIF/XMP) in {path}")
        bad = 1
sys.exit(bad)
EOF
  then found=1; fi
  echo "== images to look at by eye (no real names, hosts, addresses or sensors from your machines):"
  printf '  %s\n' "${IMAGES[@]}"
fi

if (( found )) || [[ -n "${BAD_FILE:-}" ]]; then echo "Check each match above before publishing."; exit 1; fi
echo "No personal data or secrets found (${#FILES[@]} files)."
