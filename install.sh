#!/usr/bin/env bash
#
# Shortcut for the container installer.  Run this from a downloaded checkout;
# it does not need Poetry, a compiler or a Python environment on the host.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "$ROOT/deploy/evse-container.sh" install "$@"
