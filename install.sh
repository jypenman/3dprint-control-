#!/bin/bash
# Installs 3dprint-control into ~/.3dprint-control (its own Python environment; nothing system-wide).
# Installing does not talk to the printer.
set -euo pipefail
SRC="$(cd "$(dirname "$0")" && pwd)"
HOME_DIR="$HOME/.3dprint-control"

PY=""
for c in /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3 /usr/local/bin/python3 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'; then PY="$(command -v "$c")"; break; fi
done
[ -z "$PY" ] && { echo "Need Python 3.9 or newer (brew install python)"; exit 1; }
echo "Using $PY ($("$PY" --version))"

mkdir -p "$HOME_DIR"
rm -rf "$HOME_DIR/app.new" && mkdir -p "$HOME_DIR/app.new"
cp -R "$SRC/print_control" "$SRC/tests" "$SRC/examples" "$SRC/requirements.txt" "$HOME_DIR/app.new/"
rm -rf "$HOME_DIR/app" && mv "$HOME_DIR/app.new" "$HOME_DIR/app"

[ -d "$HOME_DIR/venv" ] || "$PY" -m venv "$HOME_DIR/venv"
"$HOME_DIR/venv/bin/python" -m pip install -q --upgrade pip
"$HOME_DIR/venv/bin/python" -m pip install -q -r "$HOME_DIR/app/requirements.txt" pytest

cat > "$HOME_DIR/3dprint-control" <<WRAP
#!/bin/bash
export PYTHONPATH="$HOME_DIR/app"
exec "$HOME_DIR/venv/bin/python" -m print_control "\$@"
WRAP
chmod +x "$HOME_DIR/3dprint-control"
[ -f "$HOME_DIR/config.toml" ] || cp "$SRC/config.example.toml" "$HOME_DIR/config.toml"

for BIN in /opt/homebrew/bin "$HOME/.local/bin"; do
  if [ -d "$BIN" ] && [ -w "$BIN" ]; then ln -sf "$HOME_DIR/3dprint-control" "$BIN/3dprint-control"; echo "Command: $BIN/3dprint-control"; break; fi
done

echo "Self-test (simulated printer only):"
(cd "$HOME_DIR/app" && "$HOME_DIR/venv/bin/python" -m pytest -q -p no:cacheprovider tests)
echo
echo "Installed. Settings: $HOME_DIR/config.toml (put your printer's IP in printer_host)."
echo "  3dprint-control demo                      # build the demo merge and pictures, no printer"
echo "  3dprint-control status                    # read-only: ask the printer how it's doing"
echo "  3dprint-control merge RUNNING.gx NEW.gx --z 12   # build a merged job"
