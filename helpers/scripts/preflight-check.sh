#!/usr/bin/env bash
# Daily pre-flight check (read-only). Emits a markdown fact sheet to stdout.
# Never prints API key values. Does not modify repo files or Kanban state.
set -uo pipefail

export PATH="/opt/hermes/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
HERMES_BIN="$(command -v hermes 2>/dev/null || echo /opt/hermes/bin/hermes)"
ENV_FILE="${HERMES_HOME:-/opt/data}/.env"

# Load container env file without echoing values (only fills variables).
if [[ -f "$ENV_FILE" ]]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE" 2>/dev/null || true
    set +a
fi

CORAL_KEY="${CORALBRICKS_API_KEY:-${HERMES_CUSTOM_INFERENCE_CORALBRICKS_AI_893AFC38_API_KEY:-}}"
ZEN_KEY="${OPENCODE_ZEN_API_KEY:-}"

TMPDIR="${TMPDIR:-/opt/data/cache/scratch}"
mkdir -p "$TMPDIR"
WORK="$(mktemp -d "$TMPDIR/preflight.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

NOW_UTC="$(date -u +%FT%TZ)"
TODAY_UTC="$(date -u +%F)"
TZNAME="$(date +%Z)"

sanitize() {
    # $1=file, $2=secret ; prints file content with secret redacted (never echo secret)
    python3 - "$1" "$2" <<'PY'
import sys
p, secret = sys.argv[1], sys.argv[2]
try:
    s = open(p, encoding='utf-8', errors='replace').read()
except Exception:
    s = ''
if secret:
    s = s.replace(secret, '<redacted>')
sys.stdout.write(s)
PY
}

short_body() {
    # $1=file $2=secret ; concise error/success excerpt
    python3 - "$1" "$2" <<'PY'
import json, sys
p, secret = sys.argv[1], sys.argv[2]
try:
    raw = open(p, encoding='utf-8', errors='replace').read()
except Exception:
    raw = ''
if secret:
    raw = raw.replace(secret, '<redacted>')
msg = raw.strip().replace('\n', ' ')
try:
    d = json.loads(raw)
    if isinstance(d, dict):
        err = d.get('error')
        if isinstance(err, dict):
            et = err.get('type') or err.get('code') or ''
            em = err.get('message') or ''
            msg = f"{et}: {em}" if et else str(em)
        elif isinstance(err, str):
            msg = err
        elif 'choices' in d:
            ch = d.get('choices') or []
            content = ''
            if ch and isinstance(ch[0], dict):
                m = ch[0].get('message') or {}
                content = m.get('content') or ''
            msg = f"ok; model={d.get('model','?')}; reply={str(content)[:40]!r}"
        elif 'data' in d:
            data = d.get('data') or []
            ids = [x.get('id') for x in data if isinstance(x, dict)][:5]
            msg = f"ok; models={len(data)}; sample={ids}"
except Exception:
    pass
msg = ' '.join(msg.split())
print(msg[:260])
PY
}

classify() {
    # $1=http code $2=curl exit (a third snippet argument is accepted and ignored)
    code="$1"
    rc="$2"
    if [[ "$rc" == "28" || "$rc" == "124" ]]; then
        echo "timeout"; return
    fi
    if [[ "$rc" != "0" ]]; then
        echo "connection_error(curl_rc=$rc)"; return
    fi
    case "$code" in
    200 | 201) echo "ok" ;;
    401) echo "auth_error(401)" ;;
    403) echo "forbidden(403)" ;;
    429) echo "rate_limited(429)" ;;
    000) echo "no_response" ;;
    *) echo "http_$code" ;;
    esac
}

probe() {
    # $1=label $2=base_url $3=model $4=key $5=key_env_label
    local label="$1" base="$2" model="$3" key="$4" key_src="$5"
    echo "### $label"
    if [[ -z "$key" ]]; then
        echo "- key: MISSING (no value found in container env for $key_src)"
        echo "- chat: NOT RUN (missing key)"
        echo "- models: NOT RUN (missing key)"
        return
    fi
    echo "- key: present via $key_src (value redacted)"
    local ua='Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'

    # 1-token chat completion
    # Unique empty body file per probe: reusing one path left the previous
    # provider's JSON behind when curl failed (HTTP 000), showing a stale "ok".
    local chat_body
    chat_body="$(mktemp "$WORK/chat.XXXXXX.json")"
    local chat_meta
    chat_meta="$(curl -sS --max-time 30 -A "$ua" \
        -o "$chat_body" -w '%{http_code} %{time_total} %{exitcode}' \
        -H "Authorization: Bearer $key" -H 'Content-Type: application/json' \
        -d "{\"model\":\"$model\",\"messages\":[{\"role\":\"user\",\"content\":\"ping\"}],\"max_tokens\":1}" \
        "${base%/}/chat/completions" 2>"$WORK/chat.err")"
    local chat_code chat_time chat_rc
    read -r chat_code chat_time chat_rc <<<"$chat_meta"
    chat_rc="${chat_rc:-0}"
    local chat_snip
    chat_snip="$(short_body "$chat_body" "$key")"
    if [[ ! -s "$chat_body" && -s "$WORK/chat.err" ]]; then
        chat_snip="$(sanitize "$WORK/chat.err" "$key" | tr '\n' ' ' | cut -c1-260)"
    fi
    local chat_ms
    chat_ms="$(python3 -c 'import sys; print(round(float(sys.argv[1])*1000))' "${chat_time:-0}")"
    echo "- chat ($model, max_tokens=1): HTTP ${chat_code:-000} | ${chat_ms} ms | $(classify "${chat_code:-000}" "$chat_rc" "$chat_snip") | $chat_snip"

    # /models ping
    local models_body
    models_body="$(mktemp "$WORK/models.XXXXXX.json")"
    local models_meta
    models_meta="$(curl -sS --max-time 30 -A "$ua" \
        -o "$models_body" -w '%{http_code} %{time_total} %{exitcode}' \
        -H "Authorization: Bearer $key" \
        "${base%/}/models" 2>"$WORK/models.err")"
    local m_code m_time m_rc
    read -r m_code m_time m_rc <<<"$models_meta"
    m_rc="${m_rc:-0}"
    local m_snip
    m_snip="$(short_body "$models_body" "$key")"
    if [[ ! -s "$models_body" && -s "$WORK/models.err" ]]; then
        m_snip="$(sanitize "$WORK/models.err" "$key" | tr '\n' ' ' | cut -c1-260)"
    fi
    local m_ms
    m_ms="$(python3 -c 'import sys; print(round(float(sys.argv[1])*1000))' "${m_time:-0}")"
    echo "- models: HTTP ${m_code:-000} | ${m_ms} ms | $(classify "${m_code:-000}" "$m_rc" "$m_snip") | $m_snip"
}

echo "## Pre-flight facts"
echo "- timestamp_utc: $NOW_UTC"
echo "- date_utc: $TODAY_UTC"
echo "- timezone: $TZNAME"
echo "- host: $(hostname 2>/dev/null || echo unknown)"
echo

echo "## Provider pings"
probe "CoralBricks (primary)" "https://inference.coralbricks.ai/v1" "deepseek-v4.1-flash-value" "$CORAL_KEY" "CORALBRICKS_API_KEY"
echo
probe "OpenCode Zen (fallback)" "https://opencode.ai/zen/v1" "deepseek-v4.1-flash-free" "$ZEN_KEY" "OPENCODE_ZEN_API_KEY"
echo

echo "## Fallback chain (\`hermes fallback list\`)"
"$HERMES_BIN" fallback list 2>&1 | sed -E 's/(sk-[A-Za-z0-9_-]+|oc_[A-Za-z0-9_-]+|cb_[A-Za-z0-9_-]+)/<redacted>/g' | head -30
echo

echo "## Gateway status (\`hermes gateway status\`)"
"$HERMES_BIN" gateway status 2>&1 | sed -E 's/(sk-[A-Za-z0-9_-]+|oc_[A-Za-z0-9_-]+|cb_[A-Za-z0-9_-]+)/<redacted>/g' | head -20
echo

echo "## Cron scheduler status (\`hermes cron status\`)"
"$HERMES_BIN" cron status 2>&1 | sed -E 's/(sk-[A-Za-z0-9_-]+|oc_[A-Za-z0-9_-]+|cb_[A-Za-z0-9_-]+)/<redacted>/g' | head -20
echo

REPO="/workspace/nixy-edge"
echo "## Repo status (\`$REPO\`)"
if [[ -d "$REPO/.git" ]]; then
    branch="$(git -C "$REPO" rev-parse --abbrev-ref HEAD 2>&1)"
    head_short="$(git -C "$REPO" rev-parse --short HEAD 2>&1)"
    porcelain="$(git -C "$REPO" status --porcelain 2>&1)"
    if [[ -z "$porcelain" ]]; then
        worktree="clean"
        dirty_count=0
    else
        worktree="dirty"
        dirty_count="$(printf '%s\n' "$porcelain" | grep -c . || true)"
    fi
    echo "- branch: $branch"
    echo "- head_short: $head_short"
    echo "- worktree: $worktree ($dirty_count changed path(s))"
    if [[ -n "$porcelain" ]]; then
        echo "- status_lines:"
        printf '%s\n' "$porcelain" | head -20 | sed 's/^/  - /'
    fi
else
    echo "- path_exists: no (not a git repository at $REPO)"
fi
