#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
set -euo pipefail
readonly non_owner_write_mask=022
umask 022

usage() {
    printf 'Usage: sudo bash deploy/install.sh [--profile PATH] [--camera] [--start]\n'
}

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

require_secure_directory() {
    local directory=$1 ownership owner mode
    [[ ! -L "$directory" && -d "$directory" ]] || fail "Expected a real directory: $directory"
    ownership=$(stat -c '%u %a' -- "$directory") || fail "Could not inspect directory: $directory"
    read -r owner mode <<< "$ownership"
    if [[ $owner != 0 ]] || (( (8#$mode & non_owner_write_mask) != 0 )); then
        fail "Directory must be owned by root and writable only by root: $directory"
    fi
}

parse_options() {
    while (($#)); do
        case "$1" in
            --profile)
                [[ $# -ge 2 && -n "$2" ]] || fail '--profile requires a path'
                profile=$2
                shift 2
                ;;
            --camera) camera=true; shift ;;
            --start) start=true; shift ;;
            -h|--help) usage; exit 0 ;;
            *) usage >&2; exit 2 ;;
        esac
    done
}

lock_install_directory() {
    # Lock the trusted installation directory across builds and promotion.
    require_secure_directory /
    require_secure_directory /opt
    if [[ ! -e "$app" && ! -L "$app" ]]; then
        mkdir -m 0755 -- "$app" || [[ -d "$app" ]]
    fi
    require_secure_directory "$app"
    exec 9<"$app"
    flock -x 9
}

check_install_inputs() {
    if [[ -n "$profile" ]]; then
        [[ -f "$profile" && -r "$profile" ]] || fail 'The profile source must be a readable file'
    else
        [[ -f "$profile_path" && ! -L "$profile_path" ]] || fail 'The first install requires --profile'
    fi
    if "$camera"; then
        [[ -x /usr/bin/ustreamer ]] || fail 'Install the ustreamer package before using --camera'
        units+=(smartfire-camera.service)
    fi
}

provision_accounts() {
    local group user
    for group in smartfire smartfire-web smartfire-camera smartfire-cmd spi gpio video; do
        getent group "$group" >/dev/null || groupadd --system "$group"
    done
    for user in smartfire smartfire-web smartfire-camera; do
        id -u "$user" >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin --gid "$user" "$user"
    done
}

cleanup() {
    if [[ -n "$previous" && -d "$previous/venv" && ! -e "$venv" && ! -L "$venv" ]]; then
        mv -T -- "$previous/venv" "$venv" || printf 'Previous environment is at %s\n' "$previous/venv" >&2
    fi
    if [[ -n "$previous" ]]; then
        rmdir -- "$previous" 2>/dev/null || true
    fi
    if [[ -n "$new_venv" && $(readlink -- "$venv") != "${new_venv##*/}" ]]; then
        rm -rf -- "$new_venv"
    fi
    rm -rf -- "$work"
    if [[ -n "$profile_tmp" ]]; then
        rm -f -- "$profile_tmp"
    fi
}

build_environment() {
    local -a wheels
    # Keep build products out of the checkout. The Pi's apt packages supply the
    # build tools as well as the hardware bindings.
    install -d "$work/source"
    cp -- "$repo/pyproject.toml" "$repo/LICENSE.txt" "$work/source/"
    cp -R -- "$repo/src" "$work/source/src"
    new_venv=$(mktemp -d "$app/.venv.XXXXXXXX")
    /usr/bin/python3 -m venv --system-site-packages "$new_venv"
    "$new_venv/bin/python" -m pip wheel --no-deps --no-index --no-build-isolation --wheel-dir "$work" "$work/source"
    wheels=("$work"/smartfire-*.whl)
    "$new_venv/bin/python" -m pip install --no-deps --no-index --force-reinstall "${wheels[@]}"
    chmod 0755 -- "$new_venv"
    ln -s -- "${new_venv##*/}" "$work/venv"
}

install_example() {
    local name=$1 group=$2
    local destination=$config/$name
    if [[ ! -e "$destination" && ! -L "$destination" ]]; then
        install -o root -g "$group" -m 0640 "$repo/deploy/$name.example" "$destination"
    fi
}

install_profile() {
    if [[ -n "$profile" ]]; then
        profile_tmp=$(mktemp "$config/.profile.XXXXXXXX")
        install -o smartfire -g smartfire -m 0600 -- "$profile" "$profile_tmp" 2>/dev/null ||
            fail 'Could not copy the profile'
        mv -fT -- "$profile_tmp" "$profile_path"
        profile_tmp=''
    fi
    chown smartfire:smartfire "$profile_path"
    chmod 0600 "$profile_path"
}

install_units() {
    install -o root -g root -m 0644 "$repo"/deploy/systemd/*.service /etc/systemd/system/
    install -d -o root -g root -m 0755 /etc/tmpfiles.d
    install -o root -g root -m 0644 "$repo/deploy/tmpfiles.d/smartfire-radio.conf" /etc/tmpfiles.d/
    systemd-tmpfiles --create smartfire-radio.conf
}

promote_environment() {
    # Keep generated entry-point shebangs and running processes on their original
    # environment paths. The stable symlink is replaced with a single rename.
    if [[ ! -L "$venv" && -e "$venv" ]]; then
        [[ -d "$venv" ]] || fail 'The existing venv path is not a directory or symlink'
        previous=$(mktemp -d "$app/.previous.XXXXXXXX")
        mv -T -- "$venv" "$previous/venv"
    fi
    mv -Tf -- "$work/venv" "$venv"
}

profile=''
camera=false
start=false
parse_options "$@"

[[ $EUID == 0 ]] || fail 'Run this installer as root'
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
app=/opt/smartfire
config=/etc/smartfire
profile_path=$config/profile.json
venv=$app/venv
units=(smartfire-radiod.service smartfire-web.service)

lock_install_directory
check_install_inputs
provision_accounts

install -d -o root -g root -m 0755 "$config"
work=$(mktemp -d "$app/.install.XXXXXXXX")
new_venv=''
previous=''
profile_tmp=''
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

build_environment
install_example radiod.toml smartfire
install_example web.toml smartfire-web
install_profile
install_units
promote_environment

systemctl daemon-reload
systemctl enable "${units[@]}"
if "$start"; then
    systemctl start "${units[@]}"
fi
