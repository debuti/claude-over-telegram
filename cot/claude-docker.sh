#!/usr/bin/env bash
# Stands in for the claude CLI: runs it inside the conversation's container, which only
# sees the conversation's folder and the user's Claude/git settings. The SDK starts this
# in the conversation's folder and talks to it over stdin/stdout, as it would to claude.
#
# The container outlives this process: Claude is started in it with docker exec, so
# whatever it launched detached (a long test suite, a dev server) keeps running when
# Claude stops, on idle or when the bot restarts. The bot removes the container once
# nothing runs in it. COT_* variables come from cot/container.py.
set -euo pipefail

# This script is read anew on every start, so a bot from before 2.5 (still running until
# restarted) may not pass COT_MEMORY_SWAP: unlimited swap then, rather than failing.
swap="${COT_MEMORY_SWAP:--1}"

# Extra host paths (one per line, "path" or "path:rw"), seen at the same path, read-only
# unless :rw.
mounts="${COT_MOUNTS:-}"

# The folder's own home on the host (a bot from before 2.14 passes none: the image's).
# What Claude installs or sets up there (npm -g, pip --user, caches, tool logins)
# outlives the container.
home="${COT_HOME:-}"

# appd's folder for this project (see appd/appd.py), mounted only if appd serves this very
# path: the agent then deploys its app with the `app` command.
appd="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/appd/$(basename "$PWD")"
[[ -f "$appd/project" && "$(cat "$appd/project")" == "$PWD" ]] || appd=""

# The bot (a service start) and Claude may set up the same container at once: one at a time.
exec 9>"${TMPDIR:-/tmp}/$COT_NAME.lock"
flock 9

# Same image, folder, home, claude binary and extra mounts as the running container, or start
# anew. Limits don't count: docker update changes them in place, without stopping anything.
spec="$COT_IMAGE $PWD $(stat -c %Y "$COT_CLAUDE")"
[[ -z "$home" ]] || spec+=" home:$home"
[[ -z "$mounts" ]] || spec+=" mounts:$(printf %s "$mounts" | md5sum | cut -c1-8)"
[[ -z "$appd" ]] || spec+=" appd"
spec+=" nnp"
# The host's KVM, for the Android image's emulator: only the device, nothing else.
[[ -n "${COT_KVM:-}" && -c /dev/kvm ]] && spec+=" kvm"
current="$(docker container inspect -f '{{.State.Running}} {{index .Config.Labels "cot.spec"}}' "$COT_NAME" 2>/dev/null || true)"
# Starting anew removes the container with everything running in it (a detached build, a
# dev server) and its /tmp. While anything but its keepers (see container.py) runs, keep
# it as it is: the new settings apply once it is idle. Daemons that never quit by
# themselves (adb's server, Gradle's and Kotlin's) don't count: they would keep it forever.
busy() {
    docker top "$COT_NAME" -eo pid,args 2>/dev/null | tail -n +2 \
        | awk '!/adb .*fork-server|GradleDaemon|KotlinCompileDaemon/ {n=$2; sub(".*/", "", n); print n}' \
        | grep -qvxE 'docker-init|sleep|claude'
}
if [[ "$current" == true* && "$current" != "true $spec" ]] && busy; then
    echo "cot: $COT_NAME has older settings but something still runs in it; keeping it until idle" >&2
    current="true $spec"
fi
if [[ "$current" != "true $spec" ]]; then
    docker rm -f "$COT_NAME" >/dev/null 2>&1 || true
    args=(run -d --init --name "$COT_NAME"
        --label cot.agent=1 --label "cot.spec=$spec"
        --user "$(id -u):$(id -g)"
        --network host
        --cpus "$COT_CPUS" --memory "$COT_MEMORY" --memory-swap "$swap"
        --pids-limit 4096 --shm-size 1g
        --security-opt no-new-privileges
        -e HOME="$HOME"
        -v "$PWD:$PWD"
        -v "$COT_CLAUDE:/usr/local/bin/claude:ro"
        -v "$(dirname "$0")/nice-shell.sh:/usr/local/bin/cot-shell:ro")
    [[ "$spec" != *" kvm"* ]] || args+=(--device /dev/kvm --group-add "$(stat -c %g /dev/kvm)")
    [[ -z "$appd" ]] || args+=(-v "$appd:/run/appd" -v "$(dirname "$0")/../appd/app:/usr/local/bin/app:ro")
    if [[ -n "$home" ]]; then
        mkdir -p "$home"
        args+=(-v "$home:$HOME")
    fi
    # A path mounted inside the home needs its mount point there first, made by us:
    # docker would make it as root, and the agent couldn't write next to it.
    bind() {  # bind PATH MODE
        if [[ -n "$home" && "$1" == "$HOME"/* ]]; then
            local point="$home/${1#"$HOME"/}"
            if [[ -d "$1" ]]; then mkdir -p "$point"
            else mkdir -p "$(dirname "$point")"; [[ -e "$point" ]] || touch "$point"; fi
        fi
        args+=(-v "$1:$1:$2")
    }
    mkdir -p "$HOME/.claude"
    bind "$HOME/.claude" rw
    [[ -f "$HOME/.claude.json" ]] && bind "$HOME/.claude.json" rw
    for p in .gitconfig .ssh .config/gh; do
        [[ -e "$HOME/$p" ]] && bind "$HOME/$p" ro
    done
    # Docker mounts parents first, so the conversation's folder stays writable inside one.
    while IFS= read -r m; do
        mode=ro
        [[ "$m" == *:rw ]] && { m="${m%:rw}"; mode=rw; }
        [[ -n "$m" && -e "$m" ]] && bind "$m" "$mode"
    done <<< "$mounts"
    docker "${args[@]}" "$COT_IMAGE" sleep infinity >/dev/null
else
    docker update --cpus "$COT_CPUS" --memory "$COT_MEMORY" --memory-swap "$swap" "$COT_NAME" >/dev/null
fi

# A Claude from an earlier connection may still run: docker exec doesn't stop it when
# the bot goes away. Two on the same conversation answer into the void, so end it.
docker exec "$COT_NAME" sh -c 'pkill -x claude || exit 0
    for _ in 1 2 3 4 5 6 7 8 9 10; do pgrep -x claude >/dev/null || exit 0; sleep 0.5; done
    pkill -9 -x claude' >/dev/null 2>&1 || true

# Only what Claude needs from the bot's environment: never the Telegram token.
exec_args=(exec -i -w "$PWD")
# Binaries from mounted folders first, then those installed in the home (npm -g and
# cargo install go there too, so they outlive the container), then the image's own.
path="/opt/android-sdk/cmdline-tools/latest/bin:/opt/android-sdk/platform-tools:/opt/android-sdk/emulator:/usr/local/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
[[ -z "$home" ]] || {
    path="$HOME/.local/bin:$HOME/.cargo/bin:$path"
    exec_args+=(-e "NPM_CONFIG_PREFIX=$HOME/.local" -e "CARGO_HOME=$HOME/.cargo")
}
[[ -z "${COT_PATH:-}" ]] || path="$COT_PATH:$path"
exec_args+=(-e "PATH=$path")
# Commands below Claude in priority (containers from before 2.7 lack the script).
docker exec "$COT_NAME" test -x /usr/local/bin/cot-shell \
    && exec_args+=(-e CLAUDE_CODE_SHELL_PREFIX=/usr/local/bin/cot-shell)
while IFS= read -r name; do
    case "$name" in
        CLAUDE*|ANTHROPIC*|MCP_*|DISABLE_*|MAX_*|BASH_*|OTEL_*|LANG|LC_*|TZ|TERM|*_PROXY|*_proxy)
            exec_args+=(-e "$name") ;;
    esac
done < <(compgen -e)
# The folder's variables from projects.toml, values taken from our environment by name.
while IFS= read -r name; do
    [[ -z "$name" ]] || exec_args+=(-e "$name")
done <<< "${COT_ENV:-}"

exec 9>&-  # the lock is for the setup, not for Claude's lifetime
exec docker "${exec_args[@]}" "$COT_NAME" claude "$@"
