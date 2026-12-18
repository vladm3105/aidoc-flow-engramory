#!/usr/bin/env bash
# Test the submit-feedback Paperclip description round-trip snippet against the shipped text.
#
# Usage: .agents/scripts/test-submit-feedback-snippet.sh    (exit 0 = all pass)

set -uo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SKILL="$ROOT/.agents/skills/submit-feedback/SKILL.md"

pass=0
fail=0
ok() { pass=$((pass + 1)); printf 'ok   %s\n' "$1"; }
no() { fail=$((fail + 1)); printf 'FAIL %s\n' "$1"; }

# The fence is identified by content, not position: ```bash blocks whose body
# round-trips a Paperclip task description through $BODY.
snip=$(awk '/^```bash$/{b="";f=1;next} /^```$/{if(f&&b~/paperclip update/&&b~/\$BODY/){printf "%s",b};f=0;next} f{b=b $0 "\n"}' "$SKILL")
[ -n "$snip" ] || { no "Paperclip description round-trip fence not found in submit-feedback/SKILL.md"; echo; echo "passed: $pass   failed: $fail"; exit 1; }
ok "round-trip fence extracted from shipped text"

# Exactly one round-trip fence may match so guards hold per fence (#214).
# Replaces legacy `--body-file "\$BODY"` GitHub check with Paperclip `paperclip update --desc`.
fences=$(awk '/^```bash$/{f=1;b="";next} /^```$/{if(f&&b~/paperclip update/&&b~/\$BODY/)c++;f=0;next} f{b=b $0 "\n"} END{print c+0}' "$SKILL")
if [ "$fences" -eq 1 ]; then
  ok "exactly one round-trip fence"
else
  no "expected 1 round-trip fence, found $fences (guards must hold per fence)"
fi

# Complete Paperclip cutover: no legacy gh issue commands in SKILL.md.
if grep -Fq -- "gh issue" "$SKILL"; then
  no "legacy gh issue command present in submit-feedback/SKILL.md"
else
  ok "no gh issue commands (100% Paperclip-only)"
fi

# Positive control: fetch existing description cleanly via paperclip get + jq -er.
if printf '%s' "$snip" | grep -Eq -- "paperclip get .* --json" && printf '%s' "$snip" | grep -Fq -- "jq -er '.description"; then
  ok "raw paperclip get + jq -er '.description' fetch present"
else
  no "missing paperclip get + jq -er '.description' fetch"
fi

# Non-empty guard prevents wiping a Paperclip task description on failed fetch.
if printf '%s' "$snip" | grep -Fq -- '[ -s "$BODY" ]'; then
  ok "non-empty guard present"
else
  no 'no non-empty guard ([ -s "$BODY" ])'
fi

# Cleanup trap prevents leaking repro text into /tmp on interruption (#213).
if printf '%s' "$snip" | grep -Fq -- "trap 'rm -f \"\$BODY\"' EXIT"; then
  ok "EXIT trap present"
else
  no "no EXIT trap on the body temp file"
fi

# Post-update read-back via paperclip get confirms persisted state.
after_update=$(printf '%s' "$snip" | sed -n '/paperclip update/,$p')
if printf '%s' "$after_update" | grep -Eq -- "paperclip get .* --json"; then
  ok "post-update paperclip get read-back present"
else
  no "no post-update paperclip get read-back"
fi

echo
echo "passed: $pass   failed: $fail"
[ "$fail" -eq 0 ]
