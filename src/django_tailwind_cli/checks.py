"""Django system checks for django-tailwind-cli.

Checks run on ``manage.py check``, on ``runserver``, and on every ``manage.py tailwind`` subcommand.
The last of those is not free: django-click skips Django's checks, so each subcommand runs them
itself (``TailwindCommand`` in ``management/commands/_group.py`` — deliberately not the group
callback, which would also check on ``tailwind COMMAND --help``). That covers the moments where a broken CSS
layout matters without putting the work on the template rendering path.
"""

from __future__ import annotations

import importlib.util
import re
from typing import Any

from django.core.checks import Warning as DjangoWarning
from django.core.checks import register

from django.apps import apps
from django.conf import settings

from django_tailwind_cli.config import (
    ConfigurationError,
    cli_extra_leftover,
    daisy_ui_directives,
    daisy_ui_plugin_reference,
    find_own_src_css,
    find_src_css_in_static_dirs,
    get_server_command,
    runs_cli_extra,
    uses_own_build,
)

SRC_CSS_IN_STATIC_DIR = "django_tailwind_cli.W001"
CLI_EXTRA_DEPRECATED = "django_tailwind_cli.W002"
BARE_DAISY_UI_PLUGIN = "django_tailwind_cli.W003"
RUNSERVER_DEFAULT_CHANGED = "django_tailwind_cli.W004"
DAISY_UI_SOURCE_NOT_SET = "django_tailwind_cli.W005"

_BARE_DAISY_UI_PLUGIN = re.compile(r"""@plugin\s+(["'])daisyui(?:/theme)?\1""")


@register("staticfiles")
def check_src_css_outside_static_dirs(app_configs: Any, **kwargs: Any) -> list[DjangoWarning]:  # noqa: ARG001
    """Report every Tailwind source CSS file that ``collectstatic`` would collect.

    Such a file is rewritten by a manifest storage backend, which cannot resolve the
    ``@import "tailwindcss";`` inside it, and ``collectstatic`` fails with a ``MissingFileError``.

    This is a warning, not an error: without a manifest storage backend the only consequence is that
    the source file is published alongside the build output. Silence it through
    ``SILENCED_SYSTEM_CHECKS`` if that is what you want.
    """

    try:
        offenders = find_src_css_in_static_dirs()
    except ConfigurationError:
        # The configuration is unusable for other reasons, and the commands report that themselves.
        return []

    return [
        DjangoWarning(
            f"The Tailwind source CSS {src_css} lies inside the static files directory {static_dir}.",
            hint=(
                "collectstatic will collect it, and a manifest storage backend then fails to "
                'resolve the @import "tailwindcss"; it contains. Move the source CSS outside of '
                "STATICFILES_DIRS."
            ),
            id=SRC_CSS_IN_STATIC_DIR,
        )
        for src_css, static_dir in offenders
    ]


@register()
def check_cli_extra_deprecation(app_configs: Any, **kwargs: Any) -> list[DjangoWarning]:  # noqa: ARG001
    """Report a configuration that runs tailwind-cli-extra."""

    if cli_extra_leftover():
        # check_daisy_ui_source_is_set reports this setup.
        return []

    try:
        extra = runs_cli_extra()
    except ConfigurationError:
        # The commands report an invalid TAILWIND_CLI_DAISY_UI_SOURCE themselves.
        return []
    if not extra:
        return []

    return [
        DjangoWarning(
            "Loading daisyUI through tailwind-cli-extra is deprecated and will be removed.",
            hint=(
                "Remove TAILWIND_CLI_DAISY_UI_SOURCE and the settings made for tailwind-cli-extra to use the "
                "official Tailwind CLI with daisyUI's plugin bundle. "
                "A source CSS of your own must then load the plugin by its path, "
                "which 'manage.py tailwind config' prints."
            ),
            id=CLI_EXTRA_DEPRECATED,
        )
    ]


@register()
def check_daisy_ui_source_is_set(app_configs: Any, **kwargs: Any) -> list[DjangoWarning]:  # noqa: ARG001
    """Report settings made for tailwind-cli-extra in a project that relied on it as the default source.

    The tailwind commands stop with a ConfigurationError in this setup. This is a warning, because an
    error would also stop every other management command that runs the checks.
    """

    leftover = cli_extra_leftover()
    if leftover is None:
        return []

    message, hint = leftover
    return [DjangoWarning(f"{message} The tailwind commands stop.", hint=hint, id=DAISY_UI_SOURCE_NOT_SET)]


@register()
def check_runserver_default_changed(app_configs: Any, **kwargs: Any) -> list[DjangoWarning]:  # noqa: ARG001
    """Report a project where `tailwind runserver` started runserver_plus by default up to 4.11."""

    if get_server_command() is not None:
        return []
    if not apps.is_installed("django_extensions") or importlib.util.find_spec("werkzeug") is None:
        return []

    return [
        DjangoWarning(
            "tailwind runserver starts runserver by default. "
            "Up to 4.11 it started runserver_plus in this project, because django_extensions is installed.",
            hint=(
                'Set TAILWIND_CLI_SERVER_COMMAND = "runserver_plus" to use runserver_plus, '
                'or "runserver" to remove this warning.'
            ),
            id=RUNSERVER_DEFAULT_CHANGED,
        )
    ]


@register()
def check_daisy_ui_plugin_reference(app_configs: Any, **kwargs: Any) -> list[DjangoWarning]:  # noqa: ARG001
    """Report an own source CSS that loads daisyUI by name while daisyUI is loaded as a plugin.

    The official CLI fails with "Can't resolve 'daisyui'", which does not name the setting that caused it.
    The managed source CSS is skipped: the next build rewrites it.
    """

    if not getattr(settings, "TAILWIND_CLI_USE_DAISY_UI", False) or cli_extra_leftover():
        return []

    try:
        if runs_cli_extra() or uses_own_build():
            # tailwind-cli-extra resolves the name, and an own build can do so as well.
            return []
        own_src_css = find_own_src_css()
    except ConfigurationError:
        return []

    warnings: list[DjangoWarning] = []
    for src_css in own_src_css:
        try:
            content = src_css.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not _BARE_DAISY_UI_PLUGIN.search(content):
            continue

        plugin_dir = daisy_ui_plugin_reference(src_css.parent)
        source_not, plugin = daisy_ui_directives(plugin_dir)
        warnings.append(
            DjangoWarning(
                f"The Tailwind source CSS {src_css} loads daisyUI by name with @plugin.",
                hint=(
                    "The official Tailwind CLI cannot resolve that name. "
                    f'Replace @plugin "daisyui" with {plugin.rstrip(";")}. '
                    f'Replace @plugin "daisyui/theme" with @plugin "{plugin_dir}/daisyui-theme.mjs". '
                    "Keep the options. "
                    f"Add {source_not} so the bundles are not scanned."
                ),
                id=BARE_DAISY_UI_PLUGIN,
            )
        )

    return warnings
