#!/usr/bin/env bash
# From Week 2 (delivery-harness@e1e8859, scripts/set_secret.sh); only the default variable name changed
# (SIMHOURS_RELAY_KEY; scripts/set_secret.sh SIMHOURS_SIGNING_SECRET for an HTTPS endpoint).
# Put a secret in .env without showing it on screen: the Sim Hours relay key (SIMHOURS_RELAY_KEY, the
# default) or another variable, such as a new NVIDIA key.
#   scripts/set_secret.sh                  (paste the registration secret when asked, then Enter)
#   scripts/set_secret.sh NVIDIA_API_KEY   (paste the new key when asked, then Enter)
set -eu
cd "$(dirname "$0")/.."
NAME="${1:-SIMHOURS_RELAY_KEY}"
case "$NAME" in *[!A-Z0-9_]*|"") echo "Not a variable name: $NAME" >&2; exit 1;; esac
[ -t 0 ] || { echo "No keyboard here: run this in your own terminal window, not with ! in Claude Code. .env is unchanged." >&2; exit 1; }
read -rsp "Paste the value for $NAME (it will not be shown), then press Enter: " secret
echo
secret="$(printf '%s' "$secret" | tr -d '[:space:]')"
[ -n "$secret" ] || { echo "Nothing was pasted; .env is unchanged." >&2; exit 1; }
NAME="$NAME" SECRET="$secret" python3 - <<'EOF'
import os, pathlib, re
p = pathlib.Path(".env")
text = p.read_text() if p.exists() else ""
name = os.environ["NAME"]
line = name + "=" + os.environ["SECRET"]
if re.search(rf"(?m)^{name}=", text):
    text = re.sub(rf"(?m)^{name}=.*$", lambda m: line, text)
else:
    text = text.rstrip("\n") + ("\n" if text else "") + line + "\n"
p.write_text(text)
os.chmod(p, 0o600)
EOF
echo "Saved in .env as $NAME (${#secret} characters)."
