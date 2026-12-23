Name:           polyglot-ai
Version:        %{rpm_version}
Release:        1%{?dist}
Summary:        AI coding app where one model builds and another reviews
License:        LGPL-3.0-or-later
URL:            https://github.com/sabiut/polyglot-ai

Requires:       python3 >= 3.11
Requires:       python3-pip
# Qt6 / X11 runtime libraries — without these, PyQt6 fails to load
# its platform plugin and the app silently exits to a terminal
# error like ``Could not load the Qt platform plugin "xcb"``.
Requires:       mesa-libGL
Requires:       mesa-libEGL
Requires:       libxkbcommon
Requires:       libxkbcommon-x11
Requires:       xcb-util-cursor
Requires:       fontconfig
Requires:       dbus-libs
Requires:       nss
Requires:       libXcomposite
Requires:       libXdamage
Requires:       libXrandr
Requires:       libXi
Requires:       libXtst
# Sign in with Google runs Google's Antigravity CLI inside a
# bubblewrap sandbox, with the keyring reached through a filtering
# D-Bus proxy. Without both, every Gemini (Google account) chat fails
# with "Access denied" — not something to leave to a weak dependency.
Requires:       bubblewrap
Requires:       xdg-dbus-proxy
# Optional but very nice to have. ``Recommends`` is honoured by
# dnf5+; older yum will silently ignore it.
Recommends:     gnome-keyring
Recommends:     git
Recommends:     arduino-cli
# Video editor: ffmpeg drives the actual edits, gstreamer plugins
# back the inline preview's QtMultimedia pipeline. ``Recommends``
# rather than ``Requires`` so users who never touch the video
# panel don't drag in the codecs.
Recommends:     ffmpeg
Recommends:     gstreamer1-plugins-good
Recommends:     gstreamer1-plugins-bad-free
# libav plugins live in RPM Fusion (not the default Fedora repos)
# and ship some patent-encumbered codecs. Marking as Recommends
# means dnf will pull them in if RPM Fusion is enabled and ignore
# them otherwise — safe default behaviour.
Recommends:     gstreamer1-libav
# Node + npm unlock every MCP server (playwright, sequential-thinking,
# memory, github, …). Without them the first-launch dependency
# dialog has to pop up nagging every user; pulling them in via
# Recommends means the common case "just works".
Recommends:     nodejs
Recommends:     npm
# GitHub CLI — drives the CI/CD panel's workflow-run inspection.
# Package name was renamed mid-Fedora-38 from ``gh`` to ``gh-cli``;
# list both so dnf picks whichever name is current.
Recommends:     gh-cli
Recommends:     gh
# Claude (subscription) panel embeds claude.ai via QtWebEngine.
# Optional — when absent the panel falls back to opening the page
# in the user's default browser, so this is genuinely "nice to
# have" rather than required. The package name varies by distro;
# list both spellings so dnf picks whichever resolves.
Recommends:     python3-pyqt6-webengine
Recommends:     python3-qt6-webengine
BuildArch:      x86_64

%description
Polyglot AI is a Linux desktop app where two AI models work on a task
together. One builds, the other reviews, and the first fixes what the
reviewer finds, until the reviewer approves or the loop stops and says
why. A security check looks for leaked keys and risky changes before
approval. It supports OpenAI, Anthropic Claude, Google Gemini and
DeepSeek, and includes a code editor, file explorer, chat panel, review
tools and terminal.

%install
mkdir -p %{buildroot}/opt/polyglot-ai
mkdir -p %{buildroot}/opt/polyglot-ai/wheels
mkdir -p %{buildroot}/usr/share/applications
# Full hicolor size set so menus / pickers / tray pick a sharp
# render at any size instead of downscaling 256 → 24 (blurry).
for sz in 16 32 48 128 256 512; do
    mkdir -p %{buildroot}/usr/share/icons/hicolor/${sz}x${sz}/apps
done
mkdir -p %{buildroot}/usr/share/icons/hicolor/scalable/apps
cp %{_sourcedir}/*.whl %{buildroot}/opt/polyglot-ai/
# Bundled dependency wheels and the pins they were chosen by — see
# build_rpm.sh.
if [ -d %{_sourcedir}/wheels ] && [ -n "$(ls -A %{_sourcedir}/wheels 2>/dev/null)" ]; then
    cp %{_sourcedir}/wheels/* %{buildroot}/opt/polyglot-ai/wheels/
fi
cp %{_sourcedir}/constraints.txt %{buildroot}/opt/polyglot-ai/constraints.txt
cp %{_sourcedir}/polyglot-ai.desktop %{buildroot}/usr/share/applications/
# Every PNG size build_rpm.sh staged.
for sz in 16 32 48 128 256 512; do
    if [ -f %{_sourcedir}/polyglot-ai-${sz}.png ]; then
        cp %{_sourcedir}/polyglot-ai-${sz}.png \
           %{buildroot}/usr/share/icons/hicolor/${sz}x${sz}/apps/polyglot-ai.png
    fi
done
if [ -f %{_sourcedir}/polyglot-ai.svg ]; then
    cp %{_sourcedir}/polyglot-ai.svg \
       %{buildroot}/usr/share/icons/hicolor/scalable/apps/polyglot-ai.svg
fi

# The venv is built in %posttrans, not %post. During an upgrade rpm runs
# the NEW package's %post first and the OLD package's %preun after it;
# releases up to 0.18.15 ship a %preun that deletes the venv
# unconditionally, so a venv built in %post was wiped on every
# `dnf upgrade` ("polyglot-ai: command not found"). %posttrans runs at
# the very end of the transaction, after the old scriptlets.
%posttrans
INSTALL_DIR="/opt/polyglot-ai"
VENV_DIR="$INSTALL_DIR/venv"
WHEELS_DIR="$INSTALL_DIR/wheels"
PINS="$INSTALL_DIR/constraints.txt"
NEW_VENV="$VENV_DIR.new"
# Build next to the live venv and swap only on success, so a failed
# rebuild (no network, broken wheel) leaves the previous install working.
rm -rf "$NEW_VENV"
BUILD_OK=0
if python3 -m venv "$NEW_VENV"; then
    # Three attempts, most trustworthy first:
    #   1. offline, from the bundled wheels, at the tested versions;
    #   2. online for whatever the bundle lacks for this Python, still
    #      at the tested versions (wheels only: no compiler needed);
    #   3. online with whatever versions resolve — the old behaviour,
    #      for a Python the pins have no wheels for yet.
    if "$NEW_VENV/bin/pip" install --no-index --find-links "$WHEELS_DIR" \
           --constraint "$PINS" "$INSTALL_DIR"/*.whl; then
        echo "Polyglot AI: installed from the bundled wheels (offline, tested versions)."
        BUILD_OK=1
    elif "$NEW_VENV/bin/pip" install --find-links "$WHEELS_DIR" --only-binary :all: \
           --constraint "$PINS" "$INSTALL_DIR"/*.whl; then
        echo "Polyglot AI: bundle incomplete for this Python; fetched the rest from PyPI (tested versions)."
        BUILD_OK=1
    elif "$NEW_VENV/bin/pip" install --upgrade pip && \
         "$NEW_VENV/bin/pip" install --find-links "$WHEELS_DIR" "$INSTALL_DIR"/*.whl; then
        echo "Polyglot AI: installed from PyPI with the newest compatible versions (not the tested set)."
        BUILD_OK=1
    fi
fi
if [ "$BUILD_OK" -eq 1 ]; then
    rm -rf "$VENV_DIR"
    mv "$NEW_VENV" "$VENV_DIR"
    # pip wrote the build-time path into every script's ``#!`` line, and
    # the directory has just been renamed: without this the launcher
    # fails with "No such file or directory" (0.18.16–0.18.19 shipped
    # like that). ``-I`` leaves real binaries such as ruff alone.
    grep -rIl "$NEW_VENV" "$VENV_DIR/bin" "$VENV_DIR/pyvenv.cfg" 2>/dev/null | \
        xargs -r sed -i "s|$NEW_VENV|$VENV_DIR|g"
    ln -sf "$VENV_DIR/bin/polyglot-ai" /usr/local/bin/polyglot-ai
    echo "Polyglot AI installed successfully."
    echo "Run 'polyglot-ai' to start, or find it in your application menu."
else
    rm -rf "$NEW_VENV"
    echo "Polyglot AI: could not build its Python environment." >&2
    if [ -x "$VENV_DIR/bin/polyglot-ai" ]; then
        echo "The previously installed version is still in place." >&2
    fi
    echo "Check your network connection, then run: sudo dnf reinstall polyglot-ai" >&2
fi
# Refresh desktop / icon caches so the launcher entry shows up
# in the user's menu *now*, not after the next reboot. Both tools
# are commonly present on Fedora/RHEL but not guaranteed in
# minimal images, so we tolerate either being absent.
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || :
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor || :
fi
:

%preun
# $1 is the number of versions left after this one goes: 0 means a real
# uninstall, 1 means an upgrade (the new version is already installed and
# its venv must survive).
if [ "$1" -eq 0 ]; then
    rm -f /usr/local/bin/polyglot-ai
    rm -rf /opt/polyglot-ai/venv /opt/polyglot-ai/venv.new
fi

%postun
# After uninstall, refresh caches so the leftover icon doesn't
# linger in the user's launcher. ``: `` (the rpm idiom for "this
# is fine") because rpm scriptlet failures abort %postun.
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database -q /usr/share/applications || :
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t /usr/share/icons/hicolor || :
fi

%files
/opt/polyglot-ai/*.whl
/opt/polyglot-ai/constraints.txt
/opt/polyglot-ai/wheels
/usr/share/applications/polyglot-ai.desktop
/usr/share/icons/hicolor/16x16/apps/polyglot-ai.png
/usr/share/icons/hicolor/32x32/apps/polyglot-ai.png
/usr/share/icons/hicolor/48x48/apps/polyglot-ai.png
/usr/share/icons/hicolor/128x128/apps/polyglot-ai.png
/usr/share/icons/hicolor/256x256/apps/polyglot-ai.png
/usr/share/icons/hicolor/512x512/apps/polyglot-ai.png
%if 0
# SVG only listed when present — wrapped under %if 0 in case some
# CI doesn't generate it. (Listed manually below to be safe.)
%endif
/usr/share/icons/hicolor/scalable/apps/polyglot-ai.svg
