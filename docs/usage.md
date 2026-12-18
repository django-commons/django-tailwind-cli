# Usage

:::{admonition} Do I have to install the Tailwind CLI?
:class: tip

**No.** The management commands of this library handle the download and installation of the Tailwind CLI. You don't have to deal with this. But you can configure the installation location and the version of the CLI you want to use. Take a look at the [settings](settings.md) section.
:::

:::{admonition} Do I have to create my own `source.css` for Tailwind 4.x?
:class: tip

**No.** The management commands also take care of this step. If no source CSS file is present yet, one with sane defaults is created at `<BASE_DIR>/.django_tailwind_cli/source.css`. You can point at a hand-written file instead by setting [`TAILWIND_CLI_SRC_CSS`](settings.md#tailwind_cli_src_css) in your Django settings — the library leaves your file alone in that case.

The generated file is **managed**: every build regenerates it, so edits you make there are replaced. The command says so before it overwrites them and keeps your version as `source.css.bak` next to it. Custom CSS belongs in a file of your own, pointed at by `TAILWIND_CLI_SRC_CSS`.
:::

:::{admonition} Is `.django_tailwind_cli/` safe to commit?
:class: tip

**No, and you don't have to do anything.** On first use the library writes a `.gitignore` containing `*` into the managed directory, so the downloaded CLI binary and the auto-generated `source.css` are silently ignored by Git — no entry in your project-level `.gitignore` needed.

The compiled stylesheet is a different matter. It is written into your static files directory, which the library does not manage, so add it yourself — `assets/css/tailwind.css` for the default configuration.
:::

## Management commands

### build

Run `python manage.py tailwind build` to create an optimized production build of the stylesheet. Every invocation rebuilds all configured stylesheets, including changes to templates, imported CSS and build options. `--force` remains accepted for compatibility and has no additional effect. Afterwards you are ready to deploy. Make sure this command runs before `python manage.py collectstatic` in your build process — with a manifest storage backend, the wrong order [fails at render time rather than at build time](whitenoise.md#build-the-css-before-collectstatic).

### watch

Run `python manage.py tailwind watch` to start a Tailwind watcher process on its own — useful if you prefer to run your debug server in a separate shell or use a workflow other than `runserver` / `runserver_plus`.

By default the watch command runs under Django's own auto-reloader (the same one `runserver` uses). Whenever you change a Python file — including `settings.py` — the watcher restarts its Python process, regenerates the default source CSS file (picking up freshly added `INSTALLED_APPS`), and respawns the Tailwind CLI subprocess. This pairs nicely with [`TAILWIND_CLI_AUTO_SOURCE_EXTERNAL_APPS`](settings.md#tailwind_cli_auto_source_external_apps): adding an editable-installed app and updating `INSTALLED_APPS` is enough — no manual restart needed.

The watch command does not need a terminal or an open stdin. It runs as a parallel task under `mise run` or in a Docker container without `tty: true`. The Tailwind CLI stops watching when its stdin closes. The command therefore gives it a pipe that only the Python process holds. On SIGTERM, SIGINT or SIGKILL to `tailwind watch` or `tailwind runserver`, the Tailwind CLI exits too. So does Django's `runserver` under `tailwind runserver`. A `tailwind watch` started in the background keeps running when its shell exits.

The command starts one Tailwind CLI per stylesheet. If one of them exits with an error, the command stops the others, names the stylesheet and exits with a non-zero code.

Pass `--noreload` if you want a single-process watch loop (e.g. in CI or when debugging the watcher itself):

```bash
python manage.py tailwind watch --noreload
```

### runserver

Run `python manage.py tailwind runserver` to start the Django debug server in parallel to a tailwind watcher process. It starts Django's `runserver`.

`--server-command NAME` starts another management command as the server, for example `runserver_plus` from [Django Extensions](installation.md#django-extensions) or `dev` from [dj-spry](https://github.com/adamghill/dj-spry). The [`TAILWIND_CLI_SERVER_COMMAND`](settings.md#tailwind_cli_server_command) setting makes that choice for the whole project. The option takes precedence over the setting. A name that is not a management command of the project is an error.

:::{note}
Up to 4.11, `tailwind runserver` starts `runserver_plus` when `django_extensions` is in `INSTALLED_APPS` and `werkzeug` is installed.
This choice is deprecated, and the system check `django_tailwind_cli.W004` reports it.
From 4.12.0, `runserver` is the default. Set `TAILWIND_CLI_SERVER_COMMAND = "runserver_plus"` to keep `runserver_plus`.
`--force-default-runserver` is deprecated as well. It acts as `--server-command runserver` and overrides the setting.
:::

Both halves are started as `python manage.py …` from `BASE_DIR`, so this command needs a `manage.py` there and refuses to start without one. Projects that keep it elsewhere run the two halves separately: `tailwind watch` in one terminal, `manage.py runserver` in another.

This command is a transparent passthrough wrapper: **every** positional argument and option other than the tailwind-specific `--force-default-runserver` and `--server-command` is forwarded verbatim to the underlying server command. That includes flags the wrapper itself does not know about (e.g. `runserver_plus`'s `--extra-file`, `--reloader-interval`, `--browser`, `--exclude-pattern`, …).

For the exhaustive list of forwarded flags, run:

```bash
python manage.py runserver --help
python manage.py runserver_plus --help   # with django-extensions
```

Examples:

```bash
# Default port (8000)
python manage.py tailwind runserver

# Custom port
python manage.py tailwind runserver 8080

# Forward arbitrary runserver / runserver_plus flags
python manage.py tailwind runserver 0.0.0.0:8000 --noreload
python manage.py tailwind runserver --print-sql --ipdb

# Start Django's runserver even with django-extensions installed
python manage.py tailwind runserver --server-command runserver

# Run dj-spry's dev server, with its own --watch flag forwarded
python manage.py tailwind runserver --server-command dev --watch ../shared
```

### download_cli

Run `python manage.py tailwind download_cli` to download the CLI without building anything. It fetches the correct version for your platform and stores it in the path configured by the `TAILWIND_CLI_PATH` setting.

### config

Run `python manage.py tailwind config` to show current Tailwind CSS configuration. This command displays the current configuration settings and their values, helping you understand how django-tailwind-cli is configured in your project.

The command shows:
- All configuration paths (CLI, CSS input/output)
- Version information
- Django settings values
- File existence status
- Platform information

### setup

Run `python manage.py tailwind setup` for a guided first-time setup. The command walks the steps in order and stops at the first blocker with instructions. Once the configuration is ready, it downloads the CLI if missing and builds every configured stylesheet, even if output files already exist. It does not prompt for anything, so it is safe to run repeatedly.

The guide covers:
1. Installation verification
2. Django settings configuration
3. CLI binary download
4. First CSS build
5. Template integration
6. Development workflow

Use it for a first-time setup, or when you want to check how the pieces fit together.

### troubleshoot

Run `python manage.py tailwind troubleshoot` to access the troubleshooting guide for common issues. This command provides solutions for the most common issues encountered when using django-tailwind-cli, with step-by-step debugging guidance.

Common issues covered:
- CSS not updating in browser
- Build failures and errors
- Missing or incorrect configuration
- Permission and download issues
- Template integration problems

### optimize

Run `python manage.py tailwind optimize` to view performance optimization tips and best practices. This command provides detailed guidance on optimizing your Tailwind CSS build performance and development workflow for the best possible experience.

Areas covered:
- Build performance optimization
- File watching efficiency
- Template scanning optimization
- Production deployment best practices
- Development workflow improvements
- Common performance pitfalls

### remove_cli

Run `python manage.py tailwind remove_cli` to remove the installed CLI binary.
It also removes downloaded daisyUI bundles and their version marker. A system binary (`TAILWIND_CLI_USE_SYSTEM_BINARY = True`) stays in place.

## Use with Docker Compose

Both `python manage.py tailwind runserver` and `python manage.py tailwind watch` run in a container without further settings:

```yaml
web:
  command: python manage.py tailwind runserver

# or

tailwind-sidecar:
  command: python manage.py tailwind watch
```

Versions before 4.8.3 need `tty: true` on that service. Without it the watcher stops right after the first build.

## Use with WhiteNoise

[WhiteNoise](https://whitenoise.readthedocs.io/) works with the defaults of this library and needs no extra configuration. See [Use with WhiteNoise](whitenoise.md) for a sample configuration and the traps around `collectstatic`.
