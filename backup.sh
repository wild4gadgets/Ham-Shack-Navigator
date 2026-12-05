#!/usr/bin/env bash
# Encrypted backup / restore of all Ham Shack Navigator configuration.
#
#   ./backup.sh backup            # prompts for location (default: ~) and password
#   ./backup.sh restore [file]    # prompts for file and password, confirms before overwriting
set -euo pipefail

CONTAINER="ham-shack-navigator-app"
EXT=".hsnbak"
MIN_PW=8

die() { echo "Error: $*" >&2; exit 1; }

require_container() {
  docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null | grep -q true \
    || die "container $CONTAINER is not running (start it with: docker compose up -d)"
}

expand_path() { local p="$1"; echo "${p/#\~/$HOME}"; }

do_backup() {
  require_container
  local name="ham-shack-navigator-backup-$(date +%m%d%y)${EXT}"
  local dest
  read -e -r -p "Save backup to [$HOME]: " dest
  dest="$(expand_path "${dest:-$HOME}")"
  if [[ -d "$dest" ]]; then
    dest="${dest%/}/$name"
  fi
  [[ -d "$(dirname "$dest")" ]] || die "directory $(dirname "$dest") does not exist"
  if [[ -e "$dest" ]]; then
    local ow
    read -r -p "$dest already exists. Overwrite? [y/N]: " ow
    [[ "$ow" =~ ^[Yy]$ ]] || { echo "Cancelled."; exit 0; }
  fi

  local pw pw2
  read -r -s -p "Backup password (min $MIN_PW chars): " pw; echo
  (( ${#pw} >= MIN_PW )) || die "password must be at least $MIN_PW characters"
  read -r -s -p "Confirm password: " pw2; echo
  [[ "$pw" == "$pw2" ]] || die "passwords do not match"

  local tmp="${dest}.partial"
  ( umask 077
    HSN_BACKUP_PASSWORD="$pw" docker exec -i -e HSN_BACKUP_PASSWORD "$CONTAINER" \
      python backup_cli.py export > "$tmp" ) || { rm -f "$tmp"; die "backup failed"; }
  mv -f "$tmp" "$dest"
  chmod 600 "$dest"
  echo "Backup saved to $dest"
  echo "Keep the password safe; the backup cannot be restored without it."
}

do_restore() {
  require_container
  local file="${1:-}"
  if [[ -z "$file" ]]; then
    read -e -r -p "Backup file to restore (e.g. $HOME/ham-shack-navigator-backup-MMDDYY${EXT}): " file
  fi
  file="$(expand_path "$file")"
  [[ -f "$file" ]] || die "file not found: $file"

  local pw
  read -r -s -p "Decryption password: " pw; echo
  export HSN_BACKUP_PASSWORD="$pw"

  echo "Checking backup..."
  docker exec -i -e HSN_BACKUP_PASSWORD "$CONTAINER" python backup_cli.py inspect < "$file" \
    || exit 1

  echo
  echo "WARNING: this permanently OVERWRITES all current settings, API keys, users,"
  echo "devices, workflows and schedules on this server. Event history is kept."
  local answer
  read -r -p "Type 'yes' to restore this backup: " answer
  [[ "$answer" == "yes" ]] || { echo "Cancelled. Nothing was changed."; exit 0; }

  docker exec -i -e HSN_BACKUP_PASSWORD "$CONTAINER" python backup_cli.py restore < "$file" \
    || exit 1
  unset HSN_BACKUP_PASSWORD

  echo "Restarting $CONTAINER to load the restored configuration..."
  docker restart "$CONTAINER" > /dev/null
  echo "Restore complete."
}

case "${1:-}" in
  backup)  do_backup ;;
  restore) shift; do_restore "${1:-}" ;;
  *) echo "usage: $0 backup | restore [file]" >&2; exit 1 ;;
esac
