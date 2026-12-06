#!/bin/sh
# One-time setup per clone: point git at the versioned hooks in .githooks/.
cd "$(git rev-parse --show-toplevel)" || exit 1
git config core.hooksPath .githooks
chmod +x .githooks/*
echo "Git hooks installed (core.hooksPath = .githooks)."
