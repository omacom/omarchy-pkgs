#!/bin/bash
# Passes on the flags in ~/.config/cursor-flags.conf, as the x86_64 launcher does.

flags_file="${XDG_CONFIG_HOME:-$HOME/.config}/cursor-flags.conf"
flags=()
if [[ -f $flags_file ]]; then
  mapfile -t flags < <(grep -vE '^[[:space:]]*(#|$)' "$flags_file")
fi

# Cursor's own launcher only recognises a subcommand as the first argument.
case "${1:-}" in
  agent | tunnel) flags=() ;;
  editor) shift ;;
esac

exec /usr/share/cursor/bin/cursor "${flags[@]}" "$@"
