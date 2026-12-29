#!/usr/bin/env bash
# AGNOS launch runs as comma. Only create individual directories on /data;
# never recurse into model files, downloaded tiles, or the recording mount.
set -eu
unset CDPATH
[ -f /AGNOS ] || exit 0
[ "$(id -un)" = comma ] || exit 1
owner="$(id -u):$(id -g)"

internal_dir() {
  [ -d "$1" ] && [ ! -L "$1" ] || return 1
  case "$(findmnt -rn -T "$1" -o TARGET,OPTIONS)" in
    "/data rw,"*|"/data rw") return 0 ;;
    *) return 1 ;;
  esac
}

# Work relative to a verified parent, a single component at a time. Neither
# mkdir nor chown -h follows a link substituted for the last component.
prepare_dir() {
  local name=$1 kind=$2 created=0
  [ ! -L "$name" ] || return 1
  if [ ! -e "$name" ]; then
    mkdir -m 0755 -- "$name" 2>/dev/null || sudo -n mkdir -m 0755 -- "$name" || return 1
    created=1
  fi
  internal_dir "$name" || return 1
  if [ "$kind" = parent ] && [ "$created" = 0 ]; then
    # Existing shared parents can stay root-owned. We need only traversal.
    [ -x "$name" ]
    return
  fi
  if [ ! -r "$name" ] || [ ! -w "$name" ] || [ ! -x "$name" ]; then
    if [ "$(stat -c '%u:%g' -- "$name")" = 0:0 ]; then
      sudo -n chown -h --from=0:0 "$owner" -- "$name" || return 1
    fi
    [ -O "$name" ] && [ ! -L "$name" ] || return 1
    chmod u+rwx "$name" || return 1
  fi
  [ ! -L "$name" ] && [ -r "$name" ] && [ -w "$name" ] && [ -x "$name" ]
}

internal_dir /data && cd -P /data || exit 1
for parent in media 0; do
  prepare_dir "$parent" parent && cd -P -- "$parent" || exit 1
done
[ "$(pwd -P)" = /data/media/0 ] || exit 1
if [ ! -w . ]; then
  echo "[media] shared parent not writable; recording caches may not persist" >&2
fi

rc=0
for dir in models osm; do
  if prepare_dir "$dir" leaf; then
    echo "[media] $dir ready"
  else
    echo "[media] $dir unavailable: check path, mount and permissions" >&2
    rc=1
  fi
done
exit "$rc"
