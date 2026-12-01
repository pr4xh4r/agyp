#!/bin/bash
set -e

# agyp — macOS CLI installer (zero external dependencies)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
INSTALL_DIR="$HOME/.local/share/agyp"   # stable copy — survives repo moves

mkdir -p "$BIN_DIR" "$INSTALL_DIR"

# ── Python check ──────────────────────────────────────────────────────────────
if ! command -v python3 &>/dev/null; then
    echo "[!] Python 3 not found. Install via: brew install python"
    exit 1
fi
echo "[*] Python 3 found: $(python3 --version)"

# ── Copy CLI & package to stable location ─────────────────────────────────────
echo "[*] Installing agyp to $INSTALL_DIR..."
cp "$SCRIPT_DIR/agyp_cli.py" "$INSTALL_DIR/agyp_cli.py"
chmod +x "$INSTALL_DIR/agyp_cli.py"

rm -rf "$INSTALL_DIR/agyp"
cp -R "$SCRIPT_DIR/agyp" "$INSTALL_DIR/agyp"
find "$INSTALL_DIR/agyp" -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true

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
mkdir -p "$HOME/agyp-profiles"
chmod 700 "$HOME/agyp-profiles" 2>/dev/null || true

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
echo -e "  \033[1;37magyp doctor\033[0m                 — verify agy, Keychain & permissions"
echo -e "  \033[1;37magyp backup / restore\033[0m       — non-secret zip backup & restore"
echo -e "  \033[33magyp reset-auth <name>\033[0m      — \033[33mclear tokens -> force fresh login\033[0m"
echo ""
echo "Profiles stored in: ~/agyp-profiles/"

if ! echo "$PATH" | grep -q "$BIN_DIR"; then
    echo ""
    echo "[!] $BIN_DIR is not in your PATH."
    echo "    Add to ~/.zshrc:  export PATH=\"\$HOME/.local/bin:\$PATH\""
fi
