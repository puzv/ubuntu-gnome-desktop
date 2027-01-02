# Liquid Crystal interactive Bash integration (sourced from ~/.bashrc)
# Strictly no-op in non-interactive shells or automation subshells.

case $- in
    *i*) ;;
    *) return 0 2>/dev/null || exit 0 ;;
esac

if command -v starship >/dev/null 2>&1; then
    eval "$(starship init bash)"
fi

# Show compact hardware summary only on top-level interactive Ptyxis sessions
if command -v fastfetch >/dev/null 2>&1 \
    && [ -n "${PTYXIS_VERSION:-}" ] \
    && [ "${SHLVL:-1}" -le 1 ] \
    && [ -z "${VSCODE_INJECTION:-}${ANTIGRAVITY_AGENT:-}${CI:-}" ]; then
    fastfetch
fi
