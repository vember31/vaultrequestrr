"""VaultRequestrr — a Discord bot that requests media via Seerr with
self-service Plex account linking so per-user quotas are respected."""

import os

# Injected at image build time (Dockerfile ARG/ENV APP_VERSION) from the release
# tag, e.g. "2.0.1", or "dev" for dev builds. Empty when running from source.
__version__ = os.environ.get("APP_VERSION", "").strip().lstrip("vV")


def brand_label() -> str:
    """Name used in embed footers: "VaultRequestrr v2.0.1", "VaultRequestrr dev",
    or just "VaultRequestrr" when the version is unknown."""
    if not __version__:
        return "VaultRequestrr"
    if __version__[0].isdigit():
        return f"VaultRequestrr v{__version__}"
    return f"VaultRequestrr {__version__}"
