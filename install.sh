#!/bin/bash
set -e

# agyp — Linux/POSIX CLI installer (zero external dependencies)
if command -v python3 &>/dev/null; then
    REAL_HOME="$(python3 -c "import os, pwd; print(pwd.getpwuid(os.getuid()).pw_dir)" 2>/dev/null || echo "$HOME")"
else
    REAL_HOME="$(getent passwd "$USER" 2>/dev/null | cut -d: -f6)"
    [ -z "$REAL_HOME" ] && REAL_HOME="$HOME"
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$REAL_HOME/.local/bin"
INSTALL_DIR="$REAL_HOME/.local/share/agyp"   # stable copy — survives repo moves

mkdir -p "$BIN_DIR" "$INSTALL_DIR"

# ── Python check ──────────────────────────────────────────────────────────────
if ! command -v python3 &>/dev/null; then
    echo "[!] Python 3 not found. Install it with your package manager."
    exit 1
fi
echo "[*] Python 3 found: $(python3 --version)"

# ── OS & Keyring check ────────────────────────────────────────────────────────
OS_NAME="$(uname -s)"
if [ "$OS_NAME" = "Linux" ]; then
    if ! python3 -c "import dbus" 2>/dev/null && ! command -v secret-tool &>/dev/null; then
        echo "[i] Note: For desktop keyring integration, python3-dbus or secret-tool is recommended (falls back to 0600 files otherwise)."
    fi
elif [ "$OS_NAME" = "Darwin" ]; then
    echo "[*] macOS detected (native Keychain integration enabled)"
fi

# ── Copy CLI & package to stable location ─────────────────────────────────────
echo "[*] Installing agyp to $INSTALL_DIR..."
cp "$SCRIPT_DIR/agyp_cli.py" "$INSTALL_DIR/agyp_cli.py"
chmod +x "$INSTALL_DIR/agyp_cli.py"

rm -rf "$INSTALL_DIR/agyp"
cp -R "$SCRIPT_DIR/agyp" "$INSTALL_DIR/agyp"
find "$INSTALL_DIR/agyp" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true

if [ "$OS_NAME" = "Linux" ] && [ -f "$SCRIPT_DIR/private-browser-launcher" ]; then
    cp "$SCRIPT_DIR/private-browser-launcher" "$INSTALL_DIR/private-browser-launcher"
    chmod +x "$INSTALL_DIR/private-browser-launcher"
fi

# ── CLI launcher ──────────────────────────────────────────────────────────────
cat > "$BIN_DIR/agyp-cli" << EOF
#!/usr/bin/env python3
import sys, runpy
sys.argv[0] = "$INSTALL_DIR/agyp_cli.py"
runpy.run_path("$INSTALL_DIR/agyp_cli.py", run_name="__main__")
EOF
chmod +x "$BIN_DIR/agyp-cli"

ln -sf "$BIN_DIR/agyp-cli" "$BIN_DIR/agyp"

# ── Profile storage directory ─────────────────────────────────────────────────
mkdir -p "$REAL_HOME/agyp-profiles"
chmod 700 "$REAL_HOME/agyp-profiles" 2>/dev/null || true

echo ""
VERSION=$(python3 -c "import re; print(re.search(r'VERSION = \"([^\"]+)\"', open('$INSTALL_DIR/agyp/version.py').read()).group(1))" 2>/dev/null || echo "?")
echo -e "\033[38;2;66;133;244m[+] Antigravity Profiles v$VERSION\033[0m installed successfully!"
echo ""
echo "Commands:"
echo -e "  \033[1;37magyp\033[0m                        — launch profile manager (interactive)"
echo -e "  \033[1;37magyp next [--claude|--gemini]\033[0m — auto-pick highest-quota profile"
echo -e "  \033[1;37magyp <name> [args...]\033[0m       — launch a named profile (isolated mode)"
echo -e "  \033[1;37magyp list\033[0m                   — list all profiles + 4-col quotas"
echo -e "  \033[1;37magyp quota [--models]\033[0m       — detailed 4-col & per-model quota view"
echo -e "  \033[1;37magyp info <name>\033[0m            — detailed profile info"
echo -e "  \033[1;37magyp login <name>\033[0m           — isolated verified OAuth sign-in"
echo -e "  \033[1;37magyp doctor\033[0m                 — verify agy, keyring & permissions"
echo -e "  \033[1;37magyp backup / restore\033[0m       — non-secret zip backup & restore"
echo -e "  \033[33magyp reset-auth <name>\033[0m      — \033[33mclear tokens -> force fresh login\033[0m"
echo ""
echo "Profiles stored in: ~/agyp-profiles/"

if ! echo "$PATH" | grep -q "$BIN_DIR"; then
    echo ""
    echo "[!] $BIN_DIR is not in your PATH."
    echo "    Add this to your shell config (~/.bashrc or ~/.zshrc):"
    echo "    export PATH=\"\$HOME/.local/bin:\$PATH\""
fi
