#!/bin/sh
# kbagent bootstrap installer.
#
# Usage:
#   curl -LsSf https://raw.githubusercontent.com/keboola/cli/main/install.sh | sh
#
# Installs the kbagent CLI from a PREBUILT wheel attached to the GitHub release
# of the highest stable version on PyPI -- no source build. This is the fast path
# for issue #353: building from `git+` recompiles the bundled React SPA via npm on
# every install, which takes 2-4 minutes on WSL2. A prebuilt wheel is a
# few-seconds download instead.
#
# The version comes from PyPI (`info.version` of the keboola-cli JSON API: the
# highest stable version, no rate limit), not from the GitHub `releases/latest`
# redirect: while a new major is in its migration window, `releases/latest` still
# names the previous major on purpose (CONTRIBUTING.md > "Releasing a new major
# version"), and a new install must get the new major.
#
# Requirements: `curl`. `uv` (the install backend) is auto-installed from its
# official source if missing -- opt out with KBAGENT_NO_UV_BOOTSTRAP=1 to manage uv
# yourself. If the wheel asset is missing or fails, this installs the same version
# from PyPI; if the version cannot be resolved, the newest stable version from
# PyPI. The last fallback is the `git+` source build of the resolved tag.
#
# Env knobs:
#   KBAGENT_NO_SERVER=1        install CLI-only (skip the [server] extras: FastAPI/
#                              uvicorn for `kbagent serve`). Default bundles them so
#                              `kbagent serve --ui` works out of the box.
#   KBAGENT_NO_UV_BOOTSTRAP=1  do NOT auto-install uv when missing; print the manual
#                              install command and exit instead.
#   KBAGENT_INSTALL_VERBOSE=1  show the full `uv tool install` output (the resolved
#                              dependency list) instead of a single progress line.
#                              Also enabled with the --verbose / -v argument.
#   NO_COLOR=1                 disable ANSI colour (https://no-color.org).

set -eu

REPO="keboola/cli"
PKG="keboola-cli"
DIST="keboola_cli" # normalized distribution name used in the wheel filename
PYPI_JSON_URL="https://pypi.org/pypi/${PKG}/json"

# ---------------------------------------------------------------------------
# Presentation helpers (issue: first-run UX -- "quiet the wall + brand + next
# steps"). Everything here writes to stderr, same as info(), so a caller that
# redirects stdout (e.g. `| tee`) still sees the human-facing output and the
# stdout stream stays clean.
# ---------------------------------------------------------------------------

# Verbose: env var OR --verbose/-v argument (supports `... | sh -s -- --verbose`).
VERBOSE=0
case "${KBAGENT_INSTALL_VERBOSE:-}" in 1 | true | yes | on) VERBOSE=1 ;; esac
for _arg in "$@"; do
  case "$_arg" in
  -v | --verbose) VERBOSE=1 ;;
  esac
done

# Colour only on a terminal and when NO_COLOR is unset.
if [ -t 2 ] && [ -z "${NO_COLOR:-}" ]; then
  BOLD=$(printf '\033[1m')
  DIM=$(printf '\033[2m')
  BLUE=$(printf '\033[38;5;39m')
  GREEN=$(printf '\033[32m')
  RED=$(printf '\033[31m')
  RESET=$(printf '\033[0m')
else
  BOLD='' DIM='' BLUE='' GREEN='' RED='' RESET=''
fi

# Use Unicode glyphs only under a UTF-8 locale; fall back to ASCII otherwise so
# the banner never renders as mojibake on a legacy terminal.
UTF8=0
case "${LC_ALL:-${LC_CTYPE:-${LANG:-}}}" in *UTF-8* | *utf-8* | *UTF8* | *utf8*) UTF8=1 ;; esac
if [ "$UTF8" -eq 1 ]; then CHECK='✓'; CROSS='✗'; ARROW='→'; else CHECK='OK'; CROSS='x'; ARROW='->'; fi

LOG_FILE=$(mktemp 2>/dev/null || echo "/tmp/kbagent-install.$$.log")
_BG_PID="" # pid of the currently-backgrounded step, for interrupt cleanup

# Fractional sleep is not guaranteed by POSIX; probe once and fall back to 1s
# so the spinner never busy-loops on a shell whose `sleep` rejects "0.1".
if sleep 0.1 2>/dev/null; then SPIN_DELAY=0.1; else SPIN_DELAY=1; fi

info() { printf '%s\n' "$*" >&2; }

banner() {
  printf '\n' >&2
  if [ "$UTF8" -eq 1 ]; then
    printf '%s\n' "${BLUE}   ██╗  ██╗███████╗██████╗  ██████╗  ██████╗ ██╗      █████╗ ${RESET}" >&2
    printf '%s\n' "${BLUE}   ██║ ██╔╝██╔════╝██╔══██╗██╔═══██╗██╔═══██╗██║     ██╔══██╗${RESET}" >&2
    printf '%s\n' "${BLUE}   █████╔╝ █████╗  ██████╔╝██║   ██║██║   ██║██║     ███████║${RESET}" >&2
    printf '%s\n' "${BLUE}   ██╔═██╗ ██╔══╝  ██╔══██╗██║   ██║██║   ██║██║     ██╔══██║${RESET}" >&2
    printf '%s\n' "${BLUE}   ██║  ██╗███████╗██████╔╝╚██████╔╝╚██████╔╝███████╗██║  ██║${RESET}" >&2
    printf '%s\n' "${BLUE}   ╚═╝  ╚═╝╚══════╝╚═════╝  ╚═════╝  ╚═════╝ ╚══════╝╚═╝  ╚═╝${RESET}" >&2
  else
    printf '%s\n' "${BLUE}   K E B O O L A   C L I${RESET}" >&2
  fi
  printf '%s\n' "${DIM}           the agent-native command line for your data platform${RESET}" >&2
  printf '\n' >&2
}

# Spinner shown while a long step runs (TTY only).
_spin() {
  _spid=$1
  _smsg=$2
  _chars='|/-\'
  _i=0
  while kill -0 "$_spid" 2>/dev/null; do
    _i=$(((_i + 1) % 4))
    _c=$(printf '%s' "$_chars" | cut -c $((_i + 1)))
    printf '\r  %s %s ' "$_smsg" "$_c" >&2
    sleep "$SPIN_DELAY"
  done
}

# run_step "Message" cmd args...
# Quiet by default: runs the command with output captured to $LOG_FILE and shows
# a spinner, then a single ✓/✗ line. In verbose mode (or when stderr is not a
# TTY, e.g. CI), it streams the full command output instead. Returns the
# command's exit code. MUST be called inside an `if`/`&&`/`||` so `set -e` does
# not abort on an expected failure (e.g. the wheel->source fallback).
run_step() {
  _msg=$1
  shift
  if [ "$VERBOSE" -eq 1 ] || [ ! -t 2 ]; then
    info "$_msg..."
    "$@"
    return $?
  fi
  "$@" >"$LOG_FILE" 2>&1 &
  _pid=$!
  _BG_PID=$_pid
  _spin "$_pid" "$_msg"
  if wait "$_pid"; then _rc=0; else _rc=$?; fi
  _BG_PID=""
  if [ "$_rc" -eq 0 ]; then
    printf '\r  %s%s%s %s            \n' "$GREEN" "$CHECK" "$RESET" "$_msg" >&2
  else
    printf '\r  %s%s%s %s            \n' "$RED" "$CROSS" "$RESET" "$_msg" >&2
  fi
  return $_rc
}

dump_log() {
  [ -f "$LOG_FILE" ] || return 0
  info ""
  info "Full output:"
  sed 's/^/    /' "$LOG_FILE" >&2 2>/dev/null || cat "$LOG_FILE" >&2
}

cleanup() {
  # On Ctrl+C during a step, kill the backgrounded child (e.g. `uv tool install`)
  # so it doesn't keep running orphaned; then remove the temp log.
  [ -n "$_BG_PID" ] && kill "$_BG_PID" 2>/dev/null || true
  rm -f "$LOG_FILE" 2>/dev/null || true
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT TERM

banner

# --- ensure uv (the install backend) --------------------------------------
# uv is required. If missing, auto-install it from the official source (the same
# command we'd otherwise ask you to run) and put it on PATH for the rest of this
# script. Opt out with KBAGENT_NO_UV_BOOTSTRAP=1 to manage uv yourself.
ensure_uv() {
  command -v uv >/dev/null 2>&1 && return 0

  if [ "${KBAGENT_NO_UV_BOOTSTRAP:-}" = "1" ]; then
    info "${RED}error:${RESET} 'uv' not found and KBAGENT_NO_UV_BOOTSTRAP=1 is set."
    info "  Install uv then re-run:  curl -LsSf https://astral.sh/uv/install.sh | sh"
    return 1
  fi
  if ! command -v curl >/dev/null 2>&1; then
    info "${RED}error:${RESET} need 'uv' or 'curl' on PATH to bootstrap; found neither."
    return 1
  fi

  info "${DIM}'uv' not found -- installing it (one-time, from astral.sh)...${RESET}"
  if ! run_step "Installing uv (the install backend)" \
    sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'; then
    info "${RED}error:${RESET} could not install uv automatically."
    info "  Install it manually then re-run:  curl -LsSf https://astral.sh/uv/install.sh | sh"
    return 1
  fi

  # uv installs into ~/.local/bin (with an env file); make it visible to THIS shell.
  [ -f "$HOME/.local/bin/env" ] && . "$HOME/.local/bin/env" 2>/dev/null || true
  case ":$PATH:" in
  *":$HOME/.local/bin:"*) : ;;
  *) PATH="$HOME/.local/bin:$PATH" && export PATH ;;
  esac

  # Fresh uv install: prefer uv-managed Python so a wrong-arch system Python can't
  # break the build (UT-4281 "Bad CPU type"). Overridable; set only on bootstrap so
  # users who already have uv keep their existing Python selection.
  : "${UV_PYTHON_PREFERENCE:=only-managed}"
  export UV_PYTHON_PREFERENCE

  command -v uv >/dev/null 2>&1
}

if ! ensure_uv; then
  info ""
  info "${RED}Cannot continue without uv.${RESET} See https://docs.astral.sh/uv/ to install it."
  exit 1
fi

# Pick the install spec. [server] pulls in FastAPI/uvicorn so `kbagent serve`
# (REST + UI) works; KBAGENT_NO_SERVER=1 opts out for a lighter install.
if [ "${KBAGENT_NO_SERVER:-}" = "1" ]; then
  spec="$PKG"
else
  spec="${PKG}[server]"
fi

# --- resolve the version -----------------------------------------------------
# `info.version` of the PyPI JSON API is the highest stable version. PyPI returns
# compact JSON whose `info` object comes first; the description inside it is a
# JSON string, so a "version" key quoted there is escaped and does not match.
# Anything that is not a plain X.Y.Z[.postN] version is rejected.
resolve_version() {
  curl -fsSL "$PYPI_JSON_URL" 2>/dev/null |
    grep -o '"version": *"[^"]*"' |
    head -n 1 |
    sed 's/.*"\([^"]*\)"$/\1/' |
    grep -E '^[0-9]+\.[0-9]+\.[0-9]+(\.post[0-9]+)?$' || true
}

info "${DIM}Resolving the latest ${PKG} version...${RESET}"
version=$(resolve_version)

# --- install --------------------------------------------------------------
# --compile-bytecode: a wheel holds .py files only. Without it, Python compiles
# them on the first run of kbagent, which then takes about a second longer.
installed=0
if [ -n "$version" ]; then
  wheel_url="https://github.com/${REPO}/releases/download/v${version}/${DIST}-${version}-py3-none-any.whl"
  # Confirm the asset exists before committing to it (the wheel is attached a few
  # minutes after the release is created).
  if curl -fsSL -I "$wheel_url" >/dev/null 2>&1; then
    if run_step "Installing kbagent v${version} (prebuilt wheel)" \
      uv tool install --force --compile-bytecode "${spec} @ ${wheel_url}"; then
      installed=1
    else
      info "${DIM}Prebuilt wheel install failed; installing from PyPI.${RESET}"
    fi
  else
    info "${DIM}No prebuilt wheel for v${version} yet; installing from PyPI.${RESET}"
  fi
  if [ "$installed" -ne 1 ]; then
    if run_step "Installing kbagent v${version} from PyPI" \
      uv tool install --force --compile-bytecode "${spec}==${version}"; then
      installed=1
    fi
  fi
  # Last resort: the source build of the resolved tag, never the default branch.
  if [ "$installed" -ne 1 ]; then
    if run_step "Building kbagent v${version} from source (this can take a few minutes on WSL)" \
      uv tool install --force --compile-bytecode "${spec} @ git+https://github.com/${REPO}@v${version}"; then
      installed=1
    fi
  fi
else
  info "${DIM}Could not resolve the latest version; installing the newest stable version from PyPI.${RESET}"
  if run_step "Installing kbagent from PyPI" \
    uv tool install --force --compile-bytecode "${spec}"; then
    installed=1
  fi
fi

if [ "$installed" -ne 1 ]; then
  info ""
  info "${RED}Install failed.${RESET} Re-run with KBAGENT_INSTALL_VERBOSE=1 for details, or see:"
  info "  https://github.com/${REPO}/issues"
  dump_log
  exit 1
fi

# --- summary + next steps -------------------------------------------------
# Report the executable this run installed. `kbagent` on PATH can be another
# install (another channel, or UV_TOOL_BIN_DIR pointing elsewhere).
bin_dir=$(uv tool dir --bin 2>/dev/null || true)
bin_dir=${bin_dir%/}
[ -n "$bin_dir" ] || bin_dir="$HOME/.local/bin"
bin_path="$bin_dir/kbagent"
path_bin=$(command -v kbagent 2>/dev/null || true)
# uv could not name its bin directory: show what PATH finds instead.
if [ ! -x "$bin_path" ] && [ -n "$path_bin" ]; then bin_path=$path_bin; fi
ver_str=$("$bin_path" --version 2>/dev/null || echo "kbagent installed")

info ""
printf '  %s%s%s %s%s%s  %s  %s\n' "$GREEN" "$CHECK" "$RESET" "$BOLD" "$ver_str" "$RESET" "$ARROW" "$bin_path" >&2
printf '  %sno sudo required%s\n' "$DIM" "$RESET" >&2
if [ -n "$path_bin" ] && ! [ "$path_bin" -ef "$bin_path" ]; then
  path_ver=$("$path_bin" --version 2>/dev/null || echo "kbagent")
  info ""
  info "  ${BOLD}warning:${RESET} ${path_ver} at ${path_bin} comes first on PATH,"
  info "  so 'kbagent' runs that one. Remove it, or put ${bin_dir} before it on PATH."
fi
info ""
printf '  %sNext steps%s\n' "$BOLD" "$RESET" >&2
printf '    %sIn Claude Code:%s %s/kbagent:setup%s   %s# connect + verify in one command%s\n' "$DIM" "$RESET" "$BOLD" "$RESET" "$DIM" "$RESET" >&2
printf '    %s(needs the plugin:%s %skbagent doctor%s %sprints the exact /plugin commands)%s\n' "$DIM" "$RESET" "$BOLD" "$RESET" "$DIM" "$RESET" >&2
info ""
printf '  %sOr do it by hand%s\n' "$BOLD" "$RESET" >&2
printf '    %skbagent auth login%s --stack https://connection.keboola.com --register-projects   %s# connect a project (browser login)%s\n' "$BOLD" "$RESET" "$DIM" "$RESET" >&2
printf '    %sCI / headless (legacy Storage token):%s kbagent project add --alias myproject \\\n' "$DIM" "$RESET" >&2
printf '        --url https://connection.keboola.com --legacy-token --token-stdin   %s\n' "$RESET" >&2
printf '    %skbagent --help%s     %s# see everything you can do%s\n' "$BOLD" "$RESET" "$DIM" "$RESET" >&2
printf '    %skbagent doctor%s     %s# verify your setup%s\n' "$BOLD" "$RESET" "$DIM" "$RESET" >&2
info ""

if ! command -v kbagent >/dev/null 2>&1; then
  info "${DIM}Note: open a new shell (or 'source \$HOME/.local/bin/env') so 'kbagent' is on PATH.${RESET}"
fi
