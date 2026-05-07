#!/usr/bin/env bash
# Build the bot image for linux/amd64, ship it to a remote host over SSH,
# load it, and (re)start the container. Designed for a Contabo VPS but
# works against any host with Docker installed.
#
# First-time setup:
#   1. cp deploy.config.example deploy.config   # then edit SSH_HOST etc.
#   2. cp .env.example .env                     # then fill in real tokens
#   3. ./deploy.sh
#
# Subsequent deploys: just `./deploy.sh`.

set -euo pipefail

# ---- locate ourselves ------------------------------------------------------

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &> /dev/null && pwd)"
cd "$SCRIPT_DIR"

CONFIG_FILE="${SCRIPT_DIR}/deploy.config"
if [[ ! -f "$CONFIG_FILE" ]]; then
  cat <<EOF >&2
ERROR: deploy.config not found.

  cp deploy.config.example deploy.config

Then edit it. If you already have an SSH alias (e.g. you can run
'ssh Contabo'), you only need:

  SSH_TARGET="Contabo"
  REMOTE_DIR="/root/SlackBot"
EOF
  exit 1
fi
# shellcheck disable=SC1090
source "$CONFIG_FILE"

: "${REMOTE_DIR:=/root/SlackBot}"

# Two ways to specify the remote:
#   (A) SSH_TARGET="Contabo"           — uses ~/.ssh/config for user/port/key
#   (B) SSH_HOST + (optional) SSH_USER, SSH_PORT, SSH_KEY
SSH_OPTS=(-o ServerAliveInterval=30 -o StrictHostKeyChecking=accept-new)
SCP_OPTS=(-o StrictHostKeyChecking=accept-new)

if [[ -n "${SSH_TARGET:-}" ]]; then
  REMOTE="$SSH_TARGET"
  # Honor user/port/key from ~/.ssh/config — don't override.
elif [[ -n "${SSH_HOST:-}" ]]; then
  SSH_USER="${SSH_USER:-root}"
  SSH_PORT="${SSH_PORT:-22}"
  REMOTE="${SSH_USER}@${SSH_HOST}"
  SSH_OPTS+=(-p "$SSH_PORT")
  SCP_OPTS+=(-P "$SSH_PORT")
  if [[ -n "${SSH_KEY:-}" ]]; then
    SSH_OPTS+=(-i "$SSH_KEY")
    SCP_OPTS+=(-i "$SSH_KEY")
  fi
else
  echo "ERROR: deploy.config must set either SSH_TARGET or SSH_HOST." >&2
  exit 1
fi

echo "==> Deploy target: ${REMOTE}  →  ${REMOTE_DIR}"

# ---- preflight: .env -------------------------------------------------------

if [[ ! -f .env ]]; then
  echo "ERROR: .env not found in $SCRIPT_DIR" >&2
  echo "  cp .env.example .env  # then fill in real tokens" >&2
  exit 1
fi

require_env_var() {
  local name="$1"
  local val
  # Read the value (right of first '=' on the matching line)
  val="$(grep -E "^${name}=" .env | head -1 | cut -d= -f2- || true)"
  # Strip optional surrounding quotes
  val="${val%\"}"; val="${val#\"}"
  val="${val%\'}"; val="${val#\'}"
  if [[ -z "$val" || "$val" == *REPLACE_ME* || "$val" == "xoxb-..." || "$val" == "xapp-..." || "$val" == "sk-..." ]]; then
    echo "  - ${name} is missing or still a placeholder" >&2
    return 1
  fi
}

echo "==> Validating .env..."
errs=0
for v in SLACK_BOT_TOKEN SLACK_APP_TOKEN OPENAI_API_KEY OPENAI_BASE_URL OPENAI_MODEL; do
  require_env_var "$v" || errs=$((errs + 1))
done
if [[ $errs -gt 0 ]]; then
  echo "ERROR: fix the above values in .env before deploying." >&2
  exit 1
fi
echo "    .env looks good."

# ---- preflight: docker -----------------------------------------------------

if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: docker not installed locally." >&2
  exit 1
fi
if ! docker buildx version >/dev/null 2>&1; then
  echo "ERROR: docker buildx not available. Install Docker Desktop, or run:" >&2
  echo "  docker buildx create --name multiarch --use" >&2
  exit 1
fi

# ---- build for linux/amd64 -------------------------------------------------

IMAGE="slack-summary-bot:latest"
TAR_FILE="slack-summary-bot.tar.gz"

echo "==> Building ${IMAGE} for linux/amd64..."
docker buildx build \
  --platform linux/amd64 \
  --tag "${IMAGE}" \
  --load \
  .

# ---- save to tarball -------------------------------------------------------

echo "==> Saving image to ${TAR_FILE}..."
docker save "${IMAGE}" | gzip > "${TAR_FILE}"
ls -lh "${TAR_FILE}"

# ---- transfer --------------------------------------------------------------

echo "==> Ensuring remote dir exists: ${REMOTE_DIR}"
ssh "${SSH_OPTS[@]}" "${REMOTE}" "mkdir -p ${REMOTE_DIR}/data"

echo "==> Copying files to ${REMOTE}:${REMOTE_DIR}"
# Ship the image, the prod compose file (renamed to docker-compose.yml on
# the server), and .env. We never copy the Python source — the image has it.
scp "${SCP_OPTS[@]}" \
  "${TAR_FILE}" \
  "${REMOTE}:${REMOTE_DIR}/${TAR_FILE}"
scp "${SCP_OPTS[@]}" \
  docker-compose.prod.yml \
  "${REMOTE}:${REMOTE_DIR}/docker-compose.yml"
scp "${SCP_OPTS[@]}" \
  .env \
  "${REMOTE}:${REMOTE_DIR}/.env"

# ---- remote: load image and restart ---------------------------------------

echo "==> Loading image and (re)starting on remote..."
ssh "${SSH_OPTS[@]}" "${REMOTE}" bash -s <<EOF
set -euo pipefail
cd "${REMOTE_DIR}"

if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: docker not installed on the remote host." >&2
  echo "Install with:  curl -fsSL https://get.docker.com | sh" >&2
  exit 1
fi

# Detect compose v2 vs legacy docker-compose
if docker compose version >/dev/null 2>&1; then
  DC=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  DC=(docker-compose)
else
  echo "ERROR: neither 'docker compose' nor 'docker-compose' is installed." >&2
  exit 1
fi

echo "Loading image from ${TAR_FILE}..."
gunzip -c "${TAR_FILE}" | docker load

echo "Recreating container..."
"\${DC[@]}" down --remove-orphans || true
"\${DC[@]}" up -d

echo
"\${DC[@]}" ps

# Clean up old dangling images so /var doesn't fill up over time
docker image prune -f >/dev/null 2>&1 || true
EOF

# ---- local cleanup ---------------------------------------------------------

rm -f "${TAR_FILE}"

cat <<EOF

==> Deploy complete.

Tail logs:
  ssh ${REMOTE} 'cd ${REMOTE_DIR} && docker compose logs -f'

Run a one-shot ingest (after the bot is invited to channels):
  ssh ${REMOTE} 'cd ${REMOTE_DIR} && docker compose run --rm ingest --days 90'

Restart later:
  ssh ${REMOTE} 'cd ${REMOTE_DIR} && docker compose restart'
EOF
