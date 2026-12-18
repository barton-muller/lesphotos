#!/bin/sh
# Starts the server. Used by the DSM scheduled task (see deploy/README.md).
#
# sh, not bash: DSM's task scheduler runs a minimal shell and its
# environment is not a login shell, so nothing from .profile is set -
# including PATH, which is why uv is called by absolute path below.
set -e

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$APP_DIR/deploy/lesphotos.env"

[ -f "$ENV_FILE" ] || { echo "missing $ENV_FILE (copy lesphotos.env.example)" >&2; exit 1; }

# shellcheck disable=SC1090
. "$ENV_FILE"
export LESPHOTOS_SECRET LESPHOTOS_DATA_DIR LESPHOTOS_CLIENT_DIST LESPHOTOS_CORS_ORIGINS

UV="${UV:-$HOME/.local/bin/uv}"
[ -x "$UV" ] || { echo "uv not found at $UV - see deploy/README.md" >&2; exit 1; }

cd "$APP_DIR"
# Folders and files the server makes (moments, trash, thumbnails) are shared
# with the library's group, like everything the watcher files. The service
# account's default (077) made them private to it, hiding new moments from the
# library's owner and from Synology Photos.
umask 002
# --app-dir server so `import app` resolves. One app serves the API under /api
# and the built client at /.
exec "$UV" run --no-dev uvicorn app:app \
    --app-dir server \
    --host 0.0.0.0 \
    --port "${LESPHOTOS_PORT:-8001}"
