#!/bin/bash
DIR="$(cd "$(dirname "$0")" && pwd)"
chmod +x "$DIR/install_deps.sh"
exec "$DIR/install_deps.sh"
