#!/bin/sh
# install.sh - installs the compiled CloudinatorFTP build on Linux from the command line.
#
# Run it from the unpacked archive (nothing else is needed on the machine, not even Python):
#
#   tar xzf cloudinator-linux-x86_64.tar.gz && cd cloudinator-linux-x86_64
#   sudo ./install.sh                  system-wide: /opt/cloudinator + /usr/local/bin/cloudinator
#   ./install.sh                       for you only: ~/.local/share/cloudinator + ~/.local/bin
#   sudo ./install.sh --service        also a systemd service (runs as the user "cloudinator")
#   ./install.sh --uninstall           remove the command and the program, keep settings and data
#
# Afterwards `cloudinator` is a normal command: no argument opens the manage menu, `cloudinator
# start | stop | status | logs -f | help` work like ./manage.sh. No GUI is needed.
#
# This file is written to be read: everything it changes is listed under --help.

set -eu

MARK="cloudinator-install:"
# What the program creates next to itself when it runs. An upgrade moves these over to the new
# copy, and an install never copies them from the source folder (a folder that was run in must
# not leak its keys, database or certificates into an install). config.py is handled apart.
STATE_NAMES="__pycache__ db cache logs versions .manage_pids server_config.json storage_config.json"

say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() {
	printf 'error: %s\n' "$*" >&2
	exit 1
}

usage() {
	cat <<'EOF'
install.sh - install the compiled CloudinatorFTP build (Linux, command line only)

usage: ./install.sh [options]

  --prefix DIR        program folder. default: /opt/cloudinator (root) or
                      ~/.local/share/cloudinator (any other user)
  --bin-dir DIR       folder for the `cloudinator` command. default: /usr/local/bin (root)
                      or ~/.local/bin
  --service           (root) also write /etc/systemd/system/cloudinator.service and make the
                      service user own the program folder; it is NOT enabled or started
  --service-user U    the user the service runs as (implies --service); created as a system
                      user with a home folder if it does not exist. default: cloudinator
  --uninstall         remove the command, the service file and the program; settings and data
                      (db, logs, versions, server_config.json, config.py ...) are kept
  --purge             with --uninstall: delete the whole program folder, data included
  -y, --yes           do not ask questions
  -h, --help          this text

What it changes, and nothing else:
  * copies this folder to the program folder (an upgrade keeps db, cache, logs, versions,
    server_config.json, storage_config.json and config.py; a changed config.py of the new
    version is written next to yours as config.py.new)
  * writes one small script, `cloudinator`, into the bin folder (it only runs the program)
  * with --service: creates the service user if needed and writes the systemd unit
It never starts the server, never opens ports and never touches other files.
EOF
}

# ------------------------------------------------------------------------------- helpers

is_state() {
	for _s in $STATE_NAMES; do
		[ "$1" = "$_s" ] && return 0
	done
	return 1
}

abs_dir() {
	# the real, absolute path of a folder that may not exist yet (its parent has to)
	case "$1" in
	/*) _p=$1 ;;
	*) _p=$(pwd -P)/$1 ;;
	esac
	_parent=$(dirname "$_p")
	_base=$(basename "$_p")
	if [ -d "$_parent" ]; then
		printf '%s/%s\n' "$(cd "$_parent" && pwd -P)" "$_base"
	else
		printf '%s\n' "$_p"
	fi
}

ask() {
	[ "$YES" = 1 ] && return 0
	printf '%s [y/N] ' "$1"
	read -r _a || return 1
	case "$_a" in y | Y | yes | YES) return 0 ;; *) return 1 ;; esac
}

stop_running() {
	# best effort: a running copy must not be replaced under its own feet
	if [ -n "$SERVICE_LIVE" ] && command -v systemctl >/dev/null 2>&1; then
		if systemctl is-active --quiet cloudinator 2>/dev/null; then
			say "stopping the cloudinator service ..."
			systemctl stop cloudinator || warn "could not stop the cloudinator service"
		fi
	fi
	if [ -x "$PREFIX/cloudinator" ]; then
		"$PREFIX/cloudinator" stop >/dev/null 2>&1 || true
	fi
}

wrapper_prefix() {
	# the program folder a wrapper script written by this installer points at (empty if the
	# file is not one of ours)
	[ -f "$1" ] || return 0
	sed -n "s/^# $MARK //p" "$1" | head -n 1
}

# ------------------------------------------------------------------------------- options

PREFIX=""
BIN_DIR=""
SERVICE=0
SERVICE_USER=""
UNINSTALL=0
PURGE=0
YES=0

parse_args() {
	while [ $# -gt 0 ]; do
		case "$1" in
		--prefix)
			[ $# -ge 2 ] || die "--prefix needs a folder"
			PREFIX=$2
			shift
			;;
		--prefix=*) PREFIX=${1#--prefix=} ;;
		--bin-dir)
			[ $# -ge 2 ] || die "--bin-dir needs a folder"
			BIN_DIR=$2
			shift
			;;
		--bin-dir=*) BIN_DIR=${1#--bin-dir=} ;;
		--service) SERVICE=1 ;;
		--service-user)
			[ $# -ge 2 ] || die "--service-user needs a user name"
			SERVICE=1
			SERVICE_USER=$2
			shift
			;;
		--service-user=*)
			SERVICE=1
			SERVICE_USER=${1#--service-user=}
			;;
		--uninstall) UNINSTALL=1 ;;
		--purge) PURGE=1 ;;
		-y | --yes) YES=1 ;;
		-h | --help)
			usage
			exit 0
			;;
		*) die "unknown option: $1 (see --help)" ;;
		esac
		shift
	done
}

# ------------------------------------------------------------------------------- install

check_source() {
	[ "$(uname -s)" = "Linux" ] || die "this installer is for Linux (this is $(uname -s))"
	[ -f "$SELF_DIR/cloudinator" ] && [ -x "$SELF_DIR/cloudinator" ] ||
		die "$SELF_DIR/cloudinator is missing or not executable: run install.sh from the unpacked archive (chmod +x cloudinator if a tool dropped the permission bits)"
	if [ -f "$SELF_DIR/BUILD_INFO" ]; then
		want=$(sed -n 's/^arch=//p' "$SELF_DIR/BUILD_INFO" | head -n 1)
		have=$(uname -m)
		if [ -n "$want" ] && [ "$want" != "$have" ]; then
			die "this build is for $want but this machine is $have: use the archive built for $have"
		fi
	fi
}

install_service() {
	[ -n "$SERVICE_USER" ] || SERVICE_USER=cloudinator
	if ! id "$SERVICE_USER" >/dev/null 2>&1; then
		command -v useradd >/dev/null 2>&1 || die "useradd not found: create the user $SERVICE_USER yourself, then run again with --service-user $SERVICE_USER"
		shell=/usr/sbin/nologin
		[ -x "$shell" ] || shell=/bin/false
		say "creating the system user $SERVICE_USER ..."
		useradd --system --create-home --shell "$shell" "$SERVICE_USER"
	fi
	group=$(id -gn "$SERVICE_USER")
	# the program writes its database, keys, certificates and logs next to itself
	chown -R "$SERVICE_USER:$group" "$PREFIX"

	unit=/etc/systemd/system/cloudinator.service
	if [ -f "$unit" ] && ! grep -q "^# $MARK" "$unit"; then
		die "$unit exists and was not written by this installer: not touching it"
	fi
	mkdir -p /etc/systemd/system
	cat >"$unit" <<EOF
# $MARK $PREFIX
[Unit]
Description=CloudinatorFTP
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
WorkingDirectory=$PREFIX
ExecStart=$PREFIX/cloudinator run
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
	say "wrote $unit"
	if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
		systemctl daemon-reload || warn "systemctl daemon-reload failed"
	else
		warn "systemd is not running here: the unit file is written, enable it on the target machine"
	fi
}

do_install() {
	check_source
	[ "$SERVICE" = 0 ] || [ "$(id -u)" = 0 ] || die "--service needs root (run it with sudo)"
	[ -n "$PREFIX" ] || { [ "$(id -u)" = 0 ] && PREFIX=/opt/cloudinator || PREFIX=$HOME/.local/share/cloudinator; }
	[ -n "$BIN_DIR" ] || { [ "$(id -u)" = 0 ] && BIN_DIR=/usr/local/bin || BIN_DIR=$HOME/.local/bin; }
	PREFIX=$(abs_dir "$PREFIX")
	BIN_DIR=$(abs_dir "$BIN_DIR")
	[ "$PREFIX" != "$SELF_DIR" ] || die "the program folder is the folder this script is in; unpack the archive somewhere else, or pass --prefix"
	case "$PREFIX/" in "$SELF_DIR"/*) die "--prefix must not be inside $SELF_DIR" ;; esac
	case "$SELF_DIR/" in "$PREFIX"/*) die "this folder is inside the program folder $PREFIX: unpack the archive somewhere else" ;; esac

	upgrade=0
	if [ -e "$PREFIX" ] || [ -L "$PREFIX" ]; then
		if [ -f "$PREFIX/.installed" ]; then
			upgrade=1
		else
			die "$PREFIX exists and is not a CloudinatorFTP install made by this script: choose another --prefix"
		fi
	fi
	if [ -e "$BIN_DIR/cloudinator" ] || [ -L "$BIN_DIR/cloudinator" ]; then
		[ -n "$(wrapper_prefix "$BIN_DIR/cloudinator")" ] ||
			die "$BIN_DIR/cloudinator exists and is not ours: remove it or choose another --bin-dir"
	fi

	say "installing to $PREFIX (command: $BIN_DIR/cloudinator)"
	[ "$upgrade" = 1 ] && say "an install is already there: upgrading, keeping its settings and data"
	mkdir -p "$(dirname "$PREFIX")" "$BIN_DIR" || die "cannot create the folders (need sudo?)"
	stage=$PREFIX.new.$$
	rm -rf "$stage"
	mkdir "$stage" || die "cannot write next to $PREFIX (need sudo, or choose --prefix in your home)"
	trap 'rm -rf "$stage"' EXIT INT TERM

	for entry in "$SELF_DIR"/* "$SELF_DIR"/.[!.]*; do
		[ -e "$entry" ] || [ -L "$entry" ] || continue
		name=$(basename "$entry")
		if is_state "$name" || [ "$name" = ".installed" ]; then
			continue
		fi
		cp -a "$entry" "$stage/$name"
	done

	if [ "$upgrade" = 1 ]; then
		unit=/etc/systemd/system/cloudinator.service
		if [ -f "$unit" ] && grep -q "^# $MARK $PREFIX\$" "$unit"; then
			SERVICE_LIVE=1
		fi
		stop_running
		for name in $STATE_NAMES; do
			if [ -e "$PREFIX/$name" ] || [ -L "$PREFIX/$name" ]; then
				mv "$PREFIX/$name" "$stage/$name"
			fi
		done
		if [ -f "$PREFIX/config.py" ]; then
			if [ -f "$stage/config.py" ] && ! cmp -s "$PREFIX/config.py" "$stage/config.py"; then
				cp "$stage/config.py" "$stage/config.py.new"
				say "config.py: yours is kept; the new version's is $PREFIX/config.py.new (compare them)"
			fi
			cp -p "$PREFIX/config.py" "$stage/config.py"
		fi
		old=$PREFIX.old.$$
		mv "$PREFIX" "$old"
		mv "$stage" "$PREFIX"
		rm -rf "$old"
	else
		mv "$stage" "$PREFIX"
	fi
	trap - EXIT INT TERM
	printf '%s\n' "installed by install.sh from $SELF_DIR" >"$PREFIX/.installed"

	cat >"$BIN_DIR/cloudinator" <<EOF
#!/bin/sh
# $MARK $PREFIX
# Written by install.sh: runs the installed program. Remove it with: $PREFIX/install.sh --uninstall
exec "$PREFIX/cloudinator" "\$@"
EOF
	chmod 755 "$BIN_DIR/cloudinator"

	if [ "$SERVICE" = 1 ]; then
		install_service
	elif [ "$(id -u)" = 0 ]; then
		say "note: the program is owned by root and writes its data next to itself, so only root can run it; use --service (or --prefix in a user's home) for a normal user"
	fi

	say ""
	say "done."
	case ":$PATH:" in
	*":$BIN_DIR:"*) ;;
	*) say "note: $BIN_DIR is not in your PATH; add it (for example in ~/.profile) or call $BIN_DIR/cloudinator" ;;
	esac
	say "  cloudinator                open the manage menu (start / stop / status / logs ...)"
	say "  cloudinator start          start the server in the background"
	say "  cloudinator help           every command"
	if [ "$SERVICE" = 1 ]; then
		say "  systemctl enable --now cloudinator    start the service now and at every boot"
		say "  journalctl -u cloudinator -f          its log"
	fi
}

# ------------------------------------------------------------------------------- uninstall

do_uninstall() {
	[ "$(uname -s)" = "Linux" ] || die "this installer is for Linux"
	[ -n "$BIN_DIR" ] || { [ "$(id -u)" = 0 ] && BIN_DIR=/usr/local/bin || BIN_DIR=$HOME/.local/bin; }
	BIN_DIR=$(abs_dir "$BIN_DIR")
	if [ -z "$PREFIX" ]; then
		if [ -f "$SELF_DIR/.installed" ]; then
			PREFIX=$SELF_DIR
		else
			PREFIX=$(wrapper_prefix "$BIN_DIR/cloudinator")
		fi
	fi
	[ -n "$PREFIX" ] || die "cannot tell where it is installed: pass --prefix DIR (and --bin-dir DIR if you used one)"
	PREFIX=$(abs_dir "$PREFIX")
	[ -f "$PREFIX/.installed" ] ||
		die "$PREFIX is not a CloudinatorFTP install made by this script: nothing removed"

	if [ "$PURGE" = 1 ]; then
		ask "delete $PREFIX completely, including the database, keys, certificates, logs and settings?" || die "cancelled"
	else
		ask "remove CloudinatorFTP from $PREFIX (settings and data stay)?" || die "cancelled"
	fi

	unit=/etc/systemd/system/cloudinator.service
	SERVICE_LIVE=""
	if [ -f "$unit" ] && grep -q "^# $MARK $PREFIX\$" "$unit"; then
		SERVICE_LIVE=1
	fi
	stop_running
	if [ -n "$SERVICE_LIVE" ]; then
		if command -v systemctl >/dev/null 2>&1; then
			systemctl disable cloudinator >/dev/null 2>&1 || true
		fi
		rm -f "$unit"
		if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
			systemctl daemon-reload || true
		fi
		say "removed $unit"
	fi
	if [ "$(wrapper_prefix "$BIN_DIR/cloudinator")" = "$PREFIX" ]; then
		rm -f "$BIN_DIR/cloudinator"
		say "removed $BIN_DIR/cloudinator"
	fi

	if [ "$PURGE" = 1 ]; then
		rm -rf "$PREFIX"
		say "removed $PREFIX"
		return 0
	fi
	for entry in "$PREFIX"/* "$PREFIX"/.[!.]*; do
		[ -e "$entry" ] || [ -L "$entry" ] || continue
		name=$(basename "$entry")
		# .installed stays: it is what lets a later install or --purge recognise the folder
		if is_state "$name" || [ "$name" = "config.py" ] || [ "$name" = ".installed" ]; then
			continue
		fi
		rm -rf "$entry"
	done
	say "removed the program from $PREFIX; kept the settings and data there"
	say "(delete that folder, or run again with --purge, if you do not need them)"
}

# ------------------------------------------------------------------------------- main

main() {
	SELF_DIR=$(cd "$(dirname "$0")" && pwd -P)
	SERVICE_LIVE=""
	parse_args "$@"
	if [ "$UNINSTALL" = 1 ]; then
		do_uninstall
	else
		[ "$PURGE" = 0 ] || die "--purge only goes with --uninstall"
		do_install
	fi
}

# everything above is functions, so the shell has read the whole script before it runs: it is
# safe for `<prefix>/install.sh --uninstall` to delete the file it is running from
main "$@"
exit $?
