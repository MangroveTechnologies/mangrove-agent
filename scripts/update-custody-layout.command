#!/bin/bash
# Narrow, reviewed UI-only update for the first guided custody installation.
# Never reinstall custody, modify private state, or run checkout Python as root.
set -euo pipefail
cd "$(dirname "$0")/.."
[ "$(/usr/bin/id -u)" -ne 0 ] || { echo 'Run this in your own Terminal without sudo.' >&2; exit 1; }
expected=48a771929b5f8971d851069101e5aa635510c1c8f52ea068a155c0817834d367
previous=54ffb2f1e9845f1f97c233284dce43345b3c0069f268a36bacedd7bec8369fff
/usr/bin/git diff --quiet HEAD -- scripts/update-custody-layout.command server/src/custody/approval_ui.py
snapshot=$(/usr/bin/mktemp /private/tmp/mangrove-layout.XXXXXXXX)
trap '/bin/rm -f "$snapshot"' EXIT
/usr/bin/git show HEAD:server/src/custody/approval_ui.py > "$snapshot"
actual=$(/usr/bin/shasum -a 256 "$snapshot")
[ "${actual%% *}" = "$expected" ] || { echo 'This checkout does not match the reviewed layout update.' >&2; exit 1; }
echo 'Update the protected approval window layout and restart only that window.'
echo 'Wallets, policy, spending history and pending approvals remain unchanged.'
echo 'Close any private backup/import dialog and wait for ongoing wallet actions to finish first.'
echo "Reviewed UI SHA-256: $expected"
if ! read -r -p 'Type UPDATE to continue, or press Return to cancel: ' consent; then
  echo 'Update cancelled.'
  exit 0
fi
[ "$consent" = UPDATE ] || { echo 'Update cancelled.'; exit 0; }
root_stage='
set -eu
source=$1; expected=$2; previous=$3
folder=/Library/MangroveCustody/app/server/src/custody
target=$folder/approval_ui.py
for path in / /Library /Library/MangroveCustody /Library/MangroveCustody/app /Library/MangroveCustody/app/server /Library/MangroveCustody/app/server/src "$folder" "$target"; do
  [ ! -L "$path" ] && [ -e "$path" ] || { echo "Protected installation path refused" >&2; exit 1; }
  [ "$(/usr/bin/stat -f %u "$path")" = 0 ] || { echo "Expected root-owned installation" >&2; exit 1; }
  mode=$(/usr/bin/stat -f %Lp "$path")
  [ $((0$mode & 022)) -eq 0 ] || { echo "Writable installation refused" >&2; exit 1; }
  [ "$(/bin/ls -lde "$path" | /usr/bin/wc -l | /usr/bin/tr -d " ")" = 1 ] || { echo "Installation ACL requires review" >&2; exit 1; }
done
[ -f "$target" ] || exit 1
current=$(/usr/bin/shasum -a 256 "$target"); current=${current%% *}
[ "$current" = "$previous" ] || [ "$current" = "$expected" ] || { echo "Installed UI version differs; no file replaced" >&2; exit 1; }
stage=$(/usr/bin/mktemp -d /private/tmp/mangrove-layout-root.XXXXXXXX)
replacement=
trap '\''/bin/rm -rf "$stage"; [ -z "$replacement" ] || /bin/rm -f "$replacement"'\'' EXIT
/bin/chmod 700 "$stage"
/bin/cp "$source" "$stage/approval_ui.py"
actual=$(/usr/bin/shasum -a 256 "$stage/approval_ui.py")
[ "${actual%% *}" = "$expected" ] || { echo "Reviewed source changed; no file replaced" >&2; exit 1; }
replacement=$(/usr/bin/mktemp "$folder/.approval-layout.XXXXXXXX")
/usr/bin/install -o root -g wheel -m 0644 "$stage/approval_ui.py" "$replacement"
/bin/mv -f "$replacement" "$target"
replacement=
echo "Protected UI layout updated."
'
/usr/bin/sudo /usr/bin/env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin /bin/sh -c "$root_stage" mangrove-layout-update "$snapshot" "$expected" "$previous"
/usr/bin/sudo -k
/bin/launchctl kickstart -k "gui/$(/usr/bin/id -u)/io.mangrove.wallet-approvals"
echo 'Approval window restarted. Select your existing pending request; do not create a replacement.'
