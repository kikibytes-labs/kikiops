#!/bin/zsh -l
# Serve the enrolled Mac autopilot. Opening the page never starts a cycle.
cd "${0:A:h}" || exit 1
saved="$HOME/.config/kikiops/dashboard-path"
config="${KIKIOPS_AUTOPILOT_CONFIG:-}"
[[ -z "$config" && -r "$saved" ]] && config="$(head -n 1 "$saved")"
if [[ "$config" != /* ]]; then
  print "KikiOps does not know your private autopilot configuration yet."
  print "Write its absolute path as the only line of this file, then open this launcher again:"
  print "  $saved"
  print "Or set KIKIOPS_AUTOPILOT_CONFIG to that path."
  exit 1
fi
exec python3 -m kikiops dashboard --autopilot-config "$config" --port 8788 --open
