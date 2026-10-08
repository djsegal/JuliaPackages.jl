#!/usr/bin/env bash
# Julia's build invokes this as JLDOWNLOAD. Limit acquisition to approved public origins.
set -euo pipefail

[ "$#" -eq 1 ] || [ "$#" -eq 2 ]
url=${!#}
case "$url" in
    https://github.com/*|https://api.github.com/*|https://codeload.github.com/*|https://pkg.julialang.org/*|https://storage.julialang.net/*) ;;
    *) printf 'Unapproved toolchain build input %s\n' "$url" >&2; exit 2;;
esac
args=(-fLsS --proto '=https' --proto-redir '=https' --max-redirs 3 --connect-timeout 15 --max-time 240 --retry 1)
if [ "$#" -eq 1 ]; then args+=(-O); else args+=(-o "$1"); fi
exec /usr/bin/curl "${args[@]}" "$url"
