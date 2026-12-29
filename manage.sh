#!/usr/bin/env bash
# =============================================================================
#  manage.sh — Cloudinator Server & Utility Management
# =============================================================================

set -euo pipefail

# ── Paths ─────────────────────────────────────────────────────────────────────
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Use whatever 'python' resolves to in PATH (your system env var).
# Override any time:  PYTHON=python3.11 ./manage.sh start server
if [[ -z "${PYTHON:-}" ]]; then
	if command -v python &>/dev/null; then
		PYTHON="python"
	elif command -v python3 &>/dev/null; then
		PYTHON="python3"
	else
		PYTHON="python"
	fi
fi

PID_DIR="${SCRIPT_DIR}/.manage_pids"
LOG_DIR="${SCRIPT_DIR}/logs"

# ── Colours ───────────────────────────────────────────────────────────────────
if [[ -t 1 ]]; then
	# ANSI-C quoting ($'...') stores REAL escape bytes, not the 4 literal
	# characters \033. `echo -e` was hiding this, but `cat <<EOF` (cmd_help)
	# printed "\033[1m" as plain text.
	RED=$'\033[0;31m' GREEN=$'\033[0;32m' YELLOW=$'\033[1;33m'
	BLUE=$'\033[0;34m' CYAN=$'\033[0;36m' BOLD=$'\033[1m'
	DIM=$'\033[2m' NC=$'\033[0m'
else
	RED='' GREEN='' YELLOW='' BLUE='' CYAN='' BOLD='' DIM='' NC=''
fi

# ── Print helpers ─────────────────────────────────────────────────────────────
info() { echo -e "${BLUE}  ➜ ${NC}$*"; }
success() { echo -e "${GREEN}  ✔ ${NC}$*"; }
warn() { echo -e "${YELLOW}  ⚠ ${NC}$*"; }
error() { echo -e "${RED}  ✖ ${NC}$*" >&2; }
header() { echo -e "\n${BOLD}${CYAN}$*${NC}"; }
divider() { echo -e "${DIM}──────────────────────────────────────────────────${NC}"; }

# Yes/no prompt. Ctrl-C, Ctrl-D or a closed stdin all count as "no" instead of
# killing the script.   usage: _confirm "Do the thing?" || return 0
_confirm() {
	local ans=""
	read -rp "  $1 [y/N]: " ans || {
		echo ""
		return 1
	}
	[[ "$ans" =~ ^[Yy]([Ee][Ss])?$ ]]
}

# Free-text prompt into a variable. Returns 1 on Ctrl-C / Ctrl-D / EOF so the
# caller can cancel cleanly.   usage: _ask VAR "prompt: " || return 130
_ask() {
	local __ans=""
	read -rp "$2" __ans || {
		echo ""
		return 1
	}
	printf -v "$1" '%s' "$__ans"
}

# ── Platform helpers ──────────────────────────────────────────────────────────
is_windows() {
	[[ "$OSTYPE" == msys* ]] || [[ "$OSTYPE" == cygwin* ]]
}

is_termux() {
	[[ -d "/data/data/com.termux" ]] || command -v termux-setup-storage &>/dev/null 2>&1
}

# ── Name / path helpers ───────────────────────────────────────────────────────
pid_file_for() {
	case "$1" in
	prod) echo "${PID_DIR}/prod.pid" ;;
	dev) echo "${PID_DIR}/dev.pid" ;;
	*)
		error "Unknown type: $1"
		exit 1
		;;
	esac
}

# WebDAV runs as its own OS process (see protocol_manager.py), separate
# from the main server process this script tracks in prod.pid/dev.pid.
# protocol_manager.py writes its real PID here on every (re)spawn.
webdav_pid_file() {
	echo "${PID_DIR}/webdav.pid"
}

# The Version Engine worker is ALSO its own OS process (version_engine.py
# --worker, spawned by the server). version_engine.py writes its PID here.
ve_pid_file() {
	echo "${PID_DIR}/version_engine.pid"
}

# Graceful-stop request file. `stop` creates it; prod_server.py / dev_server.py
# poll for it, delete it (= "acknowledged") and shut down exactly like the
# first Ctrl+C does. Needed because Windows cannot deliver a catchable
# signal to a detached, console-less process.
stop_file_for() {
	echo "${PID_DIR}/$1.stop"
}

# Seconds `stop` waits for that graceful shutdown before forcing it.
# Override:  STOP_GRACE_SECS=90 ./manage.sh stop
STOP_GRACE_SECS="${STOP_GRACE_SECS:-45}"

script_for() {
	case "$1" in
	prod) echo "prod_server.py" ;;
	dev) echo "dev_server.py" ;;
	*)
		error "Unknown type: $1"
		exit 1
		;;
	esac
}

# Map user-facing names → internal keys (also accepts internal keys for safety)
normalize_type() {
	case "$1" in
	server | prod) echo "prod" ;;
	dev_server | dev) echo "dev" ;;
	*)
		error "Unknown server: '${1}'. Use 'server' or 'dev_server'"
		exit 1
		;;
	esac
}

# Map internal keys → user-facing names (for hints / messages)
display_name_for() {
	case "$1" in
	prod) echo "server" ;;
	dev) echo "dev_server" ;;
	esac
}

# ── Log path helper ───────────────────────────────────────────────────────────
# The log file is now fully deterministic from type + today's date — it's
# the SAME file logging_setup.py's DailyDatedFileHandler is writing to from
# inside the Python process (app.py/prod_server.py/protocol_manager.py all
# funnel their logger output there). No more per-start timestamped files or
# a .logpath tracking file to keep in sync — "today's file for this type"
# is always just this one computation, whether the server has been running
# for five minutes or five days.
# Example: logs/prod_server_2026-09-15.log
current_log_for() {
	local type="$1"
	echo "${LOG_DIR}/${type}_server_$(date '+%Y-%m-%d').log"
}

# ── Process helpers ───────────────────────────────────────────────────────────
# Read a PID file and return ONLY its digits. Windows tools (python's print(),
# netstat, powershell) end lines with \r\n; a stray \r on the PID made
# `tasklist //FI "PID eq 1234\r"` match nothing, so a perfectly healthy
# server looked like it "crashed immediately".
read_pid() {
	local raw=""
	if [[ -f "$1" ]]; then
		raw=$(<"$1") || raw=""
	fi
	printf '%s' "${raw//[^0-9]/}"
}

is_running() {
	local pid_file="$1"
	[[ -f "$pid_file" ]] || return 1
	local pid
	pid=$(read_pid "$pid_file")
	[[ -n "$pid" ]] || return 1

	if is_windows; then
		# We store the real Windows PID; tasklist is the reliable check on Windows.
		tasklist //FI "PID eq ${pid}" //NH 2>/dev/null | grep -qi "python" || return 1
	else
		kill -0 "$pid" 2>/dev/null || return 1
	fi
}

active_server() {
	if is_running "$(pid_file_for prod)"; then
		echo "prod"
	elif is_running "$(pid_file_for dev)"; then
		echo "dev"
	else
		echo ""
	fi
}

ensure_dirs() {
	mkdir -p "$PID_DIR" "$LOG_DIR"
}

# ── Detached launcher ─────────────────────────────────────────────────────────
# Starts a Python script in a FULLY DETACHED process so Ctrl-C from any
# terminal window can NEVER reach the server.  Two layers of protection:
#
#   Layer 1 — process group / console isolation
#     Windows : CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
#               (process has no console → can't receive Ctrl-C events)
#     Linux / Termux : os.setsid()
#               (new session → new process group → immune to terminal SIGINT)
#
#   Layer 2 — signal handler hardening inside the child
#     The child is launched as `python -c <wrapper>` which sets
#     signal.SIGINT = SIG_IGN *before* importing or running the server
#     script.  This defeats any framework (Flask/Quart reloader, Werkzeug,
#     Hypercorn) that might otherwise reinstall its own SIGINT handler.
#     The env var CLOUDINATOR_BG=1 tells dev_server.py to disable
#     use_reloader (the reloader spawns a watchdog subprocess that has
#     its own signal wiring and can't be silenced any other way).
#
# Prints the real native PID (Windows PID on Windows, Unix PID elsewhere).
#
# stdout+stderr both -> /dev/null (2026-09-15, final iteration — this went
# through two earlier variants same day: devnull-stdout/file-stderr, then
# full dual capture into log_path, before landing here). Nothing from this
# process's raw output is captured by manage.sh anymore, on purpose: this
# is now a pure-Python-logger setup. logging_setup.py's DailyDatedFileHandler
# writes every structured log line directly to logs/{type}_server_YYYY-MM-DD.log
# from inside the process (app.py's request logger, Hypercorn's errorlog,
# protocol_manager's logger), with correct midnight rotation. Uncaught
# exceptions — main thread and background threads both — are caught by
# logging_setup.py's sys.excepthook/threading.excepthook and logged
# through that same mechanism, so crash tracebacks get the same correct
# rotation too, without needing any OS-level redirect. current_log_for()
# below computes that same file path independently, which is what
# `manage.sh logs -f` tails — so following logs still works exactly the
# same as before; only the (redundant, duplicate-line-causing) raw
# redirect capture is gone. Remaining plain print() calls not yet
# converted to logger calls (the ~267 across the project — see CLAUDE.md)
# are genuinely unobserved output in background mode now; convert them to
# logger calls if/when they turn out to matter.
_launch_detached() {
	local script_path="$1"

	local tmp
	tmp=$(mktemp "${TMPDIR:-/tmp}/manage_launcher_XXXXXX")

	cat >"$tmp" <<'PYEOF'
import subprocess, sys, os

script_path = sys.argv[1]

# ── env for the child ────────────────────────────────────────────────────────
env = dict(os.environ)
env['PYTHONUTF8']          = '1'
# CLOUDINATOR_BG=1 → server scripts know they are a managed BG service:
#   - dev_server.py disables use_reloader (reloader can't run detached)
#   - both scripts skip their "Press Ctrl+C to stop" messaging
env['CLOUDINATOR_BG']      = '1'
# _CLOUDINATOR_SCRIPT is read by the inline wrapper below
env['_CLOUDINATOR_SCRIPT'] = script_path

# ── inline wrapper run inside the child process ──────────────────────────────
# Ignores SIGINT (and SIGBREAK on Windows) at OS level before the server
# script is imported, so no framework can reinstate Ctrl-C sensitivity.
# Uses runpy.run_path so __file__, __name__ == '__main__' etc. are correct.
wrapper = "\n".join([
    "import signal, sys, os, runpy",
    "signal.signal(signal.SIGINT, signal.SIG_IGN)",
    "if hasattr(signal, 'SIGBREAK'): signal.signal(signal.SIGBREAK, signal.SIG_IGN)",
    "s = os.environ['_CLOUDINATOR_SCRIPT']",
    "sys.argv = [s]",
    "sys.path.insert(0, os.path.dirname(os.path.abspath(s)))",
    "runpy.run_path(s, run_name='__main__')",
])

# ── platform detach flags ────────────────────────────────────────────────────
kw = {'env': env, 'stdin': subprocess.DEVNULL}
if sys.platform == 'win32':
    kw['creationflags'] = (
        subprocess.CREATE_NEW_PROCESS_GROUP |
        subprocess.DETACHED_PROCESS
    )
else:
    kw['preexec_fn'] = os.setsid
    kw['close_fds']  = True

with open(os.devnull, 'w') as devnull:
    p = subprocess.Popen(
        [sys.executable, '-c', wrapper],
        stdout=devnull, stderr=devnull,
        **kw
    )

print(p.pid)
sys.exit(0)
PYEOF

	# `|| true`: under `set -e` a failing launcher (python missing, bad path)
	# used to kill manage.sh silently right here; now the caller sees an empty
	# PID and prints a real error message instead.
	local pid err="${tmp}.err"
	pid=$("$PYTHON" "$tmp" "$script_path" 2>"$err") || true
	pid="${pid//[^0-9]/}" # digits only (strip Windows \r)
	if [[ -z "$pid" && -s "$err" ]]; then
		sed 's/^/    launcher: /' "$err" >&2 || true
	fi
	rm -f "$tmp" "$err"
	echo "$pid"
}

# ── Log follower ─────────────────────────────────────────────────────────────
# Uses a Python-based follower instead of `tail -f`.
# Reason: on Windows (Git Bash), `tail -f` does not reliably release the
# terminal on Ctrl-C — it leaves the shell stuck waiting for it to exit.
# The Python follower catches KeyboardInterrupt cleanly and exits on its own,
# so Ctrl-C always returns you to the prompt with the server still running.
_follow_log() {
	local log="$1"
	# `trap ':' INT` (handled) instead of `trap '' INT` (ignored): an IGNORED
	# signal is inherited by children, and Python leaves an inherited SIG_IGN
	# alone -- so on Linux/Termux Ctrl-C could never detach the follower.
	# A handled trap keeps manage.sh alive AND resets to default in the child.
	trap ':' INT

	# Python reads from stdin (-), log path is argv[1].
	# 'PYEOF' (quoted) prevents bash expanding anything inside the heredoc.
	"$PYTHON" - "$log" <<'PYEOF'
import collections, datetime, os, re, sys, time

log_path   = sys.argv[1]
TAIL_LINES = 20          # lines of history shown before following live output
CHECK_EVERY = 1.0        # seconds between looks for the next day's file

# 5.44.1: the server writes to logs/<type>_server_YYYY-MM-DD.log and starts a NEW file after
# midnight. This follower used to stay on the file it was started on, so after midnight it kept
# watching yesterday's file and showed nothing. It now looks for "the same server's file for
# today" and moves over to it when it appears (everything left in the old file is shown first).
_name = re.match(r"^(?P<prefix>.+)_(?P<day>\d{4}-\d{2}-\d{2})\.log$", os.path.basename(log_path))
_dir = os.path.dirname(log_path)


def _today():
    return datetime.date.today().isoformat()


def _path_for_today():
    if not _name:
        return None  # not a dated log name: follow the given file only
    return os.path.join(_dir, f"{_name.group('prefix')}_{_today()}.log")


def _open(path):
    return open(path, "r", encoding="utf-8", errors="replace")


try:
    current = log_path
    f = _open(current)
    # Replay the last TAIL_LINES lines without loading the whole file.
    # deque(f, maxlen=N) reads line-by-line and keeps only the last N;
    # the file pointer ends up at EOF, so readline() below picks up from there.
    for line in collections.deque(f, maxlen=TAIL_LINES):
        print(line, end="", flush=True)

    last_check = time.monotonic()
    # Follow new content as it arrives
    while True:
        line = f.readline()
        if line:
            print(line, end="", flush=True)
            continue
        if time.monotonic() - last_check >= CHECK_EVERY:
            last_check = time.monotonic()
            nxt = _path_for_today()
            if nxt and nxt != current and os.path.exists(nxt):
                for rest in f:  # whatever the old file still received
                    print(rest, end="", flush=True)
                f.close()
                print(f"\n---- new day: continuing in {os.path.basename(nxt)} ----", flush=True)
                current = nxt
                f = _open(current)
                continue
        time.sleep(0.1)     # poll every 100 ms

except KeyboardInterrupt:
    pass                            # clean exit, no traceback
except OSError as e:
    print(f"\n[log follower] {e}", file=sys.stderr)
PYEOF

	trap - INT # restore default signal handling
}

# ── cmd_start ─────────────────────────────────────────────────────────────────
cmd_start() {
	local raw="${1:-}"
	if [[ -z "$raw" ]]; then
		error "Specify a server:  start server  or  start dev_server"
		return 1
	fi
	local type
	type=$(normalize_type "$raw") || return 1

	# ── Mutual exclusion ──
	local other
	other=$(active_server)
	if [[ -n "$other" ]]; then
		if [[ "$other" == "$type" ]]; then
			local pid uptime_str log
			pid=$(read_pid "$(pid_file_for "$type")")
			if is_windows; then
				uptime_str="running"
			else
				uptime_str=$(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ') || uptime_str="unknown"
			fi
			log=$(current_log_for "$type")
			header "Already Running"
			divider
			echo -e "  ${GREEN}● RUNNING${NC}  ${BOLD}$(script_for "$type")${NC}"
			echo -e "             ${DIM}PID    :${NC} ${pid}"
			echo -e "             ${DIM}Uptime :${NC} ${uptime_str}"
			echo -e "             ${DIM}Log    :${NC} $(basename "$log")"
			divider
			echo ""
			info "Follow logs:  ./manage.sh logs $(display_name_for "$type") -f"
			info "Stop server:  ./manage.sh stop"
			info "Restart:      ./manage.sh restart"
			return 0
		else
			header "Already Running"
			divider
			echo -e "  ${YELLOW}⚠ ${BOLD}$(script_for "$other")${NC} is already running (PID $(read_pid "$(pid_file_for "$other")"))."
			echo -e "    Only one server can run at a time."
			divider
			echo ""
			info "Stop it first:   ./manage.sh stop"
			info "Then run:        ./manage.sh start $(display_name_for "$type")"
			return 1
		fi
	fi

	ensure_dirs

	# Defensive cleanup (2026-09-15) — catches a WebDAV orphan left behind
	# by a crash, a stop that predates this fix, or anything else that
	# left webdav.pid stale/missing, before it can lock out this start's
	# own WebDAV spawn (port conflict) or its log file (see
	# _kill_webdav_child's own comment for the full story). Safe to call
	# unconditionally — a no-op when nothing's actually orphaned.
	_kill_webdav_child
	# Same for an orphaned Version Engine worker: starting a second one would
	# put two engines on one database (duplicate scans, "database is locked").
	_kill_version_engine_child
	rm -f "$(stop_file_for "$type")"

	local script pid_file log
	script=$(script_for "$type")
	pid_file=$(pid_file_for "$type")
	log=$(current_log_for "$type")

	if [[ ! -f "${SCRIPT_DIR}/${script}" ]]; then
		error "Script not found: ${SCRIPT_DIR}/${script}"
		return 1
	fi

	info "Starting ${BOLD}${script}${NC} in the background…"
	info "Python  → ${PYTHON}  ($(${PYTHON} --version 2>&1))"
	info "Log     → ${log}"

	local pid
	pid=$(_launch_detached "${SCRIPT_DIR}/${script}")

	if [[ -z "$pid" ]]; then
		error "Launcher returned no PID — is '${PYTHON}' a working Python? (see the launcher line above)"
		return 1
	fi

	echo "$pid" >"$pid_file"

	# Brief pause to catch immediate crashes
	sleep 0.8

	if is_running "$pid_file"; then
		success "${script} started  (PID ${BOLD}${pid}${NC})"
		echo ""
		info "Logs saved to: ${DIM}${log}${NC}"
		echo ""
		info "Versions:    ./manage.sh version-manage | purge-versions"
		info "Utilities:   ./manage.sh config | manage-users | reset-db"
		info "Follow logs: ./manage.sh logs $(display_name_for "$type") -f"
		info "Stop server: ./manage.sh stop"
	else
		rm -f "$pid_file"
		error "${script} crashed immediately."
		if [[ -f "$log" ]]; then
			error "Check the log: ${log}"
		else
			error "No log was written (it died before logging started, e.g. an import error)."
		fi
		info "See the real error by running it in the foreground:  ${PYTHON} ${script}"
		return 1
	fi
}

# ── WebDAV child cleanup ─────────────────────────────────────────────────────
# WebDAV runs as its OWN OS process (see protocol_manager.py), a child of
# the main server process but tracked under its own PID/pidfile — killing
# the main PID (below) does NOT touch it: `taskkill //F //PID` has no `//T`
# (kill-tree) flag, and plain `kill "$pid"`/SIGTERM on POSIX only signals
# that one PID, not its children, even though _launch_detached put the main
# process in its own session via os.setsid(). Left uncleaned, that orphaned
# WebDAV process keeps its port bound (and, once running, its own log file
# handle open) — every subsequent `start` then spawns a brand-new WebDAV
# subprocess that immediately fails to bind (port already in use) and exits
# 1, which protocol_manager.py's watchdog dutifully respawns every 3s
# forever, always failing the same way, since the real occupant of the port
# is never touched. Same escalation (kill → wait → SIGKILL) as
# cmd_restart_webdav below, extracted here so both call sites share it.
#
# Port-based fallback added 2026-09-15: the pidfile-based kill above only
# works when webdav.pid is accurate, and it's been observed pointing at an
# already-dead PID while the REAL orphan (predating this fix, or from a
# crash, or anything else that desynced the pidfile) keeps holding the
# port and its log file handle open — the "stale python process locking
# the log file, have to kill it in Task Manager" symptom. Rather than
# trust the pidfile alone, this now also actively finds whatever's bound
# to WebDAV's ports (see _webdav_ports() — server_config.json overrides,
# else 8080/8443) and kills that directly — a no-op on
# any port nothing is actually listening on. Called both from cmd_stop
# and defensively from cmd_start before spawning, so this self-heals
# without needing a manual netstat/taskkill step going forward.
_kill_webdav_child() {
	local pf pid
	pf=$(webdav_pid_file)
	if [[ -f "$pf" ]]; then
		pid=$(read_pid "$pf")
		if [[ -n "$pid" ]]; then
			if is_windows; then
				taskkill //F //T //PID "$pid" &>/dev/null || true
			else
				kill "$pid" 2>/dev/null || true
				local i=0
				while kill -0 "$pid" 2>/dev/null && ((i < 10)); do
					sleep 0.5
					i=$((i + 1)) # post-increment form returns status 1 on the first pass, which set -e treats as failure
				done
				if kill -0 "$pid" 2>/dev/null; then
					kill -9 "$pid" 2>/dev/null || true
				fi
			fi
		fi
		rm -f "$pf"
	fi

	# Port-based fallback sweep (2026-09-15) — the pidfile-based kill above
	# only works when webdav.pid is accurate. It's been observed pointing
	# at an already-dead PID while the REAL orphan (from an earlier crash,
	# or a stop that predates this fix, or any other way the pidfile could
	# get out of sync) keeps holding the port — and, once running, its log
	# file handle — open indefinitely. That's the "stale python process
	# locking the log file, have to kill it in Task Manager" symptom.
	# Rather than trust the pidfile at all, actively find whatever's bound
	# to WebDAV's ports and kill that directly. The ports come from
	# _webdav_ports() below (server_config.json overrides, else 8080/8443).
	# Harmless no-op on every port nothing is actually listening on.
	#
	# !! Every lookup below ends in `|| true` on purpose. With `set -eo
	# pipefail`, "nothing is listening on this port" makes grep/lsof exit 1,
	# which fails the whole pipeline AND the assignment — and set -e then
	# killed manage.sh silently, so `./manage.sh start server` (and `stop`,
	# `restart`) printed nothing and exited 1 whenever WebDAV wasn't orphaned.
	#
	# Safety: only ever kill a *python* process — never whatever unrelated
	# program happens to be listening on 8080/8443.
	local port webdav_pid
	for port in $(_webdav_ports); do
		webdav_pid=""
		if is_windows; then
			webdav_pid=$(netstat -ano 2>/dev/null | tr -d '\r' | grep ":${port} " | grep LISTENING | awk '{print $NF}' | head -1) || true
		elif command -v lsof &>/dev/null; then
			webdav_pid=$(lsof -ti tcp:"${port}" -sTCP:LISTEN 2>/dev/null | head -1) || true
		fi
		webdav_pid="${webdav_pid//[^0-9]/}"
		if [[ -n "$webdav_pid" && "$webdav_pid" != "0" ]] && _pid_is_python "$webdav_pid"; then
			if is_windows; then
				taskkill //F //PID "$webdav_pid" &>/dev/null || true
			else
				kill -9 "$webdav_pid" 2>/dev/null || true
			fi
		fi
	done
	return 0
}

# Ports the orphan sweep below checks: WEBDAV_PORT and WEBDAV_HTTPS_PORT from
# server_config.json (the same file config.py's load_server_config() reads —
# its saved values override the in-code defaults), else 8080 / 8443.
# Reads the JSON directly instead of importing config.py: importing it runs
# load_server_config() and prints to the console. Never fails — any problem
# (no file, bad JSON, no python, a non-numeric or out-of-range value) falls
# back to the default for that port, so stop/start/restart are never broken
# by this lookup. Prints two numbers separated by a space.
# Limitation: a port changed only by editing the constant in config.py (with
# no server_config.json entry) is not seen here.
_webdav_ports() {
	local out=""
	out=$(
		"$PYTHON" - "${SCRIPT_DIR}/server_config.json" <<'PYEOF' 2>/dev/null
import json, sys
ports = [8080, 8443]
try:
    with open(sys.argv[1], "r", encoding="utf-8") as f:
        cfg = json.load(f)
    for i, key in enumerate(("WEBDAV_PORT", "WEBDAV_HTTPS_PORT")):
        v = cfg.get(key, ports[i])
        if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 65536:
            ports[i] = v
except Exception:
    pass
print(*ports)
PYEOF
	) || true
	out="${out//[^0-9 ]/}" # digits and space only (strips a Windows \r)
	[[ "$out" =~ ^[0-9]+\ [0-9]+$ ]] || out="8080 8443"
	echo "$out"
}

# True only if PID belongs to a python process (guards the port sweep above).
_pid_is_python() {
	local pid="$1"
	if is_windows; then
		tasklist //FI "PID eq ${pid}" //NH 2>/dev/null | grep -qi "python"
	else
		ps -o comm= -p "$pid" 2>/dev/null | grep -qi "python"
	fi
}

# ── Process-tree helpers ──────────────────────────────────────────────────────
# True while PID is a live python process.
_pid_alive() {
	local pid="$1"
	[[ -n "$pid" ]] || return 1
	if is_windows; then
		tasklist //FI "PID eq ${pid}" //NH 2>/dev/null | grep -qi "python"
	else
		kill -0 "$pid" 2>/dev/null
	fi
}

# Hard-kill PID AND everything it started. Plain `taskkill //F //PID` (what
# `stop` used before) and a plain `kill` only hit that one process, so the
# Version Engine and WebDAV children survived as orphans.
#   Windows : taskkill //F //T  (kill tree)
#   POSIX   : the launcher used setsid, so the server is its own process-group
#             leader (PGID == PID) and the children share that group:
#             `kill -9 -- -PID` takes the whole group.
_kill_tree() {
	local pid="$1"
	[[ -n "$pid" ]] || return 0
	if is_windows; then
		taskkill //F //T //PID "$pid" &>/dev/null || true
	else
		kill -9 -- "-${pid}" 2>/dev/null || true
		kill -9 "$pid" 2>/dev/null || true
	fi
	return 0
}

# Wait up to $2 seconds for PID $1 to exit. Optional $3 = stop-request file:
# a current server deletes it within ~0.5 s of seeing it; if it is still
# there after 6 s the running server predates this feature (it never reads
# the file), so give up waiting at once instead of idling for the full grace.
# Returns 0 = exited, 1 = still running.
_wait_for_exit() {
	local pid="$1" max="$2" stopfile="${3:-}"
	local ticks=0 max_ticks=$((max * 2))
	while _pid_alive "$pid" && ((ticks < max_ticks)); do
		sleep 0.5
		ticks=$((ticks + 1))
		if [[ -n "$stopfile" && -e "$stopfile" ]] && ((ticks >= 12)); then
			warn "Server ignored the stop request (started before this manage.sh version?)."
			break
		fi
	done
	if _pid_alive "$pid"; then
		return 1
	fi
	return 0
}

# PIDs of any Version Engine worker (python ... version_engine.py --worker),
# one per line. There is no port to sweep (unlike WebDAV), so the command
# line is the only reliable fingerprint. Never fails.
_ve_worker_pids() {
	local out=""
	if is_windows; then
		# wmic is gone from current Windows; Get-CimInstance is the replacement.
		# Name filter: this powershell's own command line contains the pattern.
		out=$(powershell.exe -NoProfile -NonInteractive -Command \
			"Get-CimInstance Win32_Process | Where-Object { \$_.Name -like 'python*' -and \$_.CommandLine -like '*version_engine.py*--worker*' } | ForEach-Object { \$_.ProcessId }" \
			2>/dev/null | tr -d '\r') || true
	elif command -v pgrep &>/dev/null; then
		out=$(pgrep -f -- 'version_engine\.py.* --worker' 2>/dev/null) || true
	else
		out=$(ps -eo pid,args 2>/dev/null | grep -E 'version_engine\.py.* --worker' | grep -v grep | awk '{print $1}') || true
	fi
	out="${out//[^0-9$'\n']/}"
	printf '%s\n' "$out" | grep -v '^$' | grep -vx "$$" || true
}

# Kill the Version Engine worker: pid file first (tree kill), then every
# process whose command line says it is a worker. Safe no-op when none run.
_kill_version_engine_child() {
	local pf pid p
	pf=$(ve_pid_file)
	if [[ -f "$pf" ]]; then
		pid=$(read_pid "$pf")
		if [[ -n "$pid" ]] && _pid_is_python "$pid"; then
			_kill_tree "$pid"
		fi
		rm -f "$pf"
	fi
	for p in $(_ve_worker_pids); do
		if _pid_is_python "$p"; then
			_kill_tree "$p"
		fi
	done
	return 0
}

# ── cmd_stop ──────────────────────────────────────────────────────────────────
# Mirrors prod_server.py's two Ctrl+C stages:
#   1. graceful  - ask the server to shut down (stop file, plus SIGTERM for the
#                  production server on POSIX) and wait up to STOP_GRACE_SECS.
#                  The server then stops WebDAV, SFTP/FTP/SMB and the Version
#                  Engine itself (its `finally:` block).
#   2. forced    - if it is still alive, kill the whole process tree.
# Either way the leftovers sweep afterwards makes sure no WebDAV process or
# Version Engine worker is left behind (pid file + port / command-line sweeps).
cmd_stop() {
	local type
	type=$(active_server)

	if [[ -z "$type" ]]; then
		# The tracked server is gone, but its children can outlive it.
		local stray
		stray="$(_ve_worker_pids)"
		if [[ -n "$stray" || -f "$(ve_pid_file)" || -f "$(webdav_pid_file)" ]]; then
			warn "No server is running, but leftover helper processes or PID files were found."
			info "Cleaning up WebDAV / Version Engine leftovers…"
			_kill_webdav_child
			_kill_version_engine_child
			success "Leftovers cleaned up."
		else
			warn "No server is currently running."
		fi
		return 0
	fi

	local pid_file pid script stopfile
	pid_file=$(pid_file_for "$type")
	pid=$(read_pid "$pid_file")
	script=$(script_for "$type")
	stopfile=$(stop_file_for "$type")

	info "Stopping ${BOLD}${script}${NC} (PID ${pid})…"

	mkdir -p "$PID_DIR"
	: >"$stopfile"
	# POSIX production server: SIGTERM is handled as a graceful stop. (Not for
	# dev_server: Quart's own SIGTERM handling would skip its cleanup.) An older
	# server that predates this feature simply dies from it; the sweeps below
	# then clean up its children.
	if [[ "$type" == "prod" ]] && ! is_windows; then
		kill "$pid" 2>/dev/null || true
	fi

	info "Waiting up to ${STOP_GRACE_SECS}s for a graceful shutdown (WebDAV, SFTP/FTP/SMB, Version Engine)…"
	if _wait_for_exit "$pid" "$STOP_GRACE_SECS" "$stopfile"; then
		success "Server shut down gracefully."
	else
		warn "Server did not exit gracefully — forcing the whole process tree down (like a second Ctrl+C)…"
		_kill_tree "$pid"
		sleep 0.3
	fi

	rm -f "$stopfile" "$pid_file"

	# Whatever the shutdown path was, make sure nothing is left behind.
	_kill_webdav_child
	_kill_version_engine_child

	success "${script} stopped."
}

# ── cmd_restart ───────────────────────────────────────────────────────────────
cmd_restart() {
	local type
	type=$(active_server)
	if [[ -z "$type" ]]; then
		warn "No server is running. Use:  ./manage.sh start server|dev_server"
		return 1
	fi
	info "Restarting ${BOLD}$(script_for "$type")${NC}…"
	cmd_stop
	sleep 0.5
	cmd_start "$(display_name_for "$type")"
}

# ── cmd_restart_webdav ───────────────────────────────────────────────────────
# Recovers a wedged-but-alive WebDAV listener (e.g. the Hypercorn/asyncio
# write-retry loop after a large cancelled download — see webdav_server.py's
# module docstring) WITHOUT restarting the main server. WebDAV runs as its
# own OS process; this kills that process directly by PID and relies on the
# watchdog thread inside the already-running server process (prod_server.py
# via protocol_manager.py) to notice the exit and respawn it automatically —
# this script can't call protocol_manager.restart_webdav() itself, since
# that function only knows about the Popen handle held in the SERVER's
# memory, not in this separate manage.sh process.
cmd_restart_webdav() {
	local type
	type=$(active_server)
	if [[ -z "$type" ]]; then
		error "No server is running — WebDAV only runs alongside a started server."
		return 1
	fi

	local pf
	pf=$(webdav_pid_file)
	if [[ ! -f "$pf" ]]; then
		warn "No WebDAV PID file found — it may not have started (check config.py's"
		warn "WEBDAV_ENABLED / WEBDAV_HTTPS_ENABLED, or the server's log)."
		return 1
	fi

	local old_pid
	old_pid=$(read_pid "$pf")
	if [[ -z "$old_pid" ]]; then
		error "WebDAV PID file is empty: ${pf}"
		return 1
	fi

	info "Restarting WebDAV (PID ${old_pid})… main server keeps running unaffected."

	if is_windows; then
		taskkill //F //PID "$old_pid" &>/dev/null || true
	else
		kill "$old_pid" 2>/dev/null || true
		local i=0
		while kill -0 "$old_pid" 2>/dev/null && ((i < 10)); do
			sleep 0.5
			i=$((i + 1))
		done
		if kill -0 "$old_pid" 2>/dev/null; then
			warn "WebDAV did not exit gracefully — sending SIGKILL…"
			kill -9 "$old_pid" 2>/dev/null || true
		fi
	fi

	# The running server's watchdog thread respawns WebDAV automatically —
	# poll the PID file for a new (different) PID to confirm it happened.
	info "Waiting for the server's watchdog to respawn WebDAV…"
	local i=0
	local new_pid=""
	while ((i < 20)); do
		sleep 0.5
		if [[ -f "$pf" ]]; then
			new_pid=$(read_pid "$pf")
			if [[ -n "$new_pid" ]] && [[ "$new_pid" != "$old_pid" ]]; then
				break
			fi
		fi
		i=$((i + 1))
	done

	if [[ -n "$new_pid" ]] && [[ "$new_pid" != "$old_pid" ]]; then
		success "WebDAV restarted (new PID ${new_pid})."
	else
		error "WebDAV did not come back within 10s — check the server log"
		error "(./manage.sh logs $(display_name_for "$type") ) for the actual failure."
		return 1
	fi
}

# ── cmd_status ────────────────────────────────────────────────────────────────
cmd_status() {
	header "Server Status"
	divider

	for type in prod dev; do
		local script pid_file label
		script=$(script_for "$type")
		pid_file=$(pid_file_for "$type")
		label="${BOLD}${script}${NC}"

		if is_running "$pid_file"; then
			local pid uptime_str log
			pid=$(read_pid "$pid_file")
			if is_windows; then
				uptime_str="running"
			else
				uptime_str=$(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ') || uptime_str="unknown"
			fi
			log=$(current_log_for "$type")
			echo -e "  ${GREEN}● RUNNING${NC}  ${label}  ${DIM}(PID ${pid}  uptime ${uptime_str})${NC}"
			echo -e "             ${DIM}Log: $(basename "$log")${NC}"
		else
			echo -e "  ${DIM}○ stopped${NC}  ${label}"
		fi
	done

	divider

	local active
	active=$(active_server)
	if [[ -n "$active" ]]; then
		local active_log
		active_log=$(current_log_for "$active")
		if [[ -n "$active_log" ]] && [[ -f "$active_log" ]]; then
			echo ""
			info "Last 5 lines of $(basename "$active_log"):"
			echo ""
			tail -n 5 "$active_log" | sed 's/^/    /' || true
			echo ""
		fi
	fi
}

# ── cmd_logs ──────────────────────────────────────────────────────────────────
cmd_logs() {
	local raw="${1:-}"
	local follow=false

	shift || true
	for arg in "$@"; do
		[[ "$arg" == "-f" ]] && follow=true
	done

	local type
	if [[ -z "$raw" ]]; then
		type=$(active_server)
		if [[ -z "$type" ]]; then
			error "No server running. Specify one:  logs server|dev_server  [-f]"
			return 1
		fi
	else
		type=$(normalize_type "$raw") || return 1
	fi

	local log
	log=$(current_log_for "$type")

	# Just after midnight the server has not written its first line of the new day yet, so
	# today's file does not exist. Use the newest file of this server instead; the follower
	# moves to today's file by itself as soon as it appears (5.44.1).
	if [[ ! -f "$log" ]]; then
		local newest
		newest=$(ls -t "${LOG_DIR}/${type}_server_"*.log 2>/dev/null | head -n 1 || true)
		[[ -n "$newest" ]] && log="$newest"
	fi

	if [[ -z "$log" ]] || [[ ! -f "$log" ]]; then
		warn "No log file found for $(display_name_for "$type")."
		return 0
	fi

	if $follow; then
		info "Following $(basename "$log") — ${BOLD}Ctrl-C${NC} to detach (server keeps running)"
		divider
		_follow_log "$log"
		divider
		if is_running "$(pid_file_for "$type")"; then
			success "Detached. Server still running."
		else
			warn "Server is no longer running."
		fi
	else
		info "Last 50 lines of $(basename "$log"):"
		echo ""
		tail -n 50 "$log"
	fi
}

# ── cmd_clean_logs ────────────────────────────────────────────────────────────
cmd_clean_logs() {
	header "Clean Logs"
	divider

	local files=()
	local f
	while IFS= read -r f; do
		[[ -n "$f" ]] && files+=("$f")
	done < <(ls -t "${LOG_DIR}/"*_server_*.log 2>/dev/null || true)

	if [[ ${#files[@]} -eq 0 ]]; then
		info "No log files found in ${LOG_DIR}/"
		return 0
	fi

	echo "  Log files (newest first):"
	echo ""
	for f in "${files[@]}"; do
		local size
		size=$(du -sh "$f" 2>/dev/null | cut -f1)
		printf "    %-8s  %s\n" "$size" "$(basename "$f")"
	done
	echo ""

	local active
	active=$(active_server)
	local active_log=""
	if [[ -n "$active" ]]; then
		active_log=$(current_log_for "$active")
		warn "Server is running. Its current log will be kept: $(basename "$active_log")"
		echo ""
	fi

	divider
	read -rp "  Delete all old log files? [y/N]: " confirm
	if [[ ! "$confirm" =~ ^[Yy]$ ]]; then
		info "Cancelled — no files deleted."
		return 0
	fi

	local deleted=0
	for f in "${files[@]}"; do
		if [[ -n "$active_log" ]] && [[ "$f" == "$active_log" ]]; then
			info "Keeping active log: $(basename "$f")"
			continue
		fi
		rm -f "$f"
		((deleted++)) || true
	done

	success "Deleted ${deleted} log file(s)."
}

# ── Utility runners ───────────────────────────────────────────────────────────
# One place that turns an exit code into a message. 130 = 128 + SIGINT, i.e.
# the operator pressed Ctrl-C — that's a cancel, not a failure.
_report_exit() {
	local name="$1" ec="$2"
	if ((ec == 0)); then
		success "${name} finished."
	elif ((ec == 130)); then
		warn "${name} interrupted (Ctrl-C)."
	else
		error "${name} exited with code ${ec}."
	fi
}

# About `trap ':' INT` in the two runners below (it used to be `trap '' INT`):
#   '' = IGNORE the signal. Ignored signals are inherited by child processes,
#        so the script being run could not be interrupted at all on Linux/
#        Termux, and a child *bash* script (setup_pymodules.sh) was not even
#        allowed to install its own Ctrl-C trap ("signals ignored on entry
#        cannot be trapped"). That is why Ctrl-C used to skip one pip call and
#        let setup_pymodules.sh carry on to the next step.
#   ':' = HANDLE the signal (do nothing). manage.sh still survives Ctrl-C, but
#        the child starts with the default disposition, so it really stops.
run_utility() {
	local script="$1"
	shift
	if [[ ! -f "${SCRIPT_DIR}/${script}" ]]; then
		error "Script not found: ${SCRIPT_DIR}/${script}"
		return 1
	fi
	header "Running ${script}"
	divider
	trap ':' INT
	# IMPORTANT: this must be `cmd || ec=$?`, not `cmd; local ec=$?`.
	# Under `set -e`, a bare failing command aborts the ENTIRE manage.sh
	# process on the spot — execution never reaches the next line, so
	# `local ec=$?`, `trap - INT`, and the success/error message below all
	# get skipped, and control never returns to the menu loop. Every Python
	# utility here (including revoke_sharing.py) is expected to exit
	# non-zero on cancelled/failed actions, so this isn't a rare edge case —
	# it fires on ordinary use. Making the command the LHS of `||` puts it
	# in a tested context, which `set -e` explicitly exempts, so a failure
	# is captured into `ec` instead of killing the shell.
	local ec=0
	"$PYTHON" "${SCRIPT_DIR}/${script}" "$@" || ec=$?
	trap - INT # restore default signal handling
	divider
	_report_exit "$(basename "${script%.py}")" "$ec"
	return $ec
}

run_bash_script() {
	local script="$1"
	shift
	if [[ ! -f "${SCRIPT_DIR}/${script}" ]]; then
		error "Script not found: ${SCRIPT_DIR}/${script}"
		return 1
	fi
	header "Running ${script}"
	divider
	trap ':' INT # handled, not ignored — see the note above run_utility()
	# See the comment in run_utility() above — same `set -e` hazard, same fix.
	local ec=0
	bash "${SCRIPT_DIR}/${script}" "$@" || ec=$?
	trap - INT # restore default signal handling
	divider
	_report_exit "${script}" "$ec"
	return $ec
}

# ── cmd_termux_setup ──────────────────────────────────────────────────────────
cmd_termux_setup() {
	if ! is_termux; then
		header "Termux Setup"
		divider
		if is_windows; then
			warn "termux_setup.sh is for Android (Termux) only."
			echo ""
			info "For Windows: install Python from https://python.org"
			info "Then run:    pip install -r requirements.txt"
		else
			warn "termux_setup.sh is for Android (Termux) only."
			echo ""
			info "For Linux: see LINUX_DEPLOYMENT.md for installation steps."
		fi
		return 1
	fi
	run_bash_script "termux_setup.sh"
}

# ── cmd_setup_modules ────────────────────────────────────────────────────────
# Asks for confirmation BEFORE launching setup_pymodules.sh — it rewrites
# requirements.txt/constraints.txt, may relaunch itself elevated on Windows, and
# can upgrade packages. Ctrl-C at this prompt (or answering n) cancels and
# changes nothing.   -y / --yes skips the question for scripted use.
cmd_setup_modules() {
	local assume_yes=false arg
	for arg in "$@"; do
		case "$arg" in
		-y | --yes) assume_yes=true ;;
		*)
			error "Unknown option: ${arg}"
			info "Usage: ./manage.sh update-modules [-y|--yes]"
			return 1
			;;
		esac
	done

	header "Setup / Update Python Packages"
	divider
	info "setup_pymodules.sh will:"
	echo "     • rewrite requirements.txt and constraints.txt"
	echo "     • run a pip dry-run to check the versions can be resolved together"
	echo "     • ask once more before it installs or upgrades anything"
	if is_windows; then
		warn "On Windows it relaunches itself as Administrator (UAC prompt) and adds"
		warn "a Windows Defender exclusion for your Python folder."
	fi
	divider

	if ! $assume_yes; then
		if ! _confirm "Run setup_pymodules.sh now?"; then
			info "Cancelled — nothing was changed."
			return 0
		fi
	fi
	run_bash_script "setup_pymodules.sh"
}

# ── security.txt (static/.well-known/security.txt, RFC 9116) ──────────────────
# Fields supported: Contact, Expires, Preferred-Languages, Canonical.
# Existing fields are preserved — pass only the flags you want to change.
# The Python helper below owns all parsing/formatting/writing so date and
# language-list normalization behave identically on every platform.
SECURITY_TXT_PATH="${SCRIPT_DIR}/static/.well-known/security.txt"

_security_txt_apply() {
	# args: contact expires expires_days preferred_lang canonical
	local contact="$1" expires="$2" expires_days="$3" plang="$4" canonical="$5"
	mkdir -p "$(dirname "$SECURITY_TXT_PATH")"

	local ec=0
	"$PYTHON" - "$SECURITY_TXT_PATH" "$contact" "$expires" "$expires_days" "$plang" "$canonical" <<'PYEOF' || ec=$?
import sys, os, re
from datetime import datetime, timedelta, timezone

target, contact, expires, expires_days, plang, canonical = sys.argv[1:7]

REQUIRED_ORDER = ["Contact", "Expires", "Preferred-Languages", "Canonical"]

# ── Load any existing fields so we only overwrite what was passed ──────────
existing = {}
if os.path.exists(target):
    with open(target, "r", encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line.strip() or line.strip().startswith("#"):
                continue
            if ":" in line:
                k, _, v = line.partition(":")
                existing[k.strip()] = v.strip()

# ── Expires: normalize to YYYY-MM-DDTHH:MM:SS.sssZ (RFC 9116 / ISO 8601) ───
def fmt_expires(raw: str, days: str):
    if days:
        try:
            n = int(days)
        except ValueError:
            print(f"❌ --expires-in-days must be an integer, got {days!r}", file=sys.stderr)
            sys.exit(1)
        dt = datetime.now(timezone.utc) + timedelta(days=n)
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"
    if not raw:
        return None
    raw = raw.strip()
    if re.match(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$', raw):
        return raw                                    # already exact format
    m = re.match(r'^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?Z?$', raw)
    if m:
        return m.group(1) + ".000Z"                   # has a time, missing ms/Z
    if re.match(r'^\d{4}-\d{2}-\d{2}$', raw):
        return raw + "T23:00:00.000Z"                 # date only → end of day UTC
    print(f"❌ Could not parse --expires value: {raw!r}", file=sys.stderr)
    print("   Use YYYY-MM-DD, YYYY-MM-DDTHH:MM:SS, or the full YYYY-MM-DDTHH:MM:SS.sssZ", file=sys.stderr)
    sys.exit(1)

if contact:
    c = contact.strip()
    if not re.match(r'^(mailto|https?|tel):', c, re.IGNORECASE):
        c = f"mailto:{c}"
    existing["Contact"] = c

new_expires = fmt_expires(expires, expires_days)
if new_expires:
    existing["Expires"] = new_expires

if plang:
    parts = [p.strip() for p in plang.split(",") if p.strip()]
    existing["Preferred-Languages"] = ", ".join(parts)

if canonical:
    existing["Canonical"] = canonical.strip()

missing = [k for k in REQUIRED_ORDER if k not in existing]
if missing:
    print(f"❌ Missing required field(s): {', '.join(missing)}", file=sys.stderr)
    print("   Provide via --contact / --expires (or --expires-in-days) / --preferred-lang / --canonical", file=sys.stderr)
    sys.exit(1)

lines = [f"{k}: {existing[k]}" for k in REQUIRED_ORDER]
for k, v in existing.items():           # keep any extra custom fields, appended after
    if k not in REQUIRED_ORDER:
        lines.append(f"{k}: {v}")

with open(target, "w", encoding="utf-8", newline="\n") as f:
    f.write("\n".join(lines) + "\n")

print(f"✅ Wrote {target}")
for line in lines:
    print(f"   {line}")
PYEOF
	return $ec
}

_security_txt_show() {
	if [[ -f "$SECURITY_TXT_PATH" ]]; then
		header "Current security.txt"
		divider
		cat "$SECURITY_TXT_PATH"
		divider
	else
		warn "No security.txt yet at ${SECURITY_TXT_PATH}"
		info "Create one:  ./manage.sh security-txt --contact you@example.com --expires 2030-09-03 --preferred-lang en,fil --canonical https://yourdomain.com/.well-known/security.txt"
	fi
}

_security_txt_interactive() {
	local cur_contact="" cur_expires="" cur_plang="" cur_canonical=""
	if [[ -f "$SECURITY_TXT_PATH" ]]; then
		cur_contact=$(grep -m1 '^Contact:' "$SECURITY_TXT_PATH" | cut -d: -f2- | sed 's/^ *//') || true
		cur_expires=$(grep -m1 '^Expires:' "$SECURITY_TXT_PATH" | cut -d: -f2- | sed 's/^ *//') || true
		cur_plang=$(grep -m1 '^Preferred-Languages:' "$SECURITY_TXT_PATH" | cut -d: -f2- | sed 's/^ *//') || true
		cur_canonical=$(grep -m1 '^Canonical:' "$SECURITY_TXT_PATH" | cut -d: -f2- | sed 's/^ *//') || true
	fi

	header "security.txt — Interactive Update"
	divider
	info "Leave a field blank to keep its current value (shown in [brackets])."
	echo ""

	# Each prompt goes through _ask: Ctrl-C / Ctrl-D cancels the whole edit and
	# leaves security.txt untouched (no half-written file, no dead script).
	local contact="" expires="" plang="" canonical=""
	{
		_ask contact "  Contact (email or mailto:/https: URL) [${cur_contact:-none}]: " &&
			_ask expires "  Expires (YYYY-MM-DD or full ISO datetime) [${cur_expires:-none}]: " &&
			_ask plang "  Preferred-Languages, comma separated [${cur_plang:-none}]: " &&
			_ask canonical "  Canonical URL [${cur_canonical:-none}]: "
	} || {
		warn "Cancelled — security.txt was not changed."
		return 130
	}

	_security_txt_apply "$contact" "$expires" "" "$plang" "$canonical"
}

# ── cmd_security_txt ─────────────────────────────────────────────────────────
cmd_security_txt() {
	if [[ $# -eq 0 ]]; then
		_security_txt_interactive
		return $?
	fi
	if [[ "$1" == "show" ]]; then
		_security_txt_show
		return $?
	fi

	local contact="" expires="" expires_days="" plang="" canonical=""
	while [[ $# -gt 0 ]]; do
		# Every flag takes a value; without this check `set -u` aborted with a
		# cryptic "unbound variable" when the value was missing.
		case "$1" in
		--contact | --expires | --expires-in-days | --preferred-lang | --preferred-languages | --canonical)
			if [[ $# -lt 2 ]]; then
				error "Option $1 needs a value."
				return 1
			fi
			;;
		esac
		case "$1" in
		--contact)
			contact="$2"
			shift 2
			;;
		--expires)
			expires="$2"
			shift 2
			;;
		--expires-in-days)
			expires_days="$2"
			shift 2
			;;
		--preferred-lang | --preferred-languages)
			plang="$2"
			shift 2
			;;
		--canonical)
			canonical="$2"
			shift 2
			;;
		*)
			error "Unknown option: $1"
			return 1
			;;
		esac
	done

	if [[ -z "$contact$expires$expires_days$plang$canonical" ]]; then
		error "Specify at least one of --contact --expires --expires-in-days --preferred-lang --canonical"
		info "Or run without args for the interactive prompt, or 'show' to print the current file."
		return 1
	fi

	_security_txt_apply "$contact" "$expires" "$expires_days" "$plang" "$canonical"
}

# ── cmd_validate_sri ──────────────────────────────────────────────────────────
# Checks (default) or repairs (--fix) the Subresource Integrity hash of every
# local <script src> / <link href> in templates/ via sri_validator.py. The
# default --templates/--static paths are passed FIRST so they always point at
# this project folder no matter where you run manage.sh from; anything the user
# types after the command comes later and wins (argparse keeps the last value).
# sri_validator.py exits 1 on a stale / missing hash, so that exit code is what
# this command returns too (usable from a git pre-commit hook or a deploy script).
cmd_validate_sri() {
	run_utility "tools/sri_validator.py" --templates "${SCRIPT_DIR}/templates" --static "${SCRIPT_DIR}/static" "$@"
}

# Menu flavour of validate-sri (menu #21): run the check, and if it found stale
# or missing hashes (validator exit code 1) offer to repair them right there, so
# the menu user never has to quit and retype the command with --fix. Only exit
# code 1 triggers the question: 130 (Ctrl-C) and 2 (templates/static folder not
# found) are passed through as they are, and a missing sri_validator.py is
# reported by run_utility without a pointless "fix?" prompt.
_menu_validate_sri() {
	local ec=0
	if [[ ! -f "${SCRIPT_DIR}/tools/sri_validator.py" ]]; then
		cmd_validate_sri
		return $?
	fi
	cmd_validate_sri || ec=$?
	if ((ec != 1)); then
		return $ec
	fi
	echo ""
	if _confirm "Fix the stale/missing hashes now?"; then
		cmd_validate_sri --fix
	else
		info "Left unchanged. Repair later with: ./manage.sh validate-sri --fix"
	fi
}

# ── cmd_qa ────────────────────────────────────────────────────────────────────
# Quality Assurance: every `qa` command is ONE call to tests/qa.py, the same runner the
# GitHub "Tests" workflow uses, so "green here" and "green on GitHub" mean the same commands
# ran. Safe while a server is running: the pytest layers copy the project into a temp folder
# and start their own server there on a free port; they never touch the real db/, cache/,
# versions/ or storage folders and never import the real app. A failing step makes qa.py exit
# 1, which run_utility reports and returns, so `./manage.sh qa quick || exit 1` works in a
# hook or script. Modes: quick | static | tests | layer <name> | ci | audit | coverage | lint (+ --version / --help);
# `audit` (pip-audit, needs network and `pip install pip-audit`) and `coverage` (coverage.py,
# `pip install "coverage>=7.10"`) are not part of quick or ci;
# `lint` (Ruff from requirements-dev.txt, report only; --strict fails on any finding) is not either.
# extra flags (--skip-packages, --out DIR, --fail-fast, --path DIR, --fail-under N, --strict) go straight to qa.py.
cmd_qa() {
	local mode="${1:-quick}"
	if (($# > 0)); then shift; fi
	case "$mode" in
	quick | static | tests | ci | layer | audit | coverage | lint | --version | --help | -h)
		run_utility "tests/qa.py" "$mode" "$@"
		;;
	*)
		error "Unknown qa mode: ${mode}  (use: quick | static | tests | layer <name> | ci | audit | coverage | lint)"
		return 2
		;;
	esac
}

# Menu flavour of `qa layer` (menu #25): asks which layer, default unit. An unknown name is
# reported by qa.py itself (exit code 2 with the list of valid layers).
_menu_qa_layer() {
	local layer=""
	_ask layer "  Layer: unit / integration / application / protocols / property / reliability / performance / frontend [unit]: " || return 130
	layer="${layer:-unit}"
	cmd_qa layer "$layer"
}

# ── cmd_smoke ─────────────────────────────────────────────────────────────────
# tests/smoke.py is the fast static safety net (syntax, pyflakes, routes, hooks, imports,
# manage.sh). It only READS source files, so it is safe while a server runs. Everything typed
# after the command goes straight to it: --save (write the route snapshot
# tests/smoke_routes.json), -v (print the route table), --files (list the scanned files).
# smoke.py exits 1 on a FAIL, and run_utility returns that code.
cmd_smoke() {
	run_utility "tests/smoke.py" "$@"
}

# Menu flavour of `smoke --save` (menu #28). The snapshot is the baseline that check 11
# compares against: saving it after a route was lost BY MISTAKE would hide the loss for good,
# so ask first. Enter / n / Ctrl-D / Ctrl-C leave tests/smoke_routes.json untouched. (smoke.py
# runs all its checks before it saves, so the report is on screen either way.)
_menu_smoke_save() {
	warn "This overwrites tests/smoke_routes.json with the routes the code has NOW."
	info "Do it only after a green smoke run, and only when every added or removed route is intended."
	if _confirm "Save the route snapshot?"; then
		cmd_smoke --save
	else
		info "Left unchanged. Save later with: ./manage.sh smoke --save"
	fi
}

# ── cmd_build ─────────────────────────────────────────────────────────────────
# build/build.py is the Nuitka build (a standalone program for the OS you run it on). build/ is in
# git since 5.50.15 (only its bulky build/bin, cache, out and run folders are ignored), but the
# script is still NOT named as a literal run_utility argument (smoke check 10a), and a missing
# folder (a partial copy) is explained instead of failing.
# would fail on every clone and on GitHub) and a missing folder is explained instead of failing.
# Everything typed after the command goes straight to build.py: no argument = the whole pipeline
# (preflight, compile, bundle, self-test, smoke); --fetch-tools finds or downloads ffmpeg, ffprobe
# and a RAR tool into build/bin (those files are too big for git); --offline, --zip, --test-only,
# --clean, --allow-partial, --help. Needs `pip install nuitka` in the Python manage.sh uses; Nuitka
# cannot cross-compile, so build on the OS you build for.
cmd_build() {
	local script="build/build.py"
	if [[ ! -f "${SCRIPT_DIR}/${script}" ]]; then
		error "${script} not found: the Nuitka build tooling is a local folder (build/), not part of a plain clone."
		return 1
	fi
	run_utility "$script" "$@"
}

# Menu flavour of `build` (menu #32): the full pipeline compiles for a long time, so ask first.
# Enter / Ctrl-D / anything else does nothing.
_menu_build() {
	local what=""
	echo "  1) tools  — find / download ffmpeg, ffprobe and a RAR tool into build/bin (quick)"
	echo "  2) full   — the whole pipeline: compile, bundle, self-test, smoke (long)"
	echo "  3) tests  — re-run self-test + smoke on the existing build"
	_ask what "  Build what? [1-3, Enter = cancel]: " || return 130
	case "$what" in
	1) cmd_build --fetch-tools ;;
	2) cmd_build ;;
	3) cmd_build --test-only ;;
	*) info "Nothing built." ;;
	esac
}

# ── cmd_dashboard ─────────────────────────────────────────────────────────────
cmd_dashboard() {
	header "Cloudinator — Server Manager"
	divider

	local active
	active=$(active_server)

	for type in prod dev; do
		local script pid_file
		script=$(script_for "$type")
		pid_file=$(pid_file_for "$type")

		if is_running "$pid_file"; then
			local pid uptime_str log
			pid=$(read_pid "$pid_file")
			if is_windows; then
				uptime_str="running"
			else
				uptime_str=$(ps -o etime= -p "$pid" 2>/dev/null | tr -d ' ') || uptime_str="unknown"
			fi
			log=$(current_log_for "$type")
			echo -e "  ${GREEN}● RUNNING${NC}  ${BOLD}${script}${NC}"
			echo -e "             ${DIM}PID    :${NC} ${pid}"
			echo -e "             ${DIM}Uptime :${NC} ${uptime_str}"
			echo -e "             ${DIM}Log    :${NC} $(basename "$log")"
		else
			echo -e "  ${DIM}○ stopped${NC}  ${BOLD}${script}${NC}"
		fi
	done

	divider
	echo ""

	if [[ -n "$active" ]]; then
		local dname
		dname=$(display_name_for "$active")
		echo -e "  ${BOLD}Quick commands:${NC}"
		echo "   ./manage.sh logs ${dname} -f   # follow live logs"
		echo "   ./manage.sh stop               # stop server"
		echo "   ./manage.sh restart            # restart server"
		echo "   ./manage.sh status             # full status + log tail"
		echo "   ./manage.sh clean-logs         # remove old log files"
	else
		echo -e "  ${BOLD}Quick commands:${NC}"
		echo "   ./manage.sh start server       # start production server"
		echo "   ./manage.sh start dev_server   # start dev server"
	fi
	echo ""
	echo -e "  ${DIM}Run  ./manage.sh help  for all commands${NC}"
	echo -e "  ${DIM}Run  ./manage.sh menu  for interactive mode${NC}"
	echo -e "  ${DIM}Run  ./manage.sh qa quick  to run every automated check${NC}"
	echo ""
}

# ── cmd_menu ──────────────────────────────────────────────────────────────────
# Ctrl-C in the menu — why it is built this way:
#   • cmd_menu installs a *handled* SIGINT trap (`trap ':' INT`), so no Ctrl-C
#     can ever kill manage.sh out from under you. (Handled, not ignored, so
#     `read` still returns and prompts can react.)
#   • Every action runs through _menu_run: a subshell with its own INT trap.
#     Ctrl-C aborts THAT action — a prompt, python, a sleep, anything — prints
#     "Cancelled" and drops back to the menu.
#   • At the "Choose an option" prompt itself, Ctrl-C / Ctrl-D quits cleanly.
_menu_run() {
	(
		trap 'echo ""; warn "Cancelled (Ctrl-C) — back to the menu."; exit 130' INT
		"$@"
	) || true
}

# Prompt used by the menu loop itself (the parts that are NOT inside _menu_run).
# A plain `read` in the parent shell cannot be interrupted while a SIGINT trap
# is installed — bash simply re-enters the read after running the trap — so the
# read happens in a subshell whose own trap exits with 130.
#   returns 0 = got a line (in VAR) · 130 = Ctrl-C · 1 = Ctrl-D / EOF
_read_line() {
	local __out="" __rc=0
	__out=$(
		trap 'exit 130' INT
		__l=""
		read -rp "$2" __l || exit 1
		printf '%s' "$__l"
	) || __rc=$?
	((__rc == 0)) || return "$__rc"
	printf -v "$1" '%s' "$__out"
}

# Menu 6 — same choices as:  logs [server|dev_server] [-f]
_menu_logs() {
	local active def which="" follow=""
	active=$(active_server)
	def=$(display_name_for "${active:-prod}")
	_ask which "  Which log? server / dev_server [${def}]: " || return 130
	which="${which:-$def}"
	_ask follow "  Follow live, like -f? [y/N]: " || return 130
	if [[ "$follow" =~ ^[Yy] ]]; then
		cmd_logs "$which" -f
	else
		cmd_logs "$which"
	fi
}

cmd_menu() {
	trap ':' INT
	while true; do
		header "Manage — Interactive Menu"
		divider

		local active
		active=$(active_server)
		if [[ -n "$active" ]]; then
			local pid
			pid=$(read_pid "$(pid_file_for "$active")")
			echo -e "  ${GREEN}● Server running:${NC} $(script_for "$active")  ${DIM}(PID ${pid})${NC}"
		else
			echo -e "  ${DIM}○ No server running${NC}"
		fi

		echo ""
		echo -e "  ${BOLD}Servers${NC}"
		echo "   1) Start prod server (hypercorn)"
		echo "   2) Start dev server  (quart)"
		echo "   3) Stop server"
		echo "   4) Restart server"
		echo "   5) Server status"
		echo "   6) Follow logs"
		echo "   7) Clean log files"
		echo "   8) Restart WebDAV only  — recover a wedged WebDAV listener"
		echo ""
		echo -e "  ${BOLD}Version Engine${NC}  ${DIM}(file versions: browse, restore, clean up)${NC}"
		echo "   9) version_manage.py    — List / restore / delete file versions, shrink the WAL file, object compression tools"
		echo "  10) purge_missing_versions.py — Free the storage of versions whose file no longer exists"
		echo ""
		echo -e "  ${BOLD}Utilities${NC}"
		echo "  11) config.py           — Edit configuration"
		echo "  12) smb_setup.py        — Configure SMB storage"
		echo "  13) kick_sessions.py    — Force logout of all active sessions"
		echo "  14) manage_users.py     — Manage user credentials"
		echo "  15) reset_db.py         — Reset database"
		echo "  16) setup_storage.py    — Configure storage"
		echo "  17) setup_pymodules.sh  — Setup and Update Python packages"
		echo "  18) revoke_sharing.py   — Share link management (links, passkeys, approvals)"
		echo "  19) security.txt        — Update static/.well-known/security.txt"
		# Always listed so the menu numbers match `./manage.sh help` (32 entries).
		# Off Termux, cmd_termux_setup just explains that it is Android-only.
		if is_termux; then
			echo "  20) termux_setup.sh     — Termux initial setup (Android only)"
		else
			echo -e "  ${DIM}20) termux_setup.sh     — Termux initial setup (Android only — n/a on this system)${NC}"
		fi
		echo "  21) sri_validator.py    — Check SRI hashes in templates (offers to fix)"
		echo ""
		echo -e "  ${BOLD}Quality Assurance${NC}  ${DIM}(runs tests/qa.py; safe while a server runs)${NC}"
		echo "  22) qa quick            — smoke + check + SRI + JS syntax + all automated tests"
		echo "  23) qa static           — smoke + check + SRI + JS syntax only (no pytest)"
		echo "  24) qa tests            — pytest on every layer folder (unit, application, ...)"
		echo "  25) qa layer            — run ONE layer (asks which)"
		echo "  26) qa ci               — quick + JUnit XML in ./artifacts (what GitHub runs)"
		echo ""
		echo -e "  ${BOLD}Developer Tools${NC}  ${DIM}(files in tests/; safe while a server runs)${NC}"
		echo "  27) dir_tree.py         — Regenerate docs/DIRECTORY_TREE.md (project folder tree)"
		echo "  28) smoke.py --save     — Save the route snapshot tests/smoke_routes.json (asks first)"
		echo "  29) qa audit            — pip-audit on the installed packages (needs network; not part of qa quick)"
		echo "  30) qa coverage         — every test layer under coverage.py (slow; not part of qa quick)"
		echo "  31) qa lint             — Ruff on the whole project (report only; not part of qa quick)"
		echo "  32) build               — Nuitka build of a standalone program (asks: tools / full / tests; needs build/)"
		echo ""
		echo "   q) Quit"
		echo ""
		divider

		local choice=""
		if ! _read_line choice "  Choose an option: "; then
			# Ctrl-C / Ctrl-D / closed stdin at the top-level prompt = quit.
			echo ""
			success "Goodbye!"
			exit 0
		fi

		case "$choice" in
		1) _menu_run cmd_start server ;;
		2) _menu_run cmd_start dev_server ;;
		3) _menu_run cmd_stop ;;
		4) _menu_run cmd_restart ;;
		5) _menu_run cmd_status ;;
		6) _menu_run _menu_logs ;;
		7) _menu_run cmd_clean_logs ;;
		8) _menu_run cmd_restart_webdav ;;
		9) _menu_run run_utility "tools/version_manage.py" ;;
		10) _menu_run run_utility "tools/purge_missing_versions.py" ;;
		11) _menu_run run_utility "config.py" ;;
		12) _menu_run run_utility "tools/smb_setup.py" ;;
		13) _menu_run run_utility "tools/kick_sessions.py" ;;
		14) _menu_run run_utility "tools/manage_users.py" ;;
		15) _menu_run run_utility "tools/reset_db.py" ;;
		16) _menu_run run_utility "tools/setup_storage.py" ;;
		17) _menu_run cmd_setup_modules ;;
		18) _menu_run run_utility "tools/revoke_sharing.py" ;;
		19) _menu_run cmd_security_txt ;;
		20) _menu_run cmd_termux_setup ;;
		21) _menu_run _menu_validate_sri ;;
		22) _menu_run cmd_qa quick ;;
		23) _menu_run cmd_qa static ;;
		24) _menu_run cmd_qa tests ;;
		25) _menu_run _menu_qa_layer ;;
		26) _menu_run cmd_qa ci ;;
		27) _menu_run run_utility "tests/dir_tree.py" ;;
		28) _menu_run _menu_smoke_save ;;
		29) _menu_run cmd_qa audit ;;
		30) _menu_run cmd_qa coverage ;;
		31) _menu_run cmd_qa lint ;;
		32) _menu_run _menu_build ;;
		q | Q)
			echo ""
			success "Goodbye!"
			exit 0
			;;
		*) warn "Invalid option: ${choice}" ;;
		esac

		echo ""
		_read_line _pause "  Press Enter to return to menu…" || echo ""
	done
}

# ── cmd_help ──────────────────────────────────────────────────────────────────
cmd_help() {
	cat <<EOF

${BOLD}manage.sh${NC} — Cloudinator Server & Utility Manager

${BOLD}USAGE${NC}
  ./manage.sh                     Dashboard (same as: ./manage.sh dashboard)
  ./manage.sh <command> [args]
  ./manage.sh menu                Interactive menu — every menu number is one of
                                  the commands below (see MENU ↔ COMMAND MAP)

${BOLD}SERVER COMMANDS${NC}  (mutually exclusive — only one server at a time)
  start  server         Start production server (hypercorn) in the background
  start  dev_server     Start dev server (quart) in the background
  stop                  Stop the running server: asks it to shut down gracefully
                          first (like the first Ctrl+C: stops WebDAV, SFTP/FTP/SMB
                          and the Version Engine), waits up to STOP_GRACE_SECS
                          (default 45), then kills the whole process tree (like a
                          second Ctrl+C) and sweeps any leftover WebDAV / Version
                          Engine process. Also cleans up leftovers when no server
                          is running.
  restart               Restart the currently active server
  restart-webdav        Restart ONLY WebDAV (recovers a wedged/stuck WebDAV
                          listener without touching the main server — see
                          webdav_server.py's module docstring for why this
                          exists: a known Hypercorn/asyncio issue where
                          cancelling a large in-flight download can wedge
                          WebDAV's event loop)
  status                Show current server status + recent log tail
  logs   [server|dev_server] [-f]
                        Print logs; -f to follow in real time
                        (no server given = the one that is running)
                        Ctrl-C detaches tail without stopping the server
  clean-logs            List and delete old log files (with confirmation)

${BOLD}UTILITY COMMANDS${NC}  (foreground — safe to run while server is up)
  Any extra arguments after a utility command are passed straight to its script.
  version-manage        python tools/version_manage.py — Version Engine: browse, restore,
                          and delete file versions. No args → interactive menu.
                          subcommands: list [file_path] |
                          restore <version_id> <destination> [--overwrite] |
                          delete <version_id> [--run-gc-now] |
                          wal [--checkpoint [--mode passive|full|restart|truncate]
                          [--timeout <seconds>] [--if-larger-mb <0-64>]]
                          wal shows the size of the database's -wal file; with --checkpoint it
                          runs PRAGMA wal_checkpoint(TRUNCATE) to shrink it (safe while the
                          server runs, nothing can be lost; exit 1 if the database stayed busy).
                          The engine also does this by itself above VERSION_WAL_SIZE_LIMIT_MB.
                          compress --probe | --status | --sweep | --verify | --decompress
                          [--yes] [--force]: the object-compression tools (probe and status
                          only read). The interactive menu has the same five as option 7
                          (sweep asks y/N, decompress asks for its typed phrase) and shows the
                          compression settings; the settings are edited in the config menu
                          (Version Engine > Engine settings > 13) and need a Version
                          Engine restart.
                          Ctrl-C at any prompt cancels that action and returns to
                          the menu (interactive mode) or exits cleanly (CLI mode) —
                          never leaves a partial restore/delete in place.
  purge-versions        python tools/purge_missing_versions.py — Version Engine: free the
                          storage that versions of files which NO LONGER EXIST on disk
                          still use (the engine never ages those out). No args → its own
                          interactive menu (report / soft-delete / soft-delete and free now /
                          undo / settings; it asks before changing anything). With arguments
                          it is a plain command line. Options:
                          --menu (the menu, starting settings from the flags) |
                          --report (never asks, never changes) | --apply [--yes] |
                          --free-now (free chunks now, skip the 24 h grace) |
                          --min-age-days N (default 30; skipped files are counted) |
                          --force (also purge files on an unavailable drive/share/folder) |
                          --show N | --no-scope-check | --undo <file>.json
                          The report reconciles database rows, files on disk and the
                          tracked folder's real file count. Files whose drive, share or
                          tracked folder is missing/empty are never touched without --force.
  setup-smb             python tools/smb_setup.py — Configure SMB protocol storage (Windows/Linux)
  kick-sessions         python tools/kick_sessions.py — Force logout of all active
                          sessions (server must be running)
  config                python config.py — menus for the server settings; Version Engine >
                          Engine settings > 13 edits the seven VERSION_COMPRESSION_* settings
                          (shows current / default / range; writes only the keys it changes)
  manage-users          python tools/manage_users.py
  reset-db              python tools/reset_db.py
  setup-storage         python tools/setup_storage.py
  update-modules [-y]   bash setup_pymodules.sh — rewrites requirements.txt /
                          constraints.txt, checks for conflicts, then offers to
                          install. Asks for confirmation first (-y / --yes skips
                          that question). Ctrl-C at any point stops it and, if
                          it was still generating the files, restores the old ones.
                          (alias: setup-modules)
  revoke-shares         python tools/revoke_sharing.py [no args → interactive menu]
                          subcommands: list | revoke <token> [--yes] |
                          revoke-path <path> [--yes] | revoke-all [--yes] |
                          edit <token> [opts] | edit-path <path> [opts] |
                          requests | approve <id> [--max-downloads N] | deny <id>
                          (edit opts: --mode public|passkey|approval --passkey KEY
                           --generate-passkey --clear-passkey
                           --expires-in 1h|2d|30m|7d|SECONDS --never-expire)
  security-txt          Update static/.well-known/security.txt (RFC 9116)
                          no args → interactive prompt (blank keeps current value;
                                    Ctrl-C cancels without changing the file)
                          show    → print the current file
                          flags   → --contact <email or mailto:/https: URL>
                                    --expires <YYYY-MM-DD | full ISO datetime>
                                    --expires-in-days <N>  (relative, computed in UTC)
                                    --preferred-lang <comma,separated,codes>
                                    --canonical <URL>
                          Only the flags you pass are changed — existing fields
                          in the file are left alone. Expires is normalized to
                          YYYY-MM-DDTHH:MM:SS.sssZ; a date-only value defaults
                          to 23:00:00.000Z that day.
  validate-sri [--fix]  python tools/sri_validator.py — check the SRI integrity hash of every
                          local <script src>/<link href> in templates/. No args = check
                          only (exit code 1 if any hash is stale or missing). --fix
                          writes the correct hashes into the templates (menu #21 checks,
                          then asks y/N before fixing). Other options:
                          --templates DIR, --static DIR. Run it after editing any JS/CSS
                          under static/, then reload each page once.
  termux-setup          bash termux_setup.sh  (Android/Termux only)

${BOLD}QUALITY ASSURANCE COMMANDS${NC}  (foreground; safe to run while a server is up — the tests use a scratch copy)
  Every qa command is one call to python tests/qa.py, the runner GitHub uses too. Extra
  arguments go straight to it (--skip-packages, --out DIR, --fail-fast). Exit code 1 if any
  step failed. Needs the test packages once: python -m pip install -r requirements-dev.txt
  qa [quick]            smoke.py + check.py + SRI check + node --check on first-party JS
                          (skipped if node is not installed) + every pytest layer folder
  qa static             only the static checks (no pytest)
  qa tests              only pytest, on every tests/<layer> folder that exists
  qa layer <name>       one layer: unit | integration | application | protocols | property |
                          reliability | performance | frontend
  qa ci                 quick, with JUnit XML written to ./artifacts (what GitHub runs)
  qa audit              pip-audit on the installed packages (python -m pip install pip-audit; needs
                          network; NOT part of quick / ci; accepted findings: tests/audit_ignore.txt)
  qa coverage           all test layers under coverage.py (python -m pip install "coverage>=7.10");
                          report + artifacts/coverage.xml + artifacts/htmlcov; --fail-under N;
                          NOT part of quick / ci (slow; on Windows server code reads too low)
  qa lint               Ruff on the whole project (python -m pip install -r requirements-dev.txt; rules in
                          pyproject.toml [tool.ruff]); REPORT ONLY: findings listed and counted per rule,
                          the step passes; --strict fails on any finding; NOT part of quick / ci
  qa --version          which copy of tests/qa.py you have

${BOLD}DEVELOPER TOOLS COMMANDS${NC}  (foreground; safe while a server is up — they only read source files and folder names)
  dir-tree              python tests/dir_tree.py — print the project folder tree and save it
                          to docs/DIRECTORY_TREE.md (vendored pdf.js / video.js / Font Awesome
                          folders are listed but not walked). Takes no options. Run it after
                          files are added, moved or removed, then commit the result.
  smoke [options]       python tests/smoke.py — fast static safety net: syntax, pyflakes,
                          routes, hooks, imports, manage.sh. No options = run the checks
                          (exit code 1 if any check FAILs). Options go straight to smoke.py:
                          --save    write the route snapshot tests/smoke_routes.json (menu #28
                                    asks y/N first). Use it after a green run when a route was
                                    added or removed ON PURPOSE.
                          -v        also print the route table
                          --files   list every .py file that was scanned
  build [options]       python build/build.py — the local Nuitka build: a standalone program for the
                          OS you run it on (Nuitka cannot cross-compile). build/ is in the repo;
                          if the folder is missing the command only says so. No options = the whole
                          pipeline (preflight, compile, bundle, self-test, smoke). Options go
                          straight to build.py:
                          --fetch-tools  only find / download ffmpeg, ffprobe and a RAR tool into
                                         build/bin (too big for git; pinned and SHA-256 checked)
                          --offline      never download (archives fetched earlier are reused)
                          --verbose      show every Nuitka line (default: filtered; all of it is
                                         in build/out/nuitka.log)
                          --test-only | --zip | --clean | --allow-partial | --help

${BOLD}OTHER${NC}
  dashboard             Status overview + quick commands (default with no args)
  menu                  Interactive menu
  help | -h | --help    Show this help

${BOLD}MENU ↔ COMMAND MAP${NC}  (in ./manage.sh menu type the number; from the shell type the command)
   1  start server          2  start dev_server      3  stop
   4  restart               5  status                6  logs [server|dev_server] [-f]
   7  clean-logs            8  restart-webdav
   9  version-manage (browse / restore / delete versions, the WAL file clean-up: wal, the object compression tools: compress --probe / --status / --sweep / --verify / --decompress; menu option 7 has the same compression tools)
  10  purge-versions (Version Engine clean-up: interactive menu, or flags; asks before changing anything)
  11  config (Version Engine > Engine settings > 13: compression settings)   12  setup-smb            13  kick-sessions
  14  manage-users          15  reset-db             16  setup-storage
  17  update-modules        18  revoke-shares        19  security-txt
  20  termux-setup (Android/Termux only; shown dimmed elsewhere)
  21  validate-sri
  22  qa quick              23  qa static            24  qa tests
  25  qa layer (asks)       26  qa ci
  27  dir-tree              28  smoke --save (asks y/N first)
  29  qa audit (pip-audit; needs network)             30  qa coverage (slow)
  31  qa lint (Ruff, report only)
  32  build (asks: tools / full / tests)
  q   quit

${BOLD}EXAMPLES${NC}
  Servers
    ./manage.sh                                  # dashboard
    ./manage.sh dashboard                        # same as above
    ./manage.sh start server                     # launch hypercorn server in background
    ./manage.sh start dev_server                 # launch quart dev server in background
    ./manage.sh stop                             # gracefully stop the server
    ./manage.sh restart                          # restart whichever server is running
    ./manage.sh restart-webdav                   # recover a wedged WebDAV without touching the main server
    ./manage.sh status                           # server status + last log lines
    ./manage.sh logs                             # last 50 lines of the running server's log
    ./manage.sh logs server                      # last 50 lines of the prod server log
    ./manage.sh logs dev_server                  # last 50 lines of the dev server log
    ./manage.sh logs server -f                   # follow live output; Ctrl-C to detach only
    ./manage.sh logs dev_server -f               # same, for the dev server
    ./manage.sh clean-logs                       # delete old log files
  Utilities
    ./manage.sh version-manage                   # interactive menu: browse/restore/delete versions, WAL, option 7 = object compression
    ./manage.sh version-manage list              # every tracked file + version count
    ./manage.sh version-manage list <path>       # one file's full version history
    ./manage.sh version-manage restore <id> <dest>           # restore a version
    ./manage.sh version-manage restore <id> <dest> --overwrite  # ...replacing an existing file (asks to type a confirm phrase)
    ./manage.sh version-manage delete <id>       # permanently delete a version (asks to type a long confirm sentence)
    ./manage.sh version-manage wal               # sizes of the database, -wal and -shm files (changes nothing)
    ./manage.sh version-manage wal --checkpoint  # shrink the -wal file: PRAGMA wal_checkpoint(TRUNCATE)
    ./manage.sh version-manage wal --checkpoint --if-larger-mb 64 --timeout 30  # only above 64 MB, wait up to 30 s
    ./manage.sh version-manage compress --probe  # READ-ONLY: what would zstd save on the real store? (sample, levels, estimate)
    ./manage.sh version-manage compress --probe --samples 200 --seconds 600  # smaller / time-limited run (--busy-percent, --seed, --levels ...)
    ./manage.sh version-manage compress --status  # READ-ONLY: how much is compressed, the backlog, is the thread running
    ./manage.sh version-manage compress --sweep   # remove raw copies whose compressed copy verifies (the thread does this itself)
    ./manage.sh version-manage compress --verify  # re-read and hash-check every compressed object (changes nothing)
    ./manage.sh version-manage compress --decompress  # the way back: every object a plain raw file again (switch compression off first)
    ./manage.sh purge-versions                   # interactive menu: report, soft-delete, free now, undo
    ./manage.sh purge-versions --report          # report only: nothing is asked or changed
    ./manage.sh purge-versions --apply --free-now  # soft-delete and free the chunks now (asks y/N)
    ./manage.sh purge-versions --undo <file>.json  # bring an earlier purge back (before the chunks are freed)
    ./manage.sh setup-smb                        # configure SMB storage
    ./manage.sh kick-sessions                    # force logout of every active session
    ./manage.sh config                           # edit configuration
    ./manage.sh manage-users                     # run tool while server is still up
    ./manage.sh reset-db                         # reset the database
    ./manage.sh setup-storage                    # configure storage
    ./manage.sh update-modules                   # update Python packages (asks first)
    ./manage.sh update-modules -y                # same, without the confirmation question
    ./manage.sh validate-sri                     # check SRI hashes in templates (exit 1 if any are wrong)
    ./manage.sh validate-sri --fix               # rewrite stale/missing hashes after editing JS/CSS
    ./manage.sh termux-setup                     # Android/Termux first-time setup
  Share links
    ./manage.sh revoke-shares                    # interactive share-management menu
    ./manage.sh revoke-shares list               # list active share links
    ./manage.sh revoke-shares revoke <token>     # revoke one link by token   (add --yes to skip y/N)
    ./manage.sh revoke-shares revoke-path <path> # revoke one link by path    (add --yes to skip y/N)
    ./manage.sh revoke-shares revoke-all         # revoke every link (asks for a typed code; --yes skips only the y/N)
    ./manage.sh revoke-shares edit <token> --mode passkey --generate-passkey --expires-in 7d
    ./manage.sh revoke-shares edit-path <path> --never-expire
    ./manage.sh revoke-shares requests           # list pending access requests
    ./manage.sh revoke-shares approve <id> --max-downloads 3
    ./manage.sh revoke-shares deny <id>
  security.txt
    ./manage.sh security-txt                     # interactive prompt
    ./manage.sh security-txt show                # print the current security.txt
    ./manage.sh security-txt --contact you@example.com --expires 2030-09-03 --preferred-lang en,fil --canonical https://yourdomain.com/.well-known/security.txt
    ./manage.sh security-txt --expires-in-days 365     # only change Expires (1 year from now, UTC)
  Quality Assurance
    ./manage.sh qa                               # same as: qa quick
    ./manage.sh qa quick                         # smoke + check + SRI + JS syntax + every pytest layer
    ./manage.sh qa static                        # only the static checks (no pytest)
    ./manage.sh qa tests                         # only pytest, every layer folder that exists
    ./manage.sh qa layer unit                    # one layer (unit | integration | application | ...)
    ./manage.sh qa ci                            # quick + JUnit XML in ./artifacts (what GitHub runs)
    ./manage.sh qa audit                         # pip-audit on the installed packages (network)
    ./manage.sh qa coverage                      # all layers under coverage.py (slow)
    ./manage.sh qa lint                          # Ruff on the whole project (report only; --strict fails)
    ./manage.sh qa quick --fail-fast             # stop at the first failing step
    ./manage.sh qa --version                     # which tests/qa.py you have
  Developer Tools
    ./manage.sh dir-tree                         # regenerate docs/DIRECTORY_TREE.md
    ./manage.sh smoke                            # run the fast static checks
    ./manage.sh smoke --save                     # accept the current routes as the new snapshot
    ./manage.sh smoke -v                         # run the checks and print the route table
    ./manage.sh build --fetch-tools              # find / download ffmpeg, ffprobe, RAR tool into build/bin
    ./manage.sh build                            # whole Nuitka pipeline: compile, bundle, self-test, smoke
    ./manage.sh build --offline --zip            # no downloads; zip + SHA-256 once the tests pass
  Other
    ./manage.sh menu                             # interactive mode
    ./manage.sh help                             # this text
    PYTHON=python3.11 ./manage.sh start server   # pick a specific Python interpreter

${BOLD}LOG FILES${NC}
  One file per day per server type, shared with the app's own logger —
  automatically rolls onto a new file at midnight even without a restart:
    logs/prod_server_2026-09-15.log
    logs/dev_server_2026-09-15.log
  Routine console output (print() banners) is discarded in background
  mode; everything diagnostically useful (request timing, errors,
  protocol events) is in these files already. Use clean-logs to remove
  old ones.

${BOLD}CTRL-C${NC}
  The server runs in its own detached process group. Pressing Ctrl-C while
  following logs (logs -f) stops ONLY the tail output — the server keeps
  running unaffected. This works on Windows, Linux, and Android/Termux.
  In the interactive menu, Ctrl-C cancels the action you are in (a prompt,
  a utility, …) and returns to the menu; at the "Choose an option" prompt
  it quits the menu cleanly.

${BOLD}ENVIRONMENT${NC}
  PYTHON   Python interpreter to use (default: python, else python3, from PATH)
           e.g.  PYTHON=python3.11 ./manage.sh start server
  STOP_GRACE_SECS
           Seconds 'stop' waits for the graceful shutdown before forcing it
           (default 45)   e.g.  STOP_GRACE_SECS=90 ./manage.sh stop

EOF
}

# ── Entrypoint ────────────────────────────────────────────────────────────────
main() {
	local cmd="${1:-dashboard}"
	shift || true

	case "$cmd" in
	start) cmd_start "$@" ;;
	stop) cmd_stop ;;
	restart) cmd_restart ;;
	restart-webdav) cmd_restart_webdav ;;
	status) cmd_status ;;
	logs) cmd_logs "$@" ;;
	clean-logs) cmd_clean_logs ;;
	setup-smb) run_utility "tools/smb_setup.py" "$@" ;;
	kick-sessions) run_utility "tools/kick_sessions.py" "$@" ;;
	config) run_utility "config.py" "$@" ;;
	version-manage) run_utility "tools/version_manage.py" "$@" ;;
	purge-versions) run_utility "tools/purge_missing_versions.py" "$@" ;;
	manage-users) run_utility "tools/manage_users.py" "$@" ;;
	reset-db) run_utility "tools/reset_db.py" "$@" ;;
	setup-storage) run_utility "tools/setup_storage.py" "$@" ;;
	update-modules | setup-modules) cmd_setup_modules "$@" ;;
	revoke-shares) run_utility "tools/revoke_sharing.py" "$@" ;;
	security-txt) cmd_security_txt "$@" ;;
	termux-setup) cmd_termux_setup ;;
	validate-sri) cmd_validate_sri "$@" ;;
	qa) cmd_qa "$@" ;;
	dir-tree) run_utility "tests/dir_tree.py" "$@" ;;
	smoke) cmd_smoke "$@" ;;
	build) cmd_build "$@" ;;
	menu) cmd_menu ;;
	dashboard) cmd_dashboard ;;
	help | --help | -h) cmd_help ;;
	*)
		error "Unknown command: ${cmd}"
		cmd_help
		exit 1
		;;
	esac
}

main "$@"
