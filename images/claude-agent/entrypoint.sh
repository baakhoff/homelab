#!/usr/bin/env bash
# Entrypoint for a Claude Code agent pod. One pod = one slot.
#
# Required environment (set in the slot's Deployment):
#   PROJECT           short name: the checkout directory and the session title
#   CLAUDE_CONFIG_DIR where the CLI keeps its login and state (set in the image)
# Optional:
#   REPO_URL          a repo to clone on the first start. Omit it for a GENERAL
#                     slot: the pod comes up with an empty ~/work and you clone
#                     whatever you want from inside a session. See the runbook
#                     for what that costs - it is the worktree spawn, below.
#   GH_TOKEN          fine-grained GitHub token. If present, gh becomes git's
#                     credential helper so clone and push work on private repos.
#                     A general slot usually wants `gh auth login` inside the
#                     pod instead: it persists on the volume, covers every repo
#                     the account can see, and puts no repo name in this repo.
#   PERMISSION_MODE   starting permission mode for the server's sessions.
#                     Default acceptEdits: file edits are automatic, shell
#                     commands still ask - and the ask reaches the phone.
set -euo pipefail

: "${PROJECT:?PROJECT must be set}"
: "${CLAUDE_CONFIG_DIR:?CLAUDE_CONFIG_DIR must be set}"

# PROJECT names a directory under ~/work and is used to clean up after a failed
# clone, so it has to be a plain name. Rejected here rather than assumed safe
# further down, where the check would be a comment instead of a check.
case "$PROJECT" in
  */* | .*) echo "PROJECT must be a plain name, got '$PROJECT'" >&2; exit 1 ;;
esac

mkdir -p "$CLAUDE_CONFIG_DIR"

if [ -n "${GH_TOKEN:-}" ]; then
  gh auth setup-git
fi

# Every pod works in ~/work/$PROJECT, repo or not. The name of that directory
# is what the Remote Control header and the entry in the app are called, so a
# slot starting one level up in ~/work reported itself as "work" - and five
# slots doing that are indistinguishable from each other, which defeats naming
# them at all.
work="$HOME/work/$PROJECT"

if [ -z "${REPO_URL:-}" ]; then
  # Say which mode this is, because the log is the only place it shows. Dropped
  # by accident when the working directory moved into $PROJECT, and missed
  # immediately: with no startup line a slot's log opens on the bootstrap wait,
  # and the only way left to ask what a running pod is doing was to read
  # /proc/1/cwd.
  echo "no REPO_URL: general slot, working in $work"
elif [ ! -d "$work/.git" ]; then
  if [ -d "$work" ] && [ -n "$(ls -A "$work" 2>/dev/null)" ]; then
    # Refuse rather than clone over it. This is the path a slot takes when it
    # is PROMOTED to a project by gaining a REPO_URL, and by then the directory
    # holds whatever was worked on while it was a slot. Cloning is impossible
    # here anyway (git wants an empty target), but the failed-clone cleanup
    # below would then delete the lot, so the check has to come first.
    echo "NOT cloning $REPO_URL:"
    echo "  $work already exists, is not empty, and holds no git repository."
    echo "  It is most likely work from when this pod was a general slot."
    echo "  Move it aside and restart the pod, or clone where you want it."
  else
    echo "first start: cloning $REPO_URL into $work"
    # A failed clone must not kill the pod. Under `set -e` it would, and the
    # pod would CrashLoopBackOff on the one thing you cannot fix from outside:
    # the bootstrap below is interactive and needs a running container to
    # `kubectl exec` into. A private repo with no GH_TOKEN fails exactly here,
    # and the fix - `gh auth login` inside the pod - is unreachable if the pod
    # is not up. So warn and carry on; restarting retries.
    if ! git clone "$REPO_URL" "$work"; then
      echo "clone FAILED: $REPO_URL"
      echo "  the pod stays up so you can fix it. Most likely the repo is"
      echo "  private and this pod has no credentials: exec in, run"
      echo "  'gh auth login', then restart the pod and the clone is retried."
      # Clear the debris so the retry is not refused with "already exists and
      # is not an empty directory". Safe only because of the branch above: the
      # directory was absent or empty a moment ago, so everything in it now was
      # written by the clone that just failed.
      rm -rf -- "$work"
    fi
  fi
fi

mkdir -p "$work"
cd "$work"

# Tell Prometheus when this pod's login runs out (login-metrics says why).
# Started before the waits below, so a pod that is waiting for a login is
# reported too. In the background and detached from the terminal: the server
# this script becomes at the end must be the only reader of it.
login-metrics < /dev/null > /dev/null 2>&1 &

# The one-time bootstrap is interactive and this script cannot do it:
# `claude auth login` needs a browser round-trip, and both the workspace-trust
# dialog and Remote Control's "Enable Remote Control? (y/n)" want a person.
# Until someone has done those inside the pod and dropped the marker file,
# this waits and says so. The steps are in docs/runbooks/agent-pods.md.
marker="$CLAUDE_CONFIG_DIR/.remote-control-enabled"
while [ ! -f "$marker" ]; do
  echo "not bootstrapped yet: waiting for $marker (docs/runbooks/agent-pods.md)"
  sleep 60
done

# Mobile push notifications are off until someone turns them on in /config,
# and server mode has no terminal to run /config in. Turned on here, in the
# settings file on the volume, only where the key is absent: a choice made
# by hand afterwards, either way, is left alone.
#   agentPushNotifEnabled   - Claude may push when it decides to
#   inputNeededNotifEnabled - a push when a permission prompt or a question
#                             is waiting
settings="$CLAUDE_CONFIG_DIR/settings.json"
[ -s "$settings" ] || echo '{}' > "$settings"
if updated=$(jq 'reduce ("agentPushNotifEnabled", "inputNeededNotifEnabled") as $k (.; if has($k) then . else .[$k] = true end)' "$settings"); then
  if [ "$updated" != "$(jq . "$settings")" ]; then
    printf '%s\n' "$updated" > "$settings.tmp" && mv "$settings.tmp" "$settings"
    echo "settings: mobile push notifications turned on"
  fi
else
  echo "settings: $settings is not valid JSON, left as it is"
fi

# A connector that failed to sign in once is remembered in this file, and
# every session then reports it as needing authentication although its calls
# work. Starting clean costs one sign-in check per connector.
rm -f "$CLAUDE_CONFIG_DIR/mcp-needs-auth-cache.json"

# A login can lapse on a pod that was bootstrapped long ago - the stored
# token expires or is revoked - and `claude remote-control` then exits at
# once with "You must be logged in". Left to that, the pod restarts every
# few minutes for ever (slot-3 did, 191 times in sixteen hours), and it
# cannot be fixed from outside: there is no running container to exec into.
# So this waits instead, like the bootstrap wait above, and says what to do.
# The server starts by itself within a minute of the login.
until claude auth status 2>/dev/null | jq -e '.loggedIn == true' > /dev/null; do
  echo "not logged in: run this, then wait a minute:"
  echo "  kubectl -n agents exec -it deploy/$PROJECT -- claude auth login"
  sleep 60
done

# --spawn worktree gives every session started from a device its own git
# worktree, so two sessions on one project never edit the same files. It needs
# a repository at the working directory to branch from, which a general slot
# does not have, so it is passed only when there is one. A slot that settles
# into one project earns it back by gaining a REPO_URL - a one-line edit to its
# Deployment, after which the clone is on the volume already.
spawn=()
if [ -d "$work/.git" ]; then
  spawn=(--spawn worktree)
fi

# Server mode: no terminal UI, sessions are served to claude.ai/code and the
# Claude app.
rc=(--name "$PROJECT" "${spawn[@]}" --permission-mode "${PERMISSION_MODE:-acceptEdits}")

# Reattach first. A pod is replaced more often than anyone asks for it - kured
# drains a node for every kernel fix, and every agent pod on it goes - and a
# fresh server is a new session in the app: the chat that was open shows "Your
# computer is no longer connected", and getting back to it took New session
# and /resume. `--continue` reattaches the session this server last recorded
# for the directory instead, so the open chat simply carries on. It is the
# one session, not all of them: another chat from the same pod still needs
# /resume. And only one recorded in roughly the last four hours.
#
# When there is nothing to reattach, --continue exits at once with an error,
# and the server then starts fresh as before. So it runs as a child rather
# than with exec, and a quick exit means "start fresh"; once it has run for a
# minute it was serving, and its exit is the container's - the next start
# reattaches again. The trap passes Kubernetes' SIGTERM on, which bash as
# PID 1 would otherwise ignore, and the pod would wait out its grace period.
# A quick failure for another reason - DNS down while a node drains - fails
# the fresh start the same way, the container restarts, and the session it
# had is still there to reattach to.
stopping=""
claude remote-control --continue "${rc[@]}" &
child=$!
trap 'stopping=1; kill -TERM "$child" 2>/dev/null || true' TERM INT
started=$SECONDS
status=0
wait "$child" || status=$?
while kill -0 "$child" 2>/dev/null; do
  wait "$child" || status=$?
done
trap - TERM INT
if [ -n "$stopping" ] || (( SECONDS - started >= 60 )); then
  exit "$status"
fi
echo "nothing to reattach (exit $status): starting a new session"
exec claude remote-control "${rc[@]}"
