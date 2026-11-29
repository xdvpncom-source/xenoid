#!/usr/bin/env bash
# Build /data/xenoid-rootfs.img and perform one explicit operation on the
# persistent /data/xenoid-data.img. The caller owns the Docker volume and keeps
# a crash-safe storage transaction in private instance state.
#
# Usage: make-rootfs-image.sh IMAGE VOLUME ROOTFS_MB DATA_BYTES ACTION EXPECTED_UUID TRANSACTION [LEGACY_VOLUME] [BACKUP_IMAGE] [BACKUP_UUID] [GOOGLE_PROVIDER] [EXPECTED_ROOTFS_UUID]
# ACTION is initialize, preserve, grow, or migrate. There is deliberately no
# implicit "missing means mkfs" fallback.
# Requires: docker, a Linux loop/ext4 mount, tar, and e2fsprogs on the engine host.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_IMAGE="${1:-xenoid/redroid:local}"
VOLUME="${2:-xenoid-data}"
SIZE_MB="${3:-3072}"
DATA_SIZE_BYTES="${4:-128000000000}"
DATA_ACTION="${5:-}"
EXPECTED_UUID="${6:--}"
STORAGE_TRANSACTION="${7:--}"
LEGACY_VOLUME="${8:--}"
BACKUP_IMAGE="${9:--}"
BACKUP_UUID="${10:--}"
GOOGLE_PROVIDER="${11:-none}"
EXPECTED_ROOTFS_UUID="${12:--}"
[[ "$DATA_ACTION" =~ ^(initialize|preserve|grow|migrate)$ ]] || { echo "explicit data action required" >&2; exit 2; }
[[ "$EXPECTED_UUID" == "-" || "$EXPECTED_UUID" =~ ^[0-9a-fA-F-]{36}$ ]] || { echo "invalid expected data UUID" >&2; exit 2; }
[[ "$STORAGE_TRANSACTION" == "-" || "$STORAGE_TRANSACTION" =~ ^[0-9a-f]{32}$ ]] || { echo "invalid storage transaction" >&2; exit 2; }
[[ "$LEGACY_VOLUME" == "-" || "$LEGACY_VOLUME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$ ]] || { echo "invalid legacy volume" >&2; exit 2; }
[[ "$BACKUP_IMAGE" == "-" || "$BACKUP_IMAGE" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ ]] || { echo "invalid backup image" >&2; exit 2; }
[[ "$BACKUP_UUID" == "-" || "$BACKUP_UUID" =~ ^[0-9a-fA-F-]{36}$ ]] || { echo "invalid backup UUID" >&2; exit 2; }
[[ "$EXPECTED_ROOTFS_UUID" == "-" || "$EXPECTED_ROOTFS_UUID" =~ ^[0-9a-fA-F-]{36}$ ]] || { echo "invalid expected rootfs UUID" >&2; exit 2; }
[[ "$VOLUME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$ ]] || { echo "invalid volume" >&2; exit 2; }
[[ "$GOOGLE_PROVIDER" == "none" || "$GOOGLE_PROVIDER" == "mindthegapps" || "$GOOGLE_PROVIDER" == "microg" ]] || { echo "invalid Google services provider" >&2; exit 2; }
[[ "$DATA_SIZE_BYTES" =~ ^[0-9]+$ ]] && (( DATA_SIZE_BYTES == 128000000000 )) || {
  echo "data image size must be the canonical 128000000000 bytes" >&2
  exit 2
}
[[ "$SIZE_MB" =~ ^[0-9]+$ ]] && (( SIZE_MB <= 3072 )) || {
  echo "rootfs capacity exceeds the 3 GiB limit" >&2
  exit 61
}
ENGINE_SSH="${XENOID_ENGINE_SSH:-}"
ENGINE_SSH_PORT="${XENOID_ENGINE_SSH_PORT:-}"
SSH=(ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new)
[[ -n "$ENGINE_SSH_PORT" ]] && SSH+=(-p "$ENGINE_SSH_PORT")

DOCKER=(docker)
docker_context="${XENOID_DOCKER_CONTEXT:-${DOCKER_CONTEXT:-}}"
COLIMA=()
if [[ -z "$ENGINE_SSH" && "$(uname -s)" == Darwin ]]; then
  [[ "${XENOID_RUNTIME_BACKEND:-colima-docker}" != linux-docker ]] || {
    echo 'Linux Docker storage requires its engine-host transport' >&2; exit 2;
  }
  [[ -n "$docker_context" ]] || docker_context="$(docker context show)"
  case "$docker_context" in
    colima) profile=default ;;
    colima-*) profile="${docker_context#colima-}" ;;
    *) echo 'cannot resolve a Colima profile for the selected Docker context' >&2; exit 2 ;;
  esac
  [[ "$profile" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$ && "${XENOID_COLIMA_PROFILE:-$profile}" == "$profile" ]] || {
    echo 'Colima profile differs from the selected Docker context' >&2; exit 2;
  }
  COLIMA=(colima -p "$profile" ssh --)
fi
[[ -z "$docker_context" ]] || DOCKER+=(--context "$docker_context")

host_sh() {
  host_sh_stdin "$1" </dev/null
}
host_sh_stdin() {
  if [[ -n "$ENGINE_SSH" ]]; then
    # SSH passes a command string to the remote shell. Quote it independently
    # of the tar stream carried over the connection's stdin.
    local script
    script="$(python3 -c 'import shlex,sys; print(shlex.quote(sys.argv[1]))' "$1")"
    "${SSH[@]}" "$ENGINE_SSH" "sudo -n sh -c $script"
  elif [[ -n "${COLIMA[0]:-}" ]]; then
    "${COLIMA[@]}" sudo -n sh -c "$1"
  else
    sudo -n sh -c "$1"
  fi
}
safe_path() {
  [[ "$1" =~ ^/[A-Za-z0-9._/-]+$ && "$1" != *"/../"* && "$1" != */.. ]]
}

VOL_PATH="$("${DOCKER[@]}" volume inspect "$VOLUME" --format '{{.Mountpoint}}')"
safe_path "$VOL_PATH" || { echo "cannot resolve safe Docker volume $VOLUME" >&2; exit 1; }

digest="$("${DOCKER[@]}" image inspect "$SRC_IMAGE" --format '{{.Id}}')"
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "image $SRC_IMAGE has invalid immutable identity" >&2; exit 1; }
SCRIPT_SHA256="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$0")"
E2FSPROGS_IDENTITY="$(host_sh "mkfs.ext4 -V 2>&1 | tr '\\n' ' '")"
ROOTFS_SOURCE_SHA256="$(python3 -c 'import hashlib,json,sys; print(hashlib.sha256(json.dumps({"runtimeImageId":sys.argv[1],"recipeSha256":sys.argv[2],"rootfsSizeMiB":int(sys.argv[3]),"googleProvider":sys.argv[4],"e2fsprogs":sys.argv[5]},sort_keys=True,separators=(",",":")).encode("ascii")).hexdigest())' "$digest" "$SCRIPT_SHA256" "$SIZE_MB" "$GOOGLE_PROVIDER" "$E2FSPROGS_IDENTITY")"
ROOTFS_SOURCE_UUID="$(python3 -c 'import sys,uuid; print(uuid.uuid5(uuid.UUID("542fba76-f57d-5f23-8a61-9b5d02a9f38c"),sys.argv[1]))' "$ROOTFS_SOURCE_SHA256")"
ROOTFS_PUBLISH_UUID="$ROOTFS_SOURCE_UUID"
if [[ "$EXPECTED_ROOTFS_UUID" != "-" ]]; then
  ROOTFS_PUBLISH_UUID="$(printf '%s' "$EXPECTED_ROOTFS_UUID" | tr 'A-F' 'a-f')"
fi
cur="$(host_sh "cat '$VOL_PATH/xenoid-rootfs.img.source.sha256' 2>/dev/null" || true)"
rootfs_uuid="$(host_sh "blkid -p -s UUID -o value -- '$VOL_PATH/xenoid-rootfs.img' 2>/dev/null | tr A-F a-f" || true)"
rootfs_current() {
  host_sh "$(cat <<EOF
set -eu
image='$VOL_PATH/xenoid-rootfs.img'
marker='$VOL_PATH/xenoid-rootfs.img.source.sha256'
expected=$((SIZE_MB * 1024 * 1024))
[ -f "\$marker" ] && [ ! -L "\$marker" ] && [ "\$(stat -c %u -- "\$marker")" -eq 0 ] || exit 1
[ -f "\$image" ] && [ ! -L "\$image" ] && [ -s "\$image" ] || exit 1
[ "\$(blkid -p -s TYPE -o value -- "\$image" 2>/dev/null)" = ext4 ]
[ "\$(stat -c %s -- "\$image")" -eq "\$expected" ]
set -- \$(tune2fs -l "\$image" 2>/dev/null | awk -F: '
  /Block count:/ { gsub(/[[:space:]]/, "", \$2); blocks=\$2 }
  /Block size:/ { gsub(/[[:space:]]/, "", \$2); size=\$2 }
  END { print blocks, size }
')
[ "\$#" -eq 2 ] && [ "\$((\$1 * \$2))" -eq "\$expected" ]
EOF
)" >/dev/null 2>&1
}
if [[ "$cur" == "$ROOTFS_SOURCE_SHA256" && "$rootfs_uuid" == "$ROOTFS_PUBLISH_UUID" ]] && rootfs_current; then
  echo "rootfs image current ($ROOTFS_SOURCE_SHA256)"
else
  echo "building rootfs image from immutable source ($ROOTFS_SOURCE_SHA256)"
  docker_root="$("${DOCKER[@]}" info --format '{{.DockerRootDir}}')"
  safe_path "$docker_root" || {
    echo "Docker root directory is unsafe" >&2
    exit 1
  }
  scratch_root="$docker_root/xenoid-rootfs-work"
  work_dir="$(host_sh "$(cat <<EOF
set -eu
root='$scratch_root'
if [ -e "\$root" ]; then
  [ -d "\$root" ] && [ ! -L "\$root" ] && [ "\$(stat -c %u -- "\$root")" -eq 0 ] || exit 1
else
  mkdir -m 0700 -- "\$root"
fi
chmod 0700 -- "\$root"
mktemp -d -- '$scratch_root/${VOLUME}-${STORAGE_TRANSACTION}.XXXXXXXX'
EOF
)")"
  [[ "$work_dir" == "$scratch_root/${VOLUME}-${STORAGE_TRANSACTION}."* && "${work_dir##*.}" =~ ^[A-Za-z0-9]{8}$ ]] && safe_path "$work_dir" || {
    echo 'cannot resolve invocation-private rootfs mount directory' >&2; exit 1;
  }
  rootfs_new="$VOL_PATH/.xenoid-rootfs.img.${work_dir##*.}"
  cid=""
  cleanup_rootfs_build() {
    if [[ -n "${cid:-}" ]]; then
      "${DOCKER[@]}" rm -f "$cid" >/dev/null 2>&1 || true
    fi
    host_sh "if mountpoint -q -- '$work_dir'; then umount -- '$work_dir' || exit; fi; rmdir -- '$work_dir'; rm -f -- '$rootfs_new'" >/dev/null 2>&1 || true
  }
  trap cleanup_rootfs_build EXIT
  cid="$("${DOCKER[@]}" create --network none "$digest")"
  mount_and_extract="$(cat <<EOF
set -eu
export E2FSPROGS_FAKE_TIME=0 SOURCE_DATE_EPOCH=0
umask 077
destination='$work_dir'
[ ! -e '$rootfs_new' ] && [ ! -L '$rootfs_new' ]
mkfs.ext4 -q -F -U '$ROOTFS_SOURCE_UUID' '$rootfs_new' ${SIZE_MB}M
mount -t ext4 -o loop,nosuid,nodev,noexec,noatime,noinit_itable -- '$rootfs_new' "\$destination"
trap 'cd /; umount -- "\$destination"' EXIT
cd "\$destination"
tar --extract --numeric-owner --same-permissions --file -
rm -rf -- proc sys dev data mnt tmp run oldroot .dockerenv
mkdir -m 0755 -- proc sys dev data mnt tmp oldroot
mkdir -m 0755 -p -- xenoid
rm -f -- system/xbin/su
if [ '$GOOGLE_PROVIDER' = mindthegapps ]; then
  rm -rf -- system/system_ext/priv-app/Provision
  [ ! -e system/system_ext/priv-app/Provision ] ||
    { echo 'failed to remove conflicting AOSP Provision package' >&2; exit 61; }
fi
cd /
umount -- "\$destination"
trap - EXIT
EOF
)"
  "${DOCKER[@]}" export "$cid" | host_sh_stdin "$mount_and_extract"
  "${DOCKER[@]}" rm -f "$cid" >/dev/null 2>&1 || true
  cid=""
  host_sh "$(cat <<EOF
set -e
rootfs_stats="\$(tune2fs -l '$rootfs_new' 2>/dev/null | awk -F: '
  /Block count:/ { gsub(/[[:space:]]/, "", \$2); blocks=\$2 }
  /Free blocks:/ { gsub(/[[:space:]]/, "", \$2); free=\$2 }
  /Block size:/ { gsub(/[[:space:]]/, "", \$2); size=\$2 }
  END { print blocks, free, size }
')"
set -- \$rootfs_stats
[ "\$#" -eq 3 ] || { echo 'cannot inspect generated rootfs capacity' >&2; exit 61; }
free_bytes=\$((\$2 * \$3))
[ "\$free_bytes" -ge \$((128 * 1024 * 1024)) ] ||
  { echo 'generated rootfs has less than 128 MiB free' >&2; exit 61; }
if [ '$ROOTFS_SOURCE_UUID' != '$ROOTFS_PUBLISH_UUID' ]; then
  tune2fs -U '$ROOTFS_PUBLISH_UUID' '$rootfs_new' >/dev/null ||
    { echo 'cannot retarget staged rootfs identity' >&2; exit 60; }
fi
[ "\$(blkid -p -s UUID -o value -- '$rootfs_new' | tr A-F a-f)" = '$ROOTFS_PUBLISH_UUID' ] ||
  { echo 'staged rootfs identity verification failed' >&2; exit 60; }
rootfs_backup='$VOL_PATH/xenoid-rootfs.img.pre-source-$STORAGE_TRANSACTION'
if [ -e '$VOL_PATH/xenoid-rootfs.img' ]; then
  [ -f '$VOL_PATH/xenoid-rootfs.img' ] && [ ! -L '$VOL_PATH/xenoid-rootfs.img' ] &&
    [ "\$(blkid -p -s TYPE -o value -- '$VOL_PATH/xenoid-rootfs.img' 2>/dev/null)" = ext4 ] ||
    { echo 'existing rootfs image is invalid' >&2; exit 41; }
  [ '$STORAGE_TRANSACTION' != - ] ||
    { echo 'rootfs replacement requires a storage transaction' >&2; exit 43; }
  if [ -e "\$rootfs_backup" ]; then
    [ -f "\$rootfs_backup" ] && [ ! -L "\$rootfs_backup" ] &&
      [ "\$(blkid -p -s TYPE -o value -- "\$rootfs_backup" 2>/dev/null)" = ext4 ] ||
      { echo 'rootfs backup is invalid' >&2; exit 41; }
    rm -- '$VOL_PATH/xenoid-rootfs.img'
  else
    mv '$VOL_PATH/xenoid-rootfs.img' "\$rootfs_backup"
  fi
  sync -f '$VOL_PATH'
fi
mv '$rootfs_new' '$VOL_PATH/xenoid-rootfs.img'
printf '%s' '$digest' > '$VOL_PATH/.xenoid-rootfs.img.sha256.$$'
chmod 0644 '$VOL_PATH/.xenoid-rootfs.img.sha256.$$'
mv '$VOL_PATH/.xenoid-rootfs.img.sha256.$$' '$VOL_PATH/xenoid-rootfs.img.sha256'
printf '%s' '$ROOTFS_SOURCE_SHA256' > '$VOL_PATH/.xenoid-rootfs.img.source.sha256.$$'
chmod 0644 '$VOL_PATH/.xenoid-rootfs.img.source.sha256.$$'
mv '$VOL_PATH/.xenoid-rootfs.img.source.sha256.$$' '$VOL_PATH/xenoid-rootfs.img.source.sha256'
sync -f '$VOL_PATH'
EOF
)"
  cleanup_rootfs_build
  trap - EXIT
  echo "rootfs image rebuilt"
fi

ROOTFS_INFO="$(host_sh "$(cat <<EOF
set -eu
rootfs='$VOL_PATH/xenoid-rootfs.img'
[ -f "\$rootfs" ] && [ ! -L "\$rootfs" ] && [ -s "\$rootfs" ] &&
  [ "\$(blkid -p -s TYPE -o value -- "\$rootfs" 2>/dev/null)" = ext4 ] ||
  { echo 'rootfs image missing or invalid' >&2; exit 41; }
actual="\$(blkid -p -s UUID -o value -- "\$rootfs" | tr A-F a-f)"
[ "\$actual" = '$ROOTFS_PUBLISH_UUID' ] ||
  { echo 'rootfs image UUID mismatch' >&2; exit 42; }
marker='$VOL_PATH/xenoid-rootfs.img.source.sha256'
[ -f "\$marker" ] && [ ! -L "\$marker" ] &&
  [ "\$(stat -c %u -- "\$marker")" = 0 ] ||
  { echo 'rootfs source marker is unsafe' >&2; exit 41; }
[ "\$(cat '$VOL_PATH/xenoid-rootfs.img.source.sha256' 2>/dev/null)" = '$ROOTFS_SOURCE_SHA256' ] ||
  { echo 'rootfs source marker mismatch' >&2; exit 41; }
printf 'XENOID_ROOTFS_UUID=%s\n' "\$actual"
printf 'XENOID_ROOTFS_SOURCE_SHA256=%s\n' '$ROOTFS_SOURCE_SHA256'
printf 'XENOID_ROOTFS_LOGICAL_SIZE=%s\n' "\$(stat -c %s -- "\$rootfs")"
backup='$VOL_PATH/xenoid-rootfs.img.pre-source-$STORAGE_TRANSACTION'
if [ '$STORAGE_TRANSACTION' != - ] && [ -e "\$backup" ]; then
  [ -f "\$backup" ] && [ ! -L "\$backup" ] && [ -s "\$backup" ] &&
    [ "\$(blkid -p -s TYPE -o value -- "\$backup" 2>/dev/null)" = ext4 ] ||
    { echo 'rootfs backup is invalid' >&2; exit 41; }
  printf 'XENOID_ROOTFS_BACKUP_IMAGE=%s\n' 'xenoid-rootfs.img.pre-source-$STORAGE_TRANSACTION'
  printf 'XENOID_ROOTFS_BACKUP_UUID=%s\n' "\$(blkid -p -s UUID -o value -- "\$backup" | tr A-F a-f)"
  printf 'XENOID_ROOTFS_BACKUP_SIZE=%s\n' "\$(stat -c %s -- "\$backup")"
fi
EOF
)")"

DATA_PATH="$VOL_PATH/xenoid-data.img"
SOURCE_VOL_PATH=""
if [[ "$DATA_ACTION" == "migrate" ]]; then
  [[ "$LEGACY_VOLUME" != "-" ]] || { echo "legacy volume required for migrate" >&2; exit 2; }
  SOURCE_VOL_PATH="$("${DOCKER[@]}" volume inspect "$LEGACY_VOLUME" --format '{{.Mountpoint}}')"
  safe_path "$SOURCE_VOL_PATH" || { echo "cannot resolve safe legacy Docker volume" >&2; exit 1; }
fi

IFS= read -r -d '' data_program <<EOF || true
set -eu
target='$DATA_PATH'
tmp='$VOL_PATH/.xenoid-data.img.$STORAGE_TRANSACTION.new'
action='$DATA_ACTION'
expected_uuid='$EXPECTED_UUID'
legacy_volume_path='$SOURCE_VOL_PATH'
backup_image='$BACKUP_IMAGE'
backup_uuid='$BACKUP_UUID'
volume_path='$VOL_PATH'
data_size_bytes='$DATA_SIZE_BYTES'

lower_uuid() { printf '%s' "\$1" | tr 'A-F' 'a-f'; }
valid_image() {
  [ -f "\$1" ] && [ ! -L "\$1" ] && [ -s "\$1" ] &&
    [ "\$(blkid -p -s TYPE -o value -- "\$1" 2>/dev/null)" = ext4 ]
}
image_uuid() { blkid -p -s UUID -o value -- "\$1" | tr 'A-F' 'a-f'; }
logical_size() { stat -c %s -- "\$1"; }
filesystem_size() {
  set -- \$(tune2fs -l "\$1" 2>/dev/null | awk -F: '
    /Block count:/ { gsub(/[[:space:]]/, "", \$2); blocks=\$2 }
    /Block size:/ { gsub(/[[:space:]]/, "", \$2); size=\$2 }
    END { print blocks, size }
  ')
  [ "\$#" -eq 2 ] && [ "\$1" -gt 0 ] && [ "\$2" -gt 0 ] || return 1
  printf '%s\n' "\$((\$1 * \$2))"
}
backing_guard() {
  set -- \$(df -B1 --output=avail "\$volume_path" | awk 'NR==2 {print \$1}')
  [ "\$#" -eq 1 ] && [ "\$1" -ge 536870912 ] ||
    { echo 'Docker backing filesystem lacks 512 MiB for ext4 metadata' >&2; exit 62; }
}
emit() {
  emitted_image="\$1"
  logical="\$(logical_size "\$emitted_image")"
  filesystem="\$(filesystem_size "\$emitted_image")"
  allocated="\$(( \$(stat -c %b -- "\$emitted_image") * 512 ))"
  set -- \$(df -B1 --output=size,avail "\$volume_path" | awk 'NR==2 {print \$1, \$2}')
  [ "\$#" -eq 2 ] || { echo 'cannot inspect Docker backing filesystem' >&2; exit 58; }
  printf 'XENOID_DATA_UUID=%s\n' "\$(image_uuid "\$emitted_image")"
  printf 'XENOID_DATA_LOGICAL_SIZE=%s\n' "\$logical"
  printf 'XENOID_DATA_FILESYSTEM_SIZE=%s\n' "\$filesystem"
  printf 'XENOID_DATA_ALLOCATED_SIZE=%s\n' "\$allocated"
  printf 'XENOID_DATA_BACKING_TOTAL=%s\n' "\$1"
  printf 'XENOID_DATA_BACKING_AVAILABLE=%s\n' "\$2"
}
grow_image() {
  image="\$1"
  required_uuid="\$2"
  valid_image "\$image" || { echo 'grow target is not ext4' >&2; exit 58; }
  actual_uuid="\$(image_uuid "\$image")"
  [ "\$actual_uuid" = "\$(lower_uuid "\$required_uuid")" ] ||
    { echo 'grow target UUID mismatch' >&2; exit 42; }
  logical="\$(logical_size "\$image")"
  filesystem="\$(filesystem_size "\$image")"
  [ "\$logical" -le "\$data_size_bytes" ] && [ "\$filesystem" -le "\$logical" ] ||
    { echo 'refusing to shrink oversized or invalid data image' >&2; exit 58; }
  backing_guard
  if [ "\$logical" -lt "\$data_size_bytes" ]; then
    truncate -s "\$data_size_bytes" "\$image"
    sync -f "\$image"
  fi
  set +e
  e2fsck -pf "\$image"
  fsck_status=\$?
  set -e
  [ "\$fsck_status" -le 1 ] ||
    { echo 'data image e2fsck failed' >&2; exit 59; }
  resize2fs "\$image" >/dev/null ||
    { echo 'data image resize2fs failed' >&2; exit 60; }
  sync -f "\$image"
  [ "\$(image_uuid "\$image")" = "\$actual_uuid" ] &&
    [ "\$(logical_size "\$image")" -eq "\$data_size_bytes" ] &&
    [ "\$(filesystem_size "\$image")" -eq "\$data_size_bytes" ] ||
    { echo 'grown data image geometry verification failed' >&2; exit 60; }
}

case "\$action" in
  preserve)
    valid_image "\$target" || { echo 'persistent data image missing or invalid' >&2; exit 41; }
    actual="\$(image_uuid "\$target")"
    [ "\$expected_uuid" != - ] && [ "\$actual" = "\$(lower_uuid "\$expected_uuid")" ] ||
      { echo 'persistent data image UUID mismatch' >&2; exit 42; }
    [ "\$(logical_size "\$target")" -eq "\$data_size_bytes" ] &&
      [ "\$(filesystem_size "\$target")" -eq "\$data_size_bytes" ] ||
      { echo 'persistent data image requires explicit growth' >&2; exit 58; }
    emit "\$target"
    ;;
  grow)
    [ '$STORAGE_TRANSACTION' != - ] && [ "\$expected_uuid" != - ] ||
      { echo 'grow transaction and UUID are required' >&2; exit 43; }
    grow_image "\$target" "\$expected_uuid"
    emit "\$target"
    ;;
  initialize)
    [ '$STORAGE_TRANSACTION' != - ] || { echo 'storage transaction required' >&2; exit 43; }
    if valid_image "\$target"; then
      grow_image "\$target" "\$(image_uuid "\$target")"
      emit "\$target"
      exit 0
    fi
    [ ! -e "\$target" ] || { echo 'refusing to replace invalid data image' >&2; exit 44; }
    for candidate in "\$volume_path"/.xenoid-data.img.*.new; do
      [ ! -e "\$candidate" ] || [ "\$candidate" = "\$tmp" ] ||
        { echo 'unexpected data-image transaction file' >&2; exit 45; }
    done
    if [ -e "\$tmp" ] && ! valid_image "\$tmp"; then
      rm -f -- "\$tmp"
    fi
    if [ ! -e "\$tmp" ]; then
      backing_guard
      (umask 077; set -C; : > "\$tmp") ||
        { echo 'cannot exclusively create staged data image' >&2; exit 45; }
      truncate -s "\$data_size_bytes" "\$tmp"
      # A newly created sparse file reads as zero. Preserve those holes instead
      # of allocating the journal and inode tables just to write zero bytes.
      if mkfs.ext4 -n -q -F -E assume_storage_prezeroed=1 "\$tmp" >/dev/null 2>&1; then
        set -- -E assume_storage_prezeroed=1
      else
        set --
      fi
      if [ "\$expected_uuid" = - ]; then
        mkfs.ext4 -q -F "\$@" "\$tmp"
      else
        mkfs.ext4 -q -F "\$@" -U "\$(lower_uuid "\$expected_uuid")" "\$tmp"
      fi ||
        { echo 'mkfs.ext4 failed, possibly due to backing storage exhaustion' >&2; exit 62; }
      sync -f "\$tmp"
    fi
    valid_image "\$tmp" || { echo 'initialized data image is invalid' >&2; exit 46; }
    grow_image "\$tmp" "\$(image_uuid "\$tmp")"
    mv -- "\$tmp" "\$target"
    sync -f "\$volume_path"
    emit "\$target"
    ;;
  migrate)
    [ '$STORAGE_TRANSACTION' != - ] || { echo 'storage transaction required' >&2; exit 47; }
    source="\$legacy_volume_path/xenoid-data.img"
    valid_image "\$source" || { echo 'legacy data image missing or invalid' >&2; exit 48; }
    source_uuid="\$(image_uuid "\$source")"
    [ "\$expected_uuid" != - ] && [ "\$source_uuid" = "\$(lower_uuid "\$expected_uuid")" ] ||
      { echo 'legacy data image UUID mismatch' >&2; exit 49; }
    [ "\$(logical_size "\$source")" -le "\$data_size_bytes" ] &&
      [ "\$(filesystem_size "\$source")" -le "\$(logical_size "\$source")" ] ||
      { echo 'legacy data image exceeds canonical capacity' >&2; exit 58; }
    if valid_image "\$target" && [ "\$(image_uuid "\$target")" = "\$source_uuid" ]; then
      grow_image "\$target" "\$source_uuid"
      emit "\$target"
      exit 0
    fi
    if [ -e "\$target" ]; then
      valid_image "\$target" || { echo 'target data image is invalid' >&2; exit 50; }
      [ "\$backup_image" != - ] && [ "\$backup_uuid" != - ] ||
        { echo 'target backup identity required' >&2; exit 51; }
      backup="\$volume_path/\$backup_image"
      if [ -e "\$backup" ]; then
        valid_image "\$backup" && [ "\$(image_uuid "\$backup")" = "\$(lower_uuid "\$backup_uuid")" ] ||
          { echo 'target backup identity mismatch' >&2; exit 52; }
        { echo 'target and backup both exist' >&2; exit 53; }
      fi
      [ "\$(image_uuid "\$target")" = "\$(lower_uuid "\$backup_uuid")" ] ||
        { echo 'target data image changed before backup' >&2; exit 54; }
      mv -- "\$target" "\$backup"
      sync -f "\$volume_path"
    elif [ "\$backup_image" != - ]; then
      backup="\$volume_path/\$backup_image"
      valid_image "\$backup" && [ "\$(image_uuid "\$backup")" = "\$(lower_uuid "\$backup_uuid")" ] ||
        { echo 'pending target backup is missing or invalid' >&2; exit 55; }
    fi
    for candidate in "\$volume_path"/.xenoid-data.img.*.new; do
      [ ! -e "\$candidate" ] || [ "\$candidate" = "\$tmp" ] ||
        { echo 'unexpected data-image transaction file' >&2; exit 56; }
    done
    if [ -e "\$tmp" ] && { ! valid_image "\$tmp" || [ "\$(image_uuid "\$tmp")" != "\$source_uuid" ]; }; then
      rm -f -- "\$tmp"
    fi
    if [ ! -e "\$tmp" ]; then
      backing_guard
      cp --sparse=always -- "\$source" "\$tmp" ||
        { echo 'sparse legacy copy failed due to backing storage exhaustion' >&2; exit 62; }
      sync -f "\$tmp"
    fi
    valid_image "\$tmp" && [ "\$(image_uuid "\$tmp")" = "\$source_uuid" ] ||
      { echo 'copied legacy data image is invalid' >&2; exit 57; }
    grow_image "\$tmp" "\$source_uuid"
    mv -- "\$tmp" "\$target"
    sync -f "\$volume_path"
    emit "\$target"
    ;;
esac
EOF
data_info="$(host_sh "$data_program")"
printf '%s\n' "$ROOTFS_INFO"
printf '%s\n' "$data_info"
echo "OK rootfs=$VOL_PATH/xenoid-rootfs.img data=$DATA_PATH action=$DATA_ACTION"
