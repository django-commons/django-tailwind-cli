"""Resolve Django settings, stylesheet paths and Tailwind CLI versions.

See docs/settings.md for configuration guidance and examples:
https://django-tailwind-cli.readthedocs.io/latest/settings.html
"""

import functools
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from django_tailwind_cli.utils import http
from django.conf import settings
from semver import Version


class ConfigurationError(ValueError):
    """A Django setting is missing or contradicts another one.

    Subclasses ``ValueError`` on purpose: everything that already catches one — the system check
    in ``checks.py``, and the tests — keeps working, while the commands can tell a user's
    misconfiguration apart from a bug in this package and say so.
    """


FALLBACK_VERSION = "4.1.3"
FALLBACK_DAISY_UI_VERSION = "5.8.2"

TAILWIND_REPO = "tailwindlabs/tailwindcss"
CLI_EXTRA_REPO = "dobicinaitis/tailwind-cli-extra"
# The name of its release asset and of its binary on PATH.
CLI_EXTRA_NAME = "tailwindcss-extra"
OFFICIAL_CLI_NAME = "tailwindcss"
DAISY_UI_REPO = "saadeghi/daisyui"

# "extra" downloads tailwind-cli-extra, which bundles daisyUI. "plugin" downloads the official CLI
# and daisyUI's own .mjs bundles, which the source CSS loads through @plugin.
DAISY_UI_SOURCES = ("extra", "plugin")
DAISY_UI_PLUGIN_NAMES = ("daisyui.mjs", "daisyui-theme.mjs")
DAISY_UI_VERSION_MARKER = "daisyui.version"

DAISY_UI_DEFAULT_CHANGED = (
    "TAILWIND_CLI_DAISY_UI_SOURCE is not set. Up to 4.11 it defaulted to tailwind-cli-extra. "
    "The default is now the official Tailwind CLI."
)
KEEP_CLI_EXTRA_HINT = 'Set TAILWIND_CLI_DAISY_UI_SOURCE = "extra" to keep tailwind-cli-extra for now. It is deprecated.'

MANAGED_DIR = ".django_tailwind_cli"


class CSSEntry(NamedTuple):
    """A CSS source and destination path pair."""

    name: str  # Unique identifier derived from source filename (e.g., "admin", "web")
    src_css: Path  # Absolute path to source CSS file
    dist_css: Path  # Absolute path to output CSS file
    dist_css_base: str  # Relative path for template tag (e.g., "admin.output.css")


@dataclass
class Config:
    version_str: str
    version: Version
    cli_path: Path
    download_url: str
    css_entries: list[CSSEntry]
    overwrite_default_config: bool = True
    automatic_download: bool = True
    use_daisy_ui: bool = False
    uses_system_binary: bool = False
    auto_source_external_apps: bool = False
    # False when the binary is not ours: a system binary from PATH, or a file the user placed at
    # TAILWIND_CLI_PATH. Such a binary carries no version in its name, so the only way to notice a
    # TAILWIND_CLI_VERSION bump is to ask the binary itself.
    manages_cli_binary: bool = True
    daisy_ui_source: str = "plugin"
    # Empty and None unless daisyUI is loaded as a plugin.
    daisy_ui_version_str: str = ""
    daisy_ui_plugin_dir: Path | None = None

    @property
    def daisy_ui_plugin_files(self) -> dict[str, Path]:
        """Return the daisyUI bundles by name, or nothing outside plugin mode."""

        if self.daisy_ui_plugin_dir is None:
            return {}
        return {name: self.daisy_ui_plugin_dir / name for name in DAISY_UI_PLUGIN_NAMES}

    def daisy_ui_download_url(self, name: str) -> str:
        """Return the release download URL of one daisyUI plugin file."""

        return f"https://github.com/{DAISY_UI_REPO}/releases/download/v{self.daisy_ui_version_str}/{name}"

    @property
    def src_css(self) -> Path:
        """Return first source CSS path for backward compatibility."""

        return self.css_entries[0].src_css if self.css_entries else Path()

    @property
    def dist_css(self) -> Path:
        """Return first dist CSS path for backward compatibility."""

        return self.css_entries[0].dist_css if self.css_entries else Path()

    @property
    def dist_css_base(self) -> str:
        """Return first dist CSS base for backward compatibility."""

        return self.css_entries[0].dist_css_base if self.css_entries else ""

    def get_watch_cmd(self, entry: CSSEntry) -> list[str]:
        """Generate watch command for a specific CSS entry."""

        return [
            str(self.cli_path),
            "--input",
            str(entry.src_css),
            "--output",
            str(entry.dist_css),
            "--watch",
        ]

    def get_build_cmd(self, entry: CSSEntry, *, minify: bool = True) -> list[str]:
        """Generate build command for a specific CSS entry."""

        cmd = [
            str(self.cli_path),
            "--input",
            str(entry.src_css),
            "--output",
            str(entry.dist_css),
        ]
        if minify:
            cmd.append("--minify")

        return cmd

    @property
    def watch_cmd(self) -> list[str]:
        """Return watch command for first entry (backward compatibility)."""

        return self.get_watch_cmd(self.css_entries[0])

    @property
    def build_cmd(self) -> list[str]:
        """Return build command for first entry (backward compatibility)."""

        return self.get_build_cmd(self.css_entries[0])


class PlatformInfo(NamedTuple):
    """Platform information for CLI binary selection."""

    system: str
    machine: str
    extension: str


class VersionCache(NamedTuple):
    """Cached version information."""

    version_str: str
    version: Version
    timestamp: float


def _validate_required_settings() -> None:
    """Validate that required Django settings are configured.

    Raises:
        ValueError: If required settings are missing or invalid.
    """

    asset_name = getattr(settings, "TAILWIND_CLI_ASSET_NAME", None)
    if asset_name is not None and not asset_name:
        raise ConfigurationError(
            "TAILWIND_CLI_ASSET_NAME must not be empty. Either remove the setting or provide a valid asset name."
        )

    src_repo = getattr(settings, "TAILWIND_CLI_SRC_REPO", None)
    if src_repo is not None and not src_repo:
        raise ConfigurationError(
            "TAILWIND_CLI_SRC_REPO must not be empty. Either remove the setting or provide a valid repository URL."
        )

    _validate_system_binary_settings()

    _validate_css_settings()


def _validate_system_binary_settings() -> None:
    """Validate TAILWIND_CLI_USE_SYSTEM_BINARY and friends.

    Raises:
        ValueError: If configuration is inconsistent or invalid.
    """

    use_system_binary = getattr(settings, "TAILWIND_CLI_USE_SYSTEM_BINARY", False)
    binary_name = getattr(settings, "TAILWIND_CLI_SYSTEM_BINARY_NAME", None)

    if binary_name is not None and not binary_name:
        raise ConfigurationError(
            "TAILWIND_CLI_SYSTEM_BINARY_NAME must not be empty. "
            "Either remove the setting or provide a valid binary name."
        )

    if use_system_binary and getattr(settings, "TAILWIND_CLI_PATH", None):
        raise ConfigurationError(
            "Cannot use TAILWIND_CLI_USE_SYSTEM_BINARY together with TAILWIND_CLI_PATH. "
            "Choose one: either point TAILWIND_CLI_PATH at a specific binary, or set "
            "TAILWIND_CLI_USE_SYSTEM_BINARY = True to look up the binary on PATH."
        )


def _validate_css_settings() -> None:
    """Validate required static paths and CSS entry configuration.

    Raises:
        ValueError: If CSS settings are missing, invalid or contradictory.
    """

    if settings.STATICFILES_DIRS is None or len(settings.STATICFILES_DIRS) == 0:
        raise ConfigurationError(
            "STATICFILES_DIRS is empty. Please add a path to your static files. "
            "Add STATICFILES_DIRS = [BASE_DIR / 'assets'] to your Django settings."
        )

    dist_css = getattr(settings, "TAILWIND_CLI_DIST_CSS", None)
    if dist_css is not None and not dist_css:
        raise ConfigurationError(
            "TAILWIND_CLI_DIST_CSS must not be empty. Either remove the setting or provide a valid CSS path."
        )

    has_css_map = bool(getattr(settings, "TAILWIND_CLI_CSS_MAP", None))
    has_src_css = bool(getattr(settings, "TAILWIND_CLI_SRC_CSS", None))
    has_dist_css = bool(getattr(settings, "TAILWIND_CLI_DIST_CSS", None))

    if has_css_map and (has_src_css or has_dist_css):
        raise ConfigurationError(
            "Cannot use TAILWIND_CLI_CSS_MAP together with TAILWIND_CLI_SRC_CSS or TAILWIND_CLI_DIST_CSS. "
            "Use either the single-file configuration (SRC_CSS/DIST_CSS) or the multi-file configuration "
            "(CSS_MAP), but not both."
        )

    if has_css_map:
        css_map_raw = getattr(settings, "TAILWIND_CLI_CSS_MAP", None)
        if not isinstance(css_map_raw, (list, tuple)):
            raise ConfigurationError("TAILWIND_CLI_CSS_MAP must be a list or tuple of (source, destination) pairs.")

        css_map: list[tuple[str, str]] | tuple[tuple[str, str], ...] = css_map_raw
        names_seen: set[str] = set()
        dists_seen: set[str] = set()
        for i, entry in enumerate(css_map):
            # The annotation states a pair, but the setting is user input.
            if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                raise ConfigurationError(
                    f"TAILWIND_CLI_CSS_MAP entry {i} must be a (source, destination) pair, got {entry!r}."
                )

            src: str = str(entry[0])
            dist: str = str(entry[1])
            if not src or not dist:
                raise ConfigurationError(f"TAILWIND_CLI_CSS_MAP entry {i} has empty source or destination path.")

            name = Path(src).stem
            if name in names_seen:
                raise ConfigurationError(
                    f"TAILWIND_CLI_CSS_MAP has duplicate entry name '{name}'. "
                    "Each source file must have a unique name (stem of filename)."
                )
            names_seen.add(name)

            # Two entries writing one file would overwrite each other. Compare normalised paths, because
            # './out.css' and 'out.css' are two spellings of one file once the destination is
            # joined onto the static dir, and the raw strings do not collide.
            normalised_dist = os.path.normpath(dist)
            if normalised_dist in dists_seen:
                raise ConfigurationError(
                    f"TAILWIND_CLI_CSS_MAP has duplicate destination '{dist}'. "
                    "Each entry must write its own output file."
                )
            dists_seen.add(normalised_dist)


def get_server_command() -> str | None:
    """Return TAILWIND_CLI_SERVER_COMMAND, or None when the project does not set it.

    This is not part of `Config`: `get_config()` can look up the latest release, and
    `tailwind runserver` needs no version to start its subprocesses.
    """

    return getattr(settings, "TAILWIND_CLI_SERVER_COMMAND", None)


def get_platform_info() -> PlatformInfo:
    """Return OS and architecture names in the Tailwind release asset format."""

    system = platform.system().lower()
    system = "macos" if system == "darwin" else system

    machine = platform.machine().lower()
    if machine in ["x86_64", "amd64"]:
        machine = "x64"
    elif machine == "aarch64":
        machine = "arm64"

    extension = ".exe" if system == "windows" else ""

    return PlatformInfo(system=system, machine=machine, extension=extension)


def _get_cache_path() -> Path:
    """Return the version cache path, creating its parent directory if needed."""

    cache_dir = Path(tempfile.gettempdir()) / ".django-tailwind-cli"
    cache_dir.mkdir(exist_ok=True)
    return cache_dir / "version_cache.txt"


def _read_cache_records() -> dict[str, tuple[str, str]]:
    """Return ``{repository: (version, timestamp)}`` from the cache file.

    The file holds one three-line record per repository: repository, version, timestamp.
    Records are read in order. A malformed one ends the read, so it cannot shift the records after it.
    """

    lines = [line.strip() for line in _get_cache_path().read_text().splitlines()]
    records: dict[str, tuple[str, str]] = {}
    for i in range(0, len(lines) - 2, 3):
        repo, version_str, timestamp = lines[i : i + 3]
        try:
            float(timestamp)
        except ValueError:
            break
        if not repo or not version_str:
            break

        records[repo] = (version_str, timestamp)

    return records


def _load_cached_version(repo_url: str) -> VersionCache | None:
    """Return the repository's cached version if less than an hour old, otherwise None."""

    try:
        record = _read_cache_records().get(repo_url)
        if record is None:
            return None

        version_str, timestamp_str = record
        timestamp = float(timestamp_str)
        # Cache is valid for 1 hour
        if (time.time() - timestamp) < 3600:
            return VersionCache(version_str=version_str, version=Version.parse(version_str), timestamp=timestamp)
    except (OSError, ValueError):
        # Ignore cache read errors
        pass

    return None


def _save_cached_version(repo_url: str, version_str: str) -> None:
    """Cache the repository version and timestamp next to other repositories; ignore write failures."""

    try:
        records = _read_cache_records()
    except (OSError, ValueError):
        records = {}

    records[repo_url] = (version_str, str(time.time()))

    try:
        _get_cache_path().write_text("".join(f"{repo}\n{v}\n{ts}\n" for repo, (v, ts) in records.items()))
    except OSError:  # pragma: no cover
        # Ignore cache write errors
        pass


def _parse_configured_version(version_str: str, setting: str = "TAILWIND_CLI_VERSION") -> Version:
    """Parse a configured version, reporting a typo as the misconfiguration it is.

    semver raises a bare ValueError, which would reach the user as an unexpected error with a
    traceback rather than as the setting they need to correct.
    """

    allowed = "'latest' or a full version like '4.1.3'"
    if setting == "TAILWIND_CLI_VERSION":
        allowed = "'latest', a release line like '4' or '4.1', or a full version like '4.1.3'"

    try:
        return Version.parse(version_str)
    except (TypeError, ValueError) as e:
        raise ConfigurationError(f"{setting} is not a valid version: {version_str!r}. Use {allowed}.") from e


_RELEASE_LINE_PATTERN = re.compile(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*))?")


def _parse_release_line(version_str: str) -> Version | None:
    """Return the first release of a line such as '4' or '4.1', or None for any other value."""

    # The setting is user input. An unquoted 4.1 is a float.
    if isinstance(version_str, str) and _RELEASE_LINE_PATTERN.fullmatch(version_str):
        return Version.parse(version_str, optional_minor_and_patch=True)
    return None


def _is_in_release_line(version: Version, line: str) -> bool:
    """Return True for a final release of the line: 4.1.3 is in '4' and '4.1', 4.10.0 only in '4'."""

    return version.prerelease is None and str(version).startswith(f"{line}.")


@functools.cache
def _fetch_latest_version(repo_url: str, timeout: int) -> str | None:
    """Ask GitHub for the repository's latest release, once per process.

    One command resolves its configuration several times. Without the cache, an expired file cache
    and an unreachable GitHub cost one timeout per resolution. A failure is cached too.

    Only an actual lookup writes the file cache. A cached answer of this process may be old, and
    stamping it with the current time would make other processes trust it.
    """

    try:
        success, location = http.fetch_redirect_location(
            f"https://github.com/{repo_url}/releases/latest/", timeout=timeout
        )
        if success and location:
            version_str = location.rstrip("/").split("/")[-1].removeprefix("v")
            Version.parse(version_str)
            _save_cached_version(repo_url, version_str)
            return version_str
    except (http.RequestError, ValueError):
        # A failed latest-release lookup must not prevent builds with the fallback version.
        pass

    return None


def _latest_version(repo_url: str, fallback: str) -> tuple[str, Version]:
    """Return the repository's latest release from the cache or GitHub, else ``fallback``."""

    cached = _load_cached_version(repo_url)
    if cached:
        return cached.version_str, cached.version

    version_str = _fetch_latest_version(repo_url, getattr(settings, "TAILWIND_CLI_REQUEST_TIMEOUT", 10))
    if version_str is None:
        return fallback, Version.parse(fallback)
    return version_str, Version.parse(version_str)


def _release_line_cache_key(repo_url: str, asset_name: str, line: str) -> str:
    """Return the cache key of a line. The plain repository name is the key of its latest release.

    The newest version of a line depends on the published files, so the key names the file.
    """

    system, machine, _ = get_platform_info()
    return f"{repo_url}/{asset_name}-{system}-{machine}@{line}"


def _find_in_tags(repo_url: str, line: str, timeout: int) -> list[Version]:
    """Return the versions of a line from the repository's git tags, newest first.

    This is the first request of ``git ls-remote``. The GitHub API would name the releases themselves, but it
    allows only 60 anonymous requests per hour and IP address, which shared CI runners use up.
    """

    url = f"https://github.com/{repo_url}.git/info/refs?service=git-upload-pack"
    refs = http.get_content_sync(url, timeout=timeout).decode(errors="replace")
    if not refs.startswith("001e# service=git-upload-pack\n"):
        raise ValueError(f"{url} did not answer with a list of git refs")

    # The download URL needs the leading "v". An annotated tag is listed again as "v4.1.3^{}", no valid version.
    tags = re.findall(r" refs/tags/v(\S+)\n", refs)
    versions = [Version.parse(tag) for tag in tags if Version.is_valid(tag)]
    return sorted((version for version in versions if _is_in_release_line(version, line)), reverse=True)


def _cli_download_url(repo_url: str, asset_name: str, version_str: str) -> str:
    """Return the release download URL of the CLI binary for this platform."""

    system, machine, extension = get_platform_info()
    return f"https://github.com/{repo_url}/releases/download/v{version_str}/{asset_name}-{system}-{machine}{extension}"


@functools.cache
def _fetch_newest_in_line(repo_url: str, asset_name: str, line: str, timeout: int) -> str | None:
    """Ask GitHub for the newest release of a line, once per process. Return None if the lookup fails.

    The redirect to the latest release is not used. GitHub can mark a backport as the latest release.

    A tag exists before the files of its release, for Tailwind up to some hours. The newest version with a
    file for this platform is used. If none of the three newest has one, the newest version stays, and
    the download reports the missing file.

    Raises ConfigurationError if the repository has no release of the line.
    """

    try:
        versions = [str(version) for version in _find_in_tags(repo_url, line, timeout)]

        # GitHub redirects to an existing file and answers 404 for a missing one.
        published = (
            version
            for version in versions[:3]
            if http.fetch_redirect_location(_cli_download_url(repo_url, asset_name, version), timeout=timeout)[0]
        )
        version_str = next(published, versions[0] if versions else None)
    except (http.RequestError, ValueError):
        return None
    if version_str is None:
        raise ConfigurationError(
            f"TAILWIND_CLI_VERSION = {line!r} matches no release of {repo_url}. "
            f"See https://github.com/{repo_url}/releases for the available versions."
        )

    _save_cached_version(_release_line_cache_key(repo_url, asset_name, line), version_str)
    return version_str


def _newest_in_line(repo_url: str, asset_name: str, line: str, first_release: Version) -> tuple[str, Version]:
    """Return the newest release of a line from the cache or GitHub.

    As with 'latest', a failed lookup does not stop the build. The fallback is FALLBACK_VERSION if it is in
    the line, else the line's first release. A warning names it, because it can be much older than the newest.
    """

    cached = _load_cached_version(_release_line_cache_key(repo_url, asset_name, line))
    if cached:
        return cached.version_str, cached.version

    timeout = getattr(settings, "TAILWIND_CLI_REQUEST_TIMEOUT", 10)
    version_str = _fetch_newest_in_line(repo_url, asset_name, line, timeout)
    if version_str is not None:
        return version_str, Version.parse(version_str)

    fallback = Version.parse(FALLBACK_VERSION)
    if not _is_in_release_line(fallback, line):
        fallback = first_release

    warnings.warn(
        f"Could not look up the newest {line}.x release of {repo_url}. Using {fallback} instead. "
        "Set TAILWIND_CLI_VERSION to a full version to build without the lookup.",
        UserWarning,
        stacklevel=2,
    )

    return str(fallback), fallback


def _get_daisy_ui_source() -> str:
    """Return TAILWIND_CLI_DAISY_UI_SOURCE, rejecting unknown values."""

    source = getattr(settings, "TAILWIND_CLI_DAISY_UI_SOURCE", "plugin")
    if source not in DAISY_UI_SOURCES:
        raise ConfigurationError(
            f"TAILWIND_CLI_DAISY_UI_SOURCE must be one of {', '.join(map(repr, DAISY_UI_SOURCES))}, got {source!r}."
        )
    return source


def _uses_default_daisy_ui_source() -> bool:
    """Return True when daisyUI is enabled and TAILWIND_CLI_DAISY_UI_SOURCE is not set."""

    return bool(getattr(settings, "TAILWIND_CLI_USE_DAISY_UI", False)) and not hasattr(
        settings, "TAILWIND_CLI_DAISY_UI_SOURCE"
    )


def _user_binary() -> Path | None:
    """Return the path of an executable that TAILWIND_CLI_PATH points at."""

    cli_path = getattr(settings, "TAILWIND_CLI_PATH", None)
    if not cli_path:
        return None
    path = Path(settings.BASE_DIR) / cli_path
    return path if path.is_file() and os.access(path, os.X_OK) else None


def _selected_binary() -> tuple[str, str] | None:
    """Return the setting that selects an existing CLI binary, and the file name of that binary."""

    if getattr(settings, "TAILWIND_CLI_USE_SYSTEM_BINARY", False):
        name = getattr(settings, "TAILWIND_CLI_SYSTEM_BINARY_NAME", None)
        return ("TAILWIND_CLI_SYSTEM_BINARY_NAME", Path(name).name) if name else None
    binary = _user_binary()
    return ("TAILWIND_CLI_PATH", binary.name) if binary else None


def _cli_extra_binary_setting() -> str | None:
    """Return the setting that selects a tailwind-cli-extra binary, recognized by its file name."""

    binary = _selected_binary()
    return binary[0] if binary and binary[1].startswith(CLI_EXTRA_NAME) else None


def runs_cli_extra() -> bool:
    """Return True when the CLI is tailwind-cli-extra: by default, by TAILWIND_CLI_SRC_REPO or as a local binary."""

    return _cli_extra_binary_setting() is not None or _resolve_repository()[0] == CLI_EXTRA_REPO


def uses_own_build() -> bool:
    """Return True when the CLI is neither the official one nor tailwind-cli-extra.

    That is another repository, or a local binary whose name does not start with "tailwindcss".
    Such a build has its own version numbers and can bundle daisyUI.
    """

    if binary := _selected_binary():
        return not binary[1].startswith(OFFICIAL_CLI_NAME)
    return _resolve_repository()[0] not in (TAILWIND_REPO, CLI_EXTRA_REPO)


def _cli_extra_leftover_setting() -> str | None:
    """Return the name of a setting that still selects tailwind-cli-extra under the default daisyUI source."""

    if not _uses_default_daisy_ui_source():
        return None
    if binary_setting := _cli_extra_binary_setting():
        return binary_setting
    if runs_cli_extra():
        return "TAILWIND_CLI_SRC_REPO"
    if uses_own_build():
        return None
    if getattr(settings, "TAILWIND_CLI_ASSET_NAME", None) == CLI_EXTRA_NAME:
        return "TAILWIND_CLI_ASSET_NAME"

    version_str = getattr(settings, "TAILWIND_CLI_VERSION", "latest")
    try:
        if (_parse_release_line(version_str) or Version.parse(version_str)).major < 4:
            return "TAILWIND_CLI_VERSION"
    except (TypeError, ValueError):
        # "latest", or a malformed version that get_version() reports.
        pass

    return None


def cli_extra_leftover() -> tuple[str, str] | None:
    """Return a message and a hint about a setting that still selects tailwind-cli-extra.

    Up to 4.11 the default daisyUI source was "extra". Such a setting now fails with an unrelated
    message, or keeps tailwind-cli-extra in use without a warning. An own build passes.
    """

    name = _cli_extra_leftover_setting()
    if name is None:
        return None

    return (
        f"{name} = {str(getattr(settings, name))!r} belongs to tailwind-cli-extra. {DAISY_UI_DEFAULT_CHANGED}",
        f"Remove or update {name} to use the official Tailwind CLI. {KEEP_CLI_EXTRA_HINT}",
    )


def uses_cli_extra() -> bool:
    """Return True when daisyUI comes bundled in tailwind-cli-extra."""

    return bool(getattr(settings, "TAILWIND_CLI_USE_DAISY_UI", False)) and _get_daisy_ui_source() == "extra"


def _resolve_repository() -> tuple[str, str]:
    """Return the CLI repository and asset name: the settings, else the DaisyUI-aware defaults."""

    if uses_cli_extra():
        default_repo, default_asset = CLI_EXTRA_REPO, CLI_EXTRA_NAME
    else:
        default_repo, default_asset = TAILWIND_REPO, OFFICIAL_CLI_NAME

    return (
        getattr(settings, "TAILWIND_CLI_SRC_REPO", default_repo),
        getattr(settings, "TAILWIND_CLI_ASSET_NAME", default_asset),
    )


def get_version() -> tuple[str, Version]:
    """Return the configured version string and parsed version.

    For 'latest', use a fresh repository cache or query GitHub, falling back to
    FALLBACK_VERSION if the lookup fails. A release line such as '4' or '4.1' resolves to its newest
    release, but stays as it is for a binary of the user. Invalid configured versions, a line without
    a release and an empty repository raise ConfigurationError; versions below 4 are rejected unless
    the CLI is an own build.
    """

    version_str = getattr(settings, "TAILWIND_CLI_VERSION", "latest")
    repo_url, asset_name = _resolve_repository()
    if not repo_url:
        raise ConfigurationError("TAILWIND_CLI_SRC_REPO must not be None.")

    if version_str == "latest":
        return _latest_version(repo_url, FALLBACK_VERSION)

    first_in_line = _parse_release_line(version_str)
    version = first_in_line or _parse_configured_version(version_str)
    if version.major < 4 and repo_url == TAILWIND_REPO and not uses_own_build():
        raise ConfigurationError(
            "Tailwind CSS 3.x is not supported by this version. Use version 2.21.1 if you want to use Tailwind 3."
        )

    # Nothing is downloaded for a binary of the user; maybe_warn_version_mismatch() compares it with the line.
    if first_in_line and not (getattr(settings, "TAILWIND_CLI_USE_SYSTEM_BINARY", False) or _user_binary()):
        return _newest_in_line(repo_url, asset_name, version_str, first_in_line)
    return version_str, version


def get_daisy_ui_version() -> str:
    """Return the configured daisyUI version, resolving 'latest' like TAILWIND_CLI_VERSION."""

    version_str = getattr(settings, "TAILWIND_CLI_DAISY_UI_VERSION", "latest")
    if version_str == "latest":
        # A failed lookup keeps the installed files instead of replacing them with the fallback version.
        fallback = installed_daisy_ui_version() or FALLBACK_DAISY_UI_VERSION
        return _latest_version(DAISY_UI_REPO, fallback)[0]

    _parse_configured_version(version_str, "TAILWIND_CLI_DAISY_UI_VERSION")
    return version_str


_VERSION_PATTERN = re.compile(r"tailwindcss v(\d+\.\d+\.\d+)")


@functools.cache
def detect_binary_version(cli_path: Path) -> Version | None:
    """Detect the version of a Tailwind CSS CLI binary.

    Runs ``<cli_path> --help`` and parses the version from the first line of
    stdout. Returns None on any failure (timeout, non-zero exit, unparseable
    output) — callers are expected to treat None as "unknown" and skip any
    version comparisons rather than raising.

    Note: ``--version`` is intentionally not used because the Tailwind CLI
    interprets unknown flags as a build invocation, which would run a full
    CSS build instead of reporting the version.

    Args:
        cli_path: Path to the CLI binary.

    Returns:
        Parsed Version on success, None on any failure.
    """

    try:
        result = subprocess.run(
            [str(cli_path), "--help"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if result.returncode != 0:
        return None

    match = _VERSION_PATTERN.search(result.stdout)
    if not match:
        return None

    try:
        return Version.parse(match.group(1))
    except ValueError:
        return None


def _resolve_system_binary(binary_name: str) -> Path:
    """Resolve a binary on the user's PATH.

    Args:
        binary_name: Name of the executable to look up (e.g. "tailwindcss").

    Returns:
        Absolute path to the binary.

    Raises:
        ValueError: If the binary cannot be found on PATH.
    """

    found = shutil.which(binary_name)
    if not found:
        raise ConfigurationError(
            f"TAILWIND_CLI_USE_SYSTEM_BINARY is enabled, but the binary {binary_name!r} "
            "could not be found on PATH. Install it (e.g. 'brew install tailwindcss') "
            "or disable TAILWIND_CLI_USE_SYSTEM_BINARY to use the automatic download instead."
            + (f" {DAISY_UI_DEFAULT_CHANGED} {KEEP_CLI_EXTRA_HINT}" if _uses_default_daisy_ui_source() else "")
        )
    return Path(found)


def _get_system_binary_name(*, uses_cli_extra: bool) -> str:
    """Return the explicit binary name or the DaisyUI-aware default."""

    override = getattr(settings, "TAILWIND_CLI_SYSTEM_BINARY_NAME", None)
    if override:
        return override
    return CLI_EXTRA_NAME if uses_cli_extra else OFFICIAL_CLI_NAME


def _resolve_cli_path(platform_info: PlatformInfo, version_str: str, asset_name: str) -> tuple[Path, bool]:
    """Return the CLI path and whether the library manages the binary at that path."""

    if binary := _user_binary():
        # The user put an executable at this exact path; we use it as it is.
        return binary.resolve(), False

    cli_path = Path(getattr(settings, "TAILWIND_CLI_PATH", None) or MANAGED_DIR)
    if not cli_path.is_absolute():
        cli_path = Path(settings.BASE_DIR) / cli_path

    return (
        cli_path.expanduser()
        / f"{asset_name}-{platform_info.system}-{platform_info.machine}-{version_str}{platform_info.extension}"
    ), True


def _absolute(path: Path) -> Path:
    """Normalise ``path`` for comparison without touching the filesystem.

    Resolves a relative path against the working directory the way Django resolves a relative
    ``STATICFILES_DIRS`` entry, and collapses ``..`` segments. Unlike ``Path.resolve()`` this costs
    no syscalls, so it is safe on the render path.
    """

    return Path(os.path.abspath(path))


def _staticfiles_dir_path(entry: str | tuple[str, str] | list[str] | Path) -> Path:
    """Return the filesystem path of a STATICFILES_DIRS entry.

    An entry is either a path or a ``(prefix, path)`` pair for a prefixed directory. Django's
    ``FileSystemFinder`` accepts that pair as a list or a tuple, so both are unpacked here.

    The path is returned as configured — relative stays relative, because ``dist_css`` is built
    from it and is handed to the Tailwind CLI as ``--output``.
    """

    if isinstance(entry, (list, tuple)):
        entry = entry[1]
    return Path(entry)


def _get_staticfile_path() -> str:
    """Return the filesystem path of the first STATICFILES_DIRS entry as a string."""

    return str(_staticfiles_dir_path(settings.STATICFILES_DIRS[0]))


def _resolve_src_css(src: str | Path) -> Path:
    """Resolve a configured source CSS path.

    A leading ``~`` is a home directory, as it already is for ``TAILWIND_CLI_PATH``. Everything
    still relative afterwards is resolved against ``BASE_DIR``.
    """

    src_path = Path(src).expanduser()
    if not src_path.is_absolute():
        src_path = Path(settings.BASE_DIR) / src_path
    return src_path


def _resolve_css_paths() -> tuple[list[CSSEntry], bool]:
    """Return CSS entries and whether their source CSS is managed.

    CSS_MAP entries and an explicit SRC_CSS belong to the user. Only the default
    single-file source may be overwritten. An empty destination raises ConfigurationError.
    """

    staticfile_path = _get_staticfile_path()

    css_map_raw = getattr(settings, "TAILWIND_CLI_CSS_MAP", None)
    if css_map_raw:
        # Type assertion after validation in _validate_css_settings()
        css_map: list[tuple[str, str]] = css_map_raw
        entries: list[CSSEntry] = []
        for src, dist in css_map:
            src_path = _resolve_src_css(src)

            dist_path = Path(staticfile_path) / dist

            name = Path(src).stem

            entries.append(
                CSSEntry(
                    name=name,
                    src_css=src_path,
                    dist_css=dist_path,
                    dist_css_base=str(dist),
                )
            )

        # Multi-file mode never overwrites default config
        return entries, False

    dist_css_base = getattr(settings, "TAILWIND_CLI_DIST_CSS", "css/tailwind.css")
    if not dist_css_base:
        raise ConfigurationError(
            "TAILWIND_CLI_DIST_CSS must not be None. Either remove the setting or provide a valid CSS path."
        )

    dist_css = Path(staticfile_path) / dist_css_base

    src_css = getattr(settings, "TAILWIND_CLI_SRC_CSS", None)
    if not src_css:
        src_css = f"{MANAGED_DIR}/source.css"
        overwrite_default_config = True
    else:
        overwrite_default_config = False

    src_css = _resolve_src_css(src_css)

    entry = CSSEntry(
        name="tailwind",
        src_css=src_css,
        dist_css=dist_css,
        dist_css_base=str(dist_css_base),
    )

    return [entry], overwrite_default_config


def get_css_entries() -> list[CSSEntry]:
    """Resolve validated stylesheet paths without looking up a CLI binary or release.

    Uses the same CSS validation and path resolution as ``get_config()``. Template rendering
    needs these paths even when the Tailwind CLI is unavailable on the serving machine.
    """

    _validate_css_settings()
    entries, _ = _resolve_css_paths()
    return entries


def get_config() -> Config:
    """Resolve validated CLI and stylesheet configuration from Django settings.

    May look up the latest release or search PATH, but does not execute the CLI.
    Raises ConfigurationError for missing, invalid or conflicting settings.
    """

    _validate_required_settings()

    if leftover := cli_extra_leftover():
        raise ConfigurationError(" ".join(leftover))

    use_daisy_ui = getattr(settings, "TAILWIND_CLI_USE_DAISY_UI", False)
    daisy_ui_source = _get_daisy_ui_source()
    automatic_download = getattr(settings, "TAILWIND_CLI_AUTOMATIC_DOWNLOAD", True)
    uses_system_binary = bool(getattr(settings, "TAILWIND_CLI_USE_SYSTEM_BINARY", False))
    auto_source_external_apps = bool(getattr(settings, "TAILWIND_CLI_AUTO_SOURCE_EXTERNAL_APPS", False))

    platform_info = get_platform_info()

    version_str, version = get_version()

    repo_url, asset_name = _resolve_repository()
    if not asset_name:
        raise ConfigurationError(
            "TAILWIND_CLI_ASSET_NAME must not be None. Either remove the setting or provide a valid asset name."
        )

    if uses_system_binary:
        binary_name = _get_system_binary_name(uses_cli_extra=use_daisy_ui and daisy_ui_source == "extra")
        cli_path = _resolve_system_binary(binary_name)

        # System binary mode implies auto-download is off — we never downloaded it.
        automatic_download = False

        # Configuration resolution does not execute the binary; commands check its version
        # when they are about to use it.
        manages_cli_binary = False
    else:
        if use_daisy_ui and daisy_ui_source == "extra" and repo_url == TAILWIND_REPO:
            # The managed source CSS loads @plugin "daisyui", which only tailwind-cli-extra resolves.
            raise ConfigurationError(
                f"TAILWIND_CLI_SRC_REPO = {TAILWIND_REPO!r} has no daisyUI built in. "
                'Set TAILWIND_CLI_DAISY_UI_SOURCE = "plugin" to load daisyUI with the official Tailwind CLI.'
            )
        cli_path, manages_cli_binary = _resolve_cli_path(platform_info, version_str, asset_name)

    css_entries, overwrite_default_config = _resolve_css_paths()

    download_url = _cli_download_url(repo_url, asset_name, version_str)

    daisy_ui_version_str = ""
    daisy_ui_plugin_dir = None
    if use_daisy_ui and daisy_ui_source == "plugin":
        daisy_ui_version_str = get_daisy_ui_version()
        daisy_ui_plugin_dir = managed_dir()

    return Config(
        version_str=version_str,
        version=version,
        cli_path=cli_path,
        download_url=download_url,
        css_entries=css_entries,
        overwrite_default_config=overwrite_default_config,
        automatic_download=automatic_download,
        use_daisy_ui=use_daisy_ui,
        uses_system_binary=uses_system_binary,
        auto_source_external_apps=auto_source_external_apps,
        manages_cli_binary=manages_cli_binary,
        daisy_ui_source=daisy_ui_source,
        daisy_ui_version_str=daisy_ui_version_str,
        daisy_ui_plugin_dir=daisy_ui_plugin_dir,
    )


def managed_dir() -> Path:
    """Return the directory this library owns below BASE_DIR, whatever TAILWIND_CLI_PATH says.

    It holds the managed source CSS and, in plugin mode, daisyUI's bundles.
    """

    return Path(settings.BASE_DIR) / MANAGED_DIR


def installed_daisy_ui_version() -> str | None:
    """Return the daisyUI version recorded by the last plugin download, if any."""

    try:
        return (managed_dir() / DAISY_UI_VERSION_MARKER).read_text().strip() or None
    except OSError:
        return None


def daisy_ui_plugin_reference(css_dir: Path) -> str:
    """Return the plugin directory as a CSS path, relative to ``css_dir`` where possible.

    A relative path keeps a committed source CSS working on other machines. Across Windows drives no
    relative path exists, and ``os.path.relpath`` raises ValueError.
    """

    try:
        reference = Path(os.path.relpath(managed_dir(), css_dir)).as_posix()
    except ValueError:
        return managed_dir().as_posix()

    # The CLI resolves ".django_tailwind_cli/..." as a package name, not as a path.
    return reference if reference.split("/")[0] in (".", "..") else f"./{reference}"


def daisy_ui_directives(plugin_dir: str) -> tuple[str, str]:
    """Return the ``@source not`` and ``@plugin`` lines that load daisyUI from ``plugin_dir``.

    The bundles hold every daisyUI class name; scanning them would put all of them into the output.
    """

    return f'@source not "{plugin_dir}/daisyui{{,*}}.mjs";', f'@plugin "{plugin_dir}/daisyui.mjs";'


def find_own_src_css() -> list[Path]:
    """Return the source CSS files the user owns: an explicit SRC_CSS or every CSS_MAP source.

    Raises:
        ValueError: If the configuration cannot be resolved at all.
    """

    _validate_required_settings()
    css_entries, managed = _resolve_css_paths()
    return [] if managed else [entry.src_css for entry in css_entries]


def find_src_css_in_static_dirs() -> list[tuple[Path, Path]]:
    """Return every (source CSS, static directory) pair where the source would be collected.

    A source CSS below one of the ``STATICFILES_DIRS`` entries gets collected by ``collectstatic``,
    and a manifest storage backend then rewrites the ``@import "tailwindcss";`` it contains into a
    reference to a static file that does not exist.

    Paths are normalised lexically rather than with ``Path.resolve()``: a source CSS reachable only
    through a symlinked static directory is missed, which is the price for touching no filesystem.

    Raises:
        ValueError: If the configuration cannot be resolved at all.
    """

    _validate_required_settings()
    css_entries, _ = _resolve_css_paths()
    static_dirs = [_absolute(_staticfiles_dir_path(entry)) for entry in settings.STATICFILES_DIRS]

    offenders: list[tuple[Path, Path]] = []
    for entry in css_entries:
        src_css = _absolute(entry.src_css)
        offending_dir = next((d for d in static_dirs if src_css.is_relative_to(d)), None)
        if offending_dir is not None:
            offenders.append((src_css, offending_dir))

    return offenders


def maybe_warn_version_mismatch(cli_path: Path, configured_version: str) -> None:
    """Warn when a binary this library did not download reports a different version.

    That is either a system binary found on PATH, or a ``TAILWIND_CLI_PATH`` pointing straight at an
    executable. Both are the user's file, so the mismatch is reported rather than resolved by
    replacing it.

    No warning is emitted when:
    - TAILWIND_CLI_VERSION is 'latest' (user has no explicit expectation).
    - Version detection fails (subprocess error, unparseable output).
    - The versions match, or the binary's version is in the configured release line.

    Args:
        cli_path: Path to the binary.
        configured_version: Version string or release line as returned by get_version().
    """

    # When the user set VERSION='latest', they accepted whatever is installed.
    if getattr(settings, "TAILWIND_CLI_VERSION", "latest") == "latest":
        return

    detected = detect_binary_version(cli_path)
    if detected is None:
        return

    if str(detected) == configured_version or _is_in_release_line(detected, configured_version):
        return

    warnings.warn(
        f"TAILWIND_CLI_VERSION is set to {configured_version}, but the binary at "
        f"{cli_path} reports version {detected}. Using it anyway — this file was not downloaded "
        "by django-tailwind-cli and is left as it is. Update TAILWIND_CLI_VERSION or the binary "
        "to silence this warning.",
        UserWarning,
        stacklevel=2,
    )
