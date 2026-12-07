"""ACloudViewer CLI — controls ACloudViewer via RPC (GUI) or binary subprocess (headless).

Usage:
    # One-shot commands
    cli-anything-acloudviewer info
    cli-anything-acloudviewer --json --mode headless convert input.ply output.pcd
    cli-anything-acloudviewer process subsample input.ply -o sub.ply --voxel-size 0.05

    # Interactive REPL
    cli-anything-acloudviewer repl
    cli-anything-acloudviewer                          # also enters REPL (no subcommand)
"""

from __future__ import annotations

import functools
import json
import os
import shlex
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

import click

from cli_anything.acloudviewer.core.session import Session
from cli_anything.acloudviewer.core.scene import (
    create_project, open_project, save_project,
    add_entity_record, remove_entity_record, get_project_info,
)
from cli_anything.acloudviewer.utils.acloudviewer_backend import (
    ACloudViewerBackend, BackendError,
    POINT_CLOUD_FORMATS, MESH_FORMATS, IMAGE_FORMATS,
)
from cli_anything.acloudviewer.core.ai_registry import list_ai_commands
from cli_anything.acloudviewer.utils.installer import (
    detect_platform, fetch_releases, get_latest_release,
    find_matching_wheel, find_matching_app,
    install_wheel, install_app,
    check_installation, format_check_report,
    detect_mcp_clients, format_client_report, register_mcp_client,
    remove_mcp_client,
    cuda_compatibility_gate, run_source_build_handoff, REQUIRED_CUDA,
    InstallError, HOMEPAGE,
)
from cli_anything.acloudviewer.utils.source_builder import (
    REPO_URL as SOURCE_REPO_URL,
    DEFAULT_SOURCE_DIR, DEFAULT_PREFIX, SourceBuildError,
    plan_source_build, run_source_build, verify_build,
)
from cli_anything.acloudviewer.utils.repl_skin import ReplSkin

CLI_VERSION = "3.9.5"

# ── Global state ─────────────────────────────────────────────────────────

_session: Optional[Session] = None
_backend: Optional[ACloudViewerBackend] = None
_json_output: bool = False
_repl_mode: bool = False


def get_session() -> Session:
    global _session
    if _session is None:
        _session = Session()
    return _session


def get_backend() -> ACloudViewerBackend:
    global _backend
    if _backend is None:
        _backend = ACloudViewerBackend(mode="auto")
    return _backend


# ── Output helpers ───────────────────────────────────────────────────────

def output(data: Any, message: str = "") -> None:
    if _json_output:
        click.echo(json.dumps(data, indent=2, default=str))
    else:
        if message:
            click.echo(message)
        if isinstance(data, dict):
            _print_dict(data)
        elif isinstance(data, list):
            _print_list(data)
        else:
            click.echo(str(data))


def _print_dict(d: dict, indent: int = 0) -> None:
    prefix = "  " * indent
    for k, v in d.items():
        if isinstance(v, dict):
            click.echo(f"{prefix}{k}:")
            _print_dict(v, indent + 1)
        elif isinstance(v, list):
            click.echo(f"{prefix}{k}:")
            _print_list(v, indent + 1)
        else:
            click.echo(f"{prefix}{k}: {v}")


def _print_list(items: list, indent: int = 0) -> None:
    prefix = "  " * indent
    for i, item in enumerate(items):
        if isinstance(item, dict):
            click.echo(f"{prefix}[{i}]")
            _print_dict(item, indent + 1)
        else:
            click.echo(f"{prefix}- {item}")


def _parse_key_values(values: tuple[str, ...]) -> dict[str, Any]:
    """Parse repeatable KEY=VALUE CLI options, preserving duplicate keys."""
    result: dict[str, Any] = {}
    for token in values:
        if "=" not in token:
            raise ValueError(f"Expected KEY=VALUE, got: {token}")
        key, text = token.split("=", 1)
        key = key.strip().upper()
        if not key:
            raise ValueError(f"Empty option name: {token}")
        try:
            value = json.loads(text)
            if isinstance(value, dict) or value is None:
                value = text
        except json.JSONDecodeError:
            value = text
        if key in result:
            if not isinstance(result[key], list):
                result[key] = [result[key]]
            result[key].append(value)
        else:
            result[key] = value
    return result


# ── Error handler ────────────────────────────────────────────────────────

def handle_error(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except BackendError as e:
            if _json_output:
                click.echo(json.dumps({"error": str(e), "type": "backend_error", "status": "failed"}))
            else:
                click.echo(f"Error: {e}", err=True)
            if not _repl_mode:
                sys.exit(1)
        except FileNotFoundError as e:
            if _json_output:
                click.echo(json.dumps({"error": str(e), "type": "file_not_found", "status": "failed"}))
            else:
                click.echo(f"Error: {e}", err=True)
            if not _repl_mode:
                sys.exit(1)
        except (ValueError, IndexError, RuntimeError) as e:
            if _json_output:
                click.echo(json.dumps({"error": str(e), "type": type(e).__name__, "status": "failed"}))
            else:
                click.echo(f"Error: {type(e).__name__}: {e}", err=True)
            if not _repl_mode:
                sys.exit(1)
    return wrapper


# ── Interactive install prompt ────────────────────────────────────────────

def _prompt_install_if_missing(skin: ReplSkin) -> str | None:
    """If binary not found, interactively offer to install. Returns binary path or None."""
    binary = ACloudViewerBackend.find_binary()
    if binary:
        return binary

    skin.warning("ACloudViewer binary not found!")
    skin.info("")

    if not click.confirm("  Would you like to install ACloudViewer now?", default=True):
        skin.hint("You can install later with: cli-anything-acloudviewer install app")
        skin.hint(f"Or download manually from: {HOMEPAGE}")
        return None

    channel_choices = {"1": "stable", "2": "beta"}
    skin.info("")
    skin.info("  Choose release channel:")
    skin.info("    [1] stable  — Latest stable release (recommended)")
    skin.info("    [2] beta    — Latest development build")
    channel_input = click.prompt("  Select", type=click.Choice(["1", "2"]), default="1")
    channel = channel_choices[channel_input]

    plat = detect_platform()
    gpu_choices = {"1": False, "2": True}
    cpu_only = True
    if plat.has_nvidia_gpu:
        skin.info("")
        skin.info("  NVIDIA GPU detected. Choose variant:")
        skin.info("    [1] CUDA  — GPU-accelerated (larger download; driver checked)")
        skin.info("    [2] CPU   — CPU-only (smaller download, default)")
        gpu_input = click.prompt("  Select", type=click.Choice(["1", "2"]), default="2")
        cpu_only = gpu_choices[gpu_input]
    if not cpu_only:
        try:
            decision = cuda_compatibility_gate()
        except InstallError as e:
            skin.error(f"  {e}")
            return None
        if decision == "source":
            try:
                run_source_build_handoff()
            except InstallError as e:
                skin.error(f"  {e}")
            return None
        cpu_only = decision == "cpu"

    skin.info("")
    try:
        release = get_latest_release(channel=channel)
        skin.info(f"  Release: {release.label}")

        asset = find_matching_app(release, plat, cpu_only=cpu_only)
        if not asset:
            skin.error(f"  No matching installer for this platform.")
            skin.hint(f"  Download manually from: {HOMEPAGE}")
            return None

        skin.info(f"  Package: {asset.name} ({asset.size_mb:.0f} MB)")

        if not click.confirm("  Proceed with download and install?", default=True):
            return None

        result = install_app(asset)

        if result.get("status") == "installed" and result.get("binary"):
            skin.info("")
            skin.info(f"  Installed! Binary: {result['binary']}")
            skin.hint(f"  Tip: export ACV_BINARY={result['binary']}")
            return result["binary"]

        if result.get("status") == "downloaded":
            skin.info("")
            skin.info(f"  {result.get('message', 'Downloaded.')}")
            return None

        skin.warning(f"  Install result: {result.get('status', 'unknown')}")
        return None

    except InstallError as e:
        skin.error(f"  Install failed: {e}")
        skin.hint(f"  Download manually from: {HOMEPAGE}")
        return None
    except Exception as e:
        skin.error(f"  Unexpected error: {e}")
        return None


# ── Main CLI group ───────────────────────────────────────────────────────

@click.group(invoke_without_command=True)
@click.option("--json", "use_json", is_flag=True, help="JSON output")
@click.option("--mode", type=click.Choice(["auto", "gui", "headless"]),
              default="auto", help="Backend mode")
@click.option("--rpc-url", default="ws://127.0.0.1:6001",
              help="WebSocket URL for GUI mode")
@click.pass_context
def cli(ctx, use_json, mode, rpc_url):
    """cli-anything-acloudviewer — ACloudViewer 3D point cloud and mesh processing.

    GUI mode: controls a running ACloudViewer via JSON-RPC.
    Headless mode: invokes ACloudViewer binary in silent CLI mode.
    """
    global _json_output, _backend
    _json_output = use_json
    ReplSkin.json_mode = use_json
    _backend = ACloudViewerBackend(mode=mode, rpc_url=rpc_url)

    if ctx.invoked_subcommand is None:
        skin = ReplSkin("acloudviewer", version=CLI_VERSION)
        skin.info(f"Mode: {_backend.mode}")
        if _backend.mode == "gui":
            skin.info(f"RPC: {rpc_url}")

        binary = ACloudViewerBackend.find_binary()
        if binary:
            skin.info(f"Binary: {binary}")
        elif not use_json:
            installed = _prompt_install_if_missing(skin)
            if installed:
                _backend._binary = installed
                skin.info(f"Binary: {installed}")
        else:
            skin.warning("Binary: not found")

        ctx.invoke(repl)


# ── Info ─────────────────────────────────────────────────────────────────

@cli.command("info")
@handle_error
def cmd_info():
    """Show backend info and supported formats."""
    b = get_backend()
    fmts = ACloudViewerBackend.supported_formats()
    total = sum(len(v) for v in fmts.values())
    info = {
        "mode": b.mode,
        "binary": ACloudViewerBackend.find_binary() or "not found",
        "supported_formats": total,
    }
    get_session().snapshot("info")
    output(info)


# ── Check & Install ──────────────────────────────────────────────────────

@cli.command("check")
@handle_error
def cmd_check():
    """Check ACloudViewer installation status and suggest fixes."""
    status = check_installation()
    if _json_output:
        output(status)
    else:
        click.echo(format_check_report(status))


def _probe_rpc(url: str, timeout: float) -> dict:
    """One RPC health probe, bounded by a wall-clock timeout."""
    from cli_anything.acloudviewer.utils.rpc_client import ACloudViewerRPCClient

    def _attempt() -> dict:
        client = ACloudViewerRPCClient(url)
        client.connect()
        try:
            pong = client.ping()
            methods = client.list_methods()
            return {"reachable": True, "ping": pong,
                    "methods": len(methods) if isinstance(methods, list) else None}
        finally:
            client.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(_attempt)
        try:
            return future.result(timeout=timeout)
        except Exception as e:                    # noqa: BLE001 - reported, not raised
            return {"reachable": False, "error": f"{type(e).__name__}: {e}"[:200]}


@cli.command("doctor")
@click.option("--rpc-url", default=None,
              help="RPC endpoint (default: ws://127.0.0.1:6001)")
@click.option("--rpc-timeout", type=float, default=5.0, show_default=True,
              help="Wall-clock timeout for the RPC probe, seconds")
@click.option("--skip-rpc", is_flag=True,
              help="Skip the GUI RPC health checks")
@handle_error
def cmd_doctor(rpc_url, rpc_timeout, skip_rpc):
    """Full health check: installation + RPC connectivity + plugin registry.

    Extends `check` (installation only) with the GUI-side facts: whether the
    JSON-RPC plugin is listening on 6001, and how many AICore batch tasks the
    registry knows. Exit payload is JSON-ready for agents.
    """
    skin = ReplSkin("acloudviewer", version=CLI_VERSION)
    status = check_installation()
    registry = list_ai_commands()
    rpc_url = rpc_url or "ws://127.0.0.1:6001"

    if skip_rpc:
        rpc_result: dict = {"reachable": None, "skipped": True}
    else:
        rpc_result = _probe_rpc(rpc_url, rpc_timeout)

    doctor = {
        "installation": {
            "binary": status["binary"],
            "python_package": status["python_package"],
            "ready": status["ready"],
        },
        "rpc": {"url": rpc_url, **rpc_result},
        "ai_registry": {"tasks": len(registry),
                        "commands": sorted(i["command"] for i in registry)},
        "verdict": ("healthy" if (status["ready"] and
                                  (rpc_result.get("reachable") or
                                   rpc_result.get("reachable") is None))
                    else "binary-ready (RPC unreachable - start ACloudViewer "
                         "with the qJSonRPCPlugin for GUI control)"
                    if status["ready"]
                    else "not installed"),
    }
    if _json_output:
        output(doctor)
        return
    click.echo(format_check_report(status))
    click.echo("")
    click.echo(f"RPC ({rpc_url}): "
               + ("reachable" if rpc_result.get("reachable") else
                  "skipped" if rpc_result.get("reachable") is None
                  else f"unreachable ({rpc_result.get('error')})"))
    if rpc_result.get("reachable"):
        click.echo(f"  ping:    {rpc_result.get('ping')}")
        click.echo(f"  methods: {rpc_result.get('methods')}")
    click.echo(f"AI registry: {len(registry)} batch tasks")
    click.echo(f"Verdict: {doctor['verdict']}")


@cli.group("install")
def install_group():
    """Install ACloudViewer components (binary app or Python wheel)."""
    pass


@install_group.command("wheel")
@click.option("--channel", type=click.Choice(["stable", "beta", "any"]),
              default="stable", help="Release channel")
@click.option("--cuda", is_flag=True,
              help="Opt into the GPU wheel (default: CPU-only; the GPU wheel "
                   "bundles the CUDA runtime and is much larger). The NVIDIA "
                   "driver is checked before download, same as install app.")
@click.option("--force-cuda", is_flag=True,
              help="Bypass the CUDA driver check (nvidia-smi misreports on "
                   "some setups; the wheel may fail at runtime)")
@click.option("--cpu-only", is_flag=True,
              help="CPU-only variant (the default; kept for compatibility)")
@click.option("--pip-args", default="", help="Extra args passed to pip install")
@handle_error
def install_wheel_cmd(channel, cuda, force_cuda, cpu_only, pip_args):
    """Download and install the cloudViewer Python wheel."""
    skin = ReplSkin("acloudviewer", version=CLI_VERSION)
    if cuda and cpu_only:
        skin.error("--cuda and --cpu-only are mutually exclusive.")
        return
    cpu_only = not cuda
    plat = detect_platform()

    skin.info(f"Platform: {plat.os_id} {plat.os_version}, "
              f"Python {plat.python_version[0]}.{plat.python_version[1]}, "
              f"arch={plat.arch}")

    # Same pre-download gate as the desktop flavor: the GPU wheel bundles
    # the CUDA runtime, so an incompatible driver wastes the same bandwidth
    # for the same unusable result.
    if cuda:
        if plat.os_id == "macos":
            skin.error("macOS has no CUDA wheel; install the CPU wheel "
                       "(the default — re-run without --cuda).")
            return
        try:
            decision = cuda_compatibility_gate(force=force_cuda)
        except InstallError as e:
            skin.error(str(e))
            return
        if decision == "source":
            try:
                run_source_build_handoff()
            except InstallError as e:
                skin.error(str(e))
            return
        cpu_only = decision == "cpu"

    try:
        release = get_latest_release(channel=channel)
    except InstallError as e:
        skin.error(str(e))
        return
    skin.info(f"Release: {release.label}")

    asset = find_matching_wheel(release, plat, cpu_only=cpu_only)
    if not asset:
        if cuda and not cpu_only:
            skin.error(
                f"--cuda requested but no matching CUDA wheel for "
                f"{plat.python_tag} / {plat.manylinux_tag}; re-run without "
                f"--cuda for the CPU wheel."
            )
        else:
            skin.error(
                f"No matching wheel found for {plat.python_tag} / {plat.manylinux_tag}.\n"
                f"  Visit {HOMEPAGE} to download manually."
            )
        return

    skin.info(f"Package: {asset.name} ({asset.size_mb:.0f} MB)")

    extra_args = pip_args.split() if pip_args else None
    try:
        result = install_wheel(asset, pip_args=extra_args)
    except InstallError as e:
        skin.error(str(e))
        return

    output(result, message="cloudViewer Python wheel installed successfully.")


@install_group.command("app")
@click.option("--channel", type=click.Choice(["stable", "beta", "any"]),
              default="stable", help="Release channel")
@click.option("--cuda", is_flag=True,
              help="Opt into the CUDA build (default: CPU). The NVIDIA driver "
                   "is checked before download; incompatible hosts get a "
                   "re-check / abort / CPU choice.")
@click.option("--force-cuda", is_flag=True,
              help="Bypass the CUDA driver check (nvidia-smi misreports on "
                   "some setups; the app may fail at runtime)")
@click.option("--cpu-only", is_flag=True,
              help="CPU-only variant (the default; kept for compatibility)")
@click.option("--install-dir", type=click.Path(), default=None,
              help="Install location (default: ~/.local/share/ACloudViewer)")
@click.option("--from-file", "local_file", type=click.Path(exists=True), default=None,
              help="Install from a local .run/.dmg/.exe file instead of downloading")
@handle_error
def install_app_cmd(channel, cuda, force_cuda, cpu_only, install_dir, local_file):
    """Download and install the ACloudViewer desktop application binary."""
    skin = ReplSkin("acloudviewer", version=CLI_VERSION)

    if cuda and cpu_only:
        skin.error("--cuda and --cpu-only are mutually exclusive.")
        return

    if local_file:
        from cli_anything.acloudviewer.utils.installer import install_app_from_file
        from pathlib import Path as P
        target = P(install_dir) if install_dir else None
        try:
            result = install_app_from_file(P(local_file), install_dir=target)
        except InstallError as e:
            skin.error(str(e))
            return
        output(result)
        if result.get("binary"):
            skin.info(f"export ACV_BINARY={result['binary']}")
        return

    plat = detect_platform()

    skin.info(f"Platform: {plat.os_id} {plat.os_version}, arch={plat.arch}, "
              f"NVIDIA GPU: {'yes' if plat.has_nvidia_gpu else 'no'}")

    # CUDA is explicit opt-in; GPU presence alone never selects it.
    cpu_only = not cuda
    if cuda:
        if plat.os_id == "macos":
            skin.error("macOS has no CUDA build; install the CPU build "
                       "(the default — re-run without --cuda).")
            return
        try:
            decision = cuda_compatibility_gate(force=force_cuda)
        except InstallError as e:
            skin.error(str(e))
            return
        if decision == "source":
            try:
                run_source_build_handoff()
            except InstallError as e:
                skin.error(str(e))
            return
        cpu_only = decision == "cpu"

    try:
        release = get_latest_release(channel=channel)
    except InstallError as e:
        skin.error(str(e))
        return
    skin.info(f"Release: {release.label}")

    asset = find_matching_app(release, plat, cpu_only=cpu_only)
    if not asset:
        skin.error(
            f"No matching installer found for this platform.\n"
            f"  Visit {HOMEPAGE} to download manually."
        )
        return
    if cuda and not cpu_only and "-cpu-" in asset.name:
        # Explicit --cuda must not be silently swapped for a CPU asset.
        skin.error("--cuda requested but this release has no CUDA installer "
                   "for this platform; re-run without --cuda for the CPU build.")
        return

    skin.info(f"Installer: {asset.name} ({asset.size_mb:.0f} MB)")

    from pathlib import Path as P
    target = P(install_dir) if install_dir else None
    try:
        result = install_app(asset, install_dir=target)
    except InstallError as e:
        skin.error(str(e))
        return

    output(result)

    if result.get("binary"):
        skin.info("Add to your shell profile for permanent use:")
        skin.info(f"  export ACV_BINARY={result['binary']}")


@install_group.command("auto")
@click.option("--channel", type=click.Choice(["stable", "beta", "any"]),
              default="stable", help="Release channel")
@click.option("--cuda", is_flag=True,
              help="Opt into CUDA builds (default: CPU; driver checked before download)")
@click.option("--force-cuda", is_flag=True,
              help="Bypass the CUDA driver check (nvidia-smi misreports on "
                   "some setups; the app may fail at runtime)")
@click.option("--cpu-only", is_flag=True,
              help="CPU-only variant (the default; kept for compatibility)")
@handle_error
def install_auto_cmd(channel, cuda, force_cuda, cpu_only):
    """Auto-detect missing components and install them."""
    skin = ReplSkin("acloudviewer", version=CLI_VERSION)
    if cuda and cpu_only:
        skin.error("--cuda and --cpu-only are mutually exclusive.")
        return
    cpu_only = not cuda
    plat = detect_platform()
    status = check_installation()

    if status["ready"] and status["python_package"]["found"]:
        skin.info("Everything is already installed!")
        output(status)
        return

    if cuda and plat.os_id == "macos":
        skin.error("macOS has no CUDA build; install the CPU build "
                   "(the default — re-run without --cuda).")
        return
    # Gate whenever ANY CUDA download is about to happen — the wheel branch
    # below consumes cpu_only too, so a present binary must not skip the gate
    # for a missing GPU wheel.
    if cuda and (not status["binary"]["found"]
                 or not status["python_package"]["found"]):
        try:
            decision = cuda_compatibility_gate(force=force_cuda)
        except InstallError as e:
            skin.error(str(e))
            return
        if decision == "source":
            try:
                run_source_build_handoff()
            except InstallError as e:
                skin.error(str(e))
            return
        cpu_only = decision == "cpu"

    try:
        release = get_latest_release(channel=channel)
    except InstallError as e:
        skin.error(str(e))
        return
    skin.info(f"Using release: {release.label}")

    if not status["binary"]["found"]:
        skin.section("Installing ACloudViewer binary...")
        asset = find_matching_app(release, plat, cpu_only=cpu_only)
        if asset:
            try:
                result = install_app(asset)
                output(result)
                if result.get("binary"):
                    skin.info(f"Binary installed: {result['binary']}")
                    skin.info(f"  export ACV_BINARY={result['binary']}")
            except InstallError as e:
                skin.error(f"App install failed: {e}")
        else:
            skin.warning(f"No matching app found. Visit {HOMEPAGE}")

    if not status["python_package"]["found"]:
        skin.section("Installing cloudViewer Python wheel...")
        asset = find_matching_wheel(release, plat, cpu_only=cpu_only)
        if asset:
            try:
                result = install_wheel(asset)
                output(result)
            except InstallError as e:
                skin.error(f"Wheel install failed: {e}")
        else:
            skin.warning(f"No matching wheel found. Visit {HOMEPAGE}")


@install_group.command("clients")
@click.option("--client", "clients",
              type=click.Choice(["claude-code", "claude-desktop", "codex", "cursor"]),
              multiple=True, help="Register only these clients (repeatable)")
@click.option("--all", "register_all", is_flag=True,
              help="Register every detected client (required for non-interactive shells)")
@click.option("--remove", "remove_entry", is_flag=True,
              help="Remove the acloudviewer entry instead of adding it (symmetric undo)")
@click.option("--mode", type=click.Choice(["auto", "gui", "headless"]),
              default="auto", show_default=True,
              help="Backend mode written into each client config")
@click.option("--dry-run", is_flag=True,
              help="Show what would be written without modifying files")
@handle_error
def install_clients_cmd(clients, register_all, remove_entry, mode, dry_run):
    """Register (or with --remove, unregister) the MCP server with detected AI clients.

    Merges one `acloudviewer` entry into each client's own config file after
    saving a `<file>.bak` backup next to it; --remove deletes that same entry
    (only when it points at this MCP server) with the same backup. Non-
    interactive callers (agents, CI) must pass --all or --client.
    """
    skin = ReplSkin("acloudviewer", version=CLI_VERSION)
    targets = detect_mcp_clients()

    if clients:
        by_key = {t.key: t for t in targets}
        selected = [by_key[k] for k in clients]
        for t in selected:
            if not t.detected:
                skin.warning(f"{t.title} not detected ({t.detail}); processing anyway")
    elif register_all:
        selected = [t for t in targets if t.detected and t.config_path is not None]
    elif sys.stdin.isatty() and sys.stdout.isatty() and not _json_output:
        selected = []
        verb = "Remove MCP server entry from" if remove_entry else \
            "Register MCP server with"
        for t in targets:
            if t.config_path is None:
                continue
            state = "detected" if t.detected else "not detected"
            if click.confirm(f"{verb} {t.title} ({state})?", default=False):
                selected.append(t)
    else:
        skin.error(
            "Non-interactive shell: pass --all to process every detected "
            "client, or --client <name> for specific ones."
        )
        return

    if not selected:
        skin.info("No MCP client configs were modified.")
        output({"mode": mode, "remove": remove_entry, "dry_run": dry_run,
                "clients": []})
        return

    if remove_entry:
        results = [remove_mcp_client(t, dry_run=dry_run) for t in selected]
    else:
        results = [register_mcp_client(t, mode=mode, dry_run=dry_run)
                   for t in selected]
    payload = {"mode": mode, "remove": remove_entry, "dry_run": dry_run,
               "clients": results}
    if _json_output:
        output(payload)
    else:
        click.echo(format_client_report(targets, results))


@install_group.command("source")
@click.option("--dir", "source_dir", type=click.Path(file_okay=False),
              default=None,
              help="Existing clone or checkout target "
                   "(default: ~/ACloudViewer-src)")
@click.option("--repo", default=SOURCE_REPO_URL, show_default=True,
              help="ACloudViewer git repository to clone")
@click.option("--branch", default=None,
              help="Branch or tag to clone (default: repository default)")
@click.option("--prefix", type=click.Path(file_okay=False), default=None,
              help="CMAKE_INSTALL_PREFIX (default: ~/install)")
@click.option("--jobs", "-j", type=int, default=None,
              help="Parallel build jobs (default: capped at 12)")
@click.option("--cpu-only", is_flag=True,
              help="Disable CUDA module (Windows explicit; the Linux script "
                   "auto-detects CUDA anyway)")
@click.option("--skip-env/--with-env", default=False,
              help="Skip conda env creation / SDK setup steps "
                   "(Linux: the setup script is idempotent and self-skips)")
@click.option("--skip-build", is_flag=True,
              help="Configure only (Linux: passed through to the setup script)")
@click.option("--dry-run", is_flag=True,
              help="Print the full plan without cloning or building")
@click.option("--yes", "-y", is_flag=True,
              help="Non-interactive: proceed without confirmation")
@handle_error
def install_source_cmd(source_dir, repo, branch, prefix, jobs, cpu_only,
                       skip_env, skip_build, dry_run, yes):
    """One-command source build from docs/guides/compiling_doc.

    Linux uses apt + pyenv via the repository's idempotent one-click script;
    macOS and Windows use conda environments from .ci/*.yml. This is a long
    (hours) operation - run --dry-run first to review the plan.
    """
    skin = ReplSkin("acloudviewer", version=CLI_VERSION)
    target = Path(source_dir).expanduser() if source_dir else DEFAULT_SOURCE_DIR

    if not target.exists() and not dry_run:
        skin.info(f"Cloning {repo} → {target} ...")
        clone_argv = ["git", "clone", "--depth", "1", repo, str(target)]
        if branch:
            clone_argv = ["git", "clone", "--depth", "1", "--branch",
                          branch, repo, str(target)]
        completed = subprocess.run(clone_argv)
        if completed.returncode != 0:
            skin.error(f"git clone failed (exit {completed.returncode})")
            return
    elif target.exists() and not (target / "CMakeLists.txt").is_file() and not dry_run:
        skin.error(f"{target} exists but is not the ACloudViewer source tree "
                   "(no CMakeLists.txt); pass --dir explicitly.")
        return

    try:
        plan = plan_source_build(
            source_dir=target,
            prefix=Path(prefix).expanduser() if prefix else DEFAULT_PREFIX,
            jobs=jobs, cpu_only=cpu_only, skip_env=skip_env,
            skip_build=skip_build)
    except SourceBuildError as e:
        skin.error(str(e))
        return

    if dry_run:
        if _json_output:
            output({"platform": plan.platform,
                    "steps": [{"name": s.name, "argv": s.argv,
                               "optional": s.optional}
                              for s in plan.steps],
                    "notes": plan.notes})
        else:
            click.echo(plan.describe())
            click.echo("\n(dry-run) nothing was cloned, built, or installed.")
        return

    if not yes and sys.stdin.isatty() and not _json_output:
        click.echo(plan.describe())
        if not click.confirm(f"\nProceed with the {plan.platform} source "
                             "build (hours, GB of disk)?", default=False):
            skin.info("Aborted.")
            return

    skin.info(f"Starting {plan.platform} source build ({len(plan.steps)} "
              "steps) ...")
    try:
        results = run_source_build(plan, echo=click.echo)
    except SourceBuildError as e:
        skin.error(str(e))
        return

    binary = verify_build(plan)
    payload = {"platform": plan.platform, "source_dir": str(plan.source_dir),
               "prefix": str(plan.prefix), "steps": results,
               "binary": binary}
    if binary:
        skin.info(f"Built binary: {binary}")
        skin.info(f"  export ACV_BINARY={binary}")
    else:
        skin.warning("Build finished, but no ACloudViewer binary was found "
                     "in the build tree or prefix; check the step output.")
    output(payload)


@install_group.command("models")
@click.option("--task", default=None,
              help="Prefetch models for one task through its native batch "
                   "command (injects DOWNLOAD=1)")
@click.option("--list", "list_matrix", is_flag=True,
              help="Show which tasks support headless prefetch "
                   "(binary schema is the source of truth)")
@click.option("--image", "images", multiple=True, type=click.Path(exists=True),
              help="Minimal input image (repeatable; same as ai run)")
@click.option("--input-dir", type=click.Path(exists=True, file_okay=False))
@click.option("--input-list", type=click.Path(exists=True, dir_okay=False))
@click.option("--model")
@click.option("--device")
@click.option("--threads", type=int)
@click.option("--out-dir", type=click.Path(file_okay=False), default=None,
              help="Model cache/output dir "
                   "(default: ~/cloudViewer_data/extract/<task>)")
@click.option("--option", "extra_options", multiple=True,
              help="Additional task option KEY=VALUE (repeatable)")
@click.option("--timeout", type=int, default=3600, show_default=True)
@handle_error
def install_models_cmd(task, list_matrix, images, input_dir, input_list,
                       model, device, threads, out_dir, extra_options, timeout):
    """Headless AICore model prefetch (no GUI needed).

    The binary catalog owns model names, URLs, and SHA-256 digests; this
    command only drives the plugin's native DOWNLOAD=1 path. Support is
    judged by a zero-side-effect DOWNLOAD parser probe against the actual
    binary, not a hardcoded list: ecvAICoreBatch::prepare() commands accept
    the token (the fetch runs through the shared ecvModelDownloader), while
    the handleSchemaHelp legacy bridge (multi-view-recon, yolo-track, sam3d)
    rejects it with "Unknown argument". The probe therefore stays truthful
    even if a command migrates between the two forms. Tasks that reject
    DOWNLOAD must prefetch through the GUI dialog.
    """
    skin = ReplSkin("acloudviewer", version=CLI_VERSION)
    backend = get_backend()

    if list_matrix or not task:
        if not list_matrix:
            skin.error("Pass --task <name> (see ai list) or --list for the "
                       "headless prefetch matrix.")
            return
        rows = []
        for item in list_ai_commands():
            name = item["name"]
            try:
                supported = _probe_download_support(backend, name)
                rows.append({"task": name, "command": item["command"],
                             "headless_prefetch": supported})
            except BackendError as e:
                rows.append({"task": name, "command": item["command"],
                             "headless_prefetch": None,
                             "error": str(e)[-200:]})
        output(rows)
        return

    try:
        supported = _probe_download_support(backend, task)
    except BackendError as e:
        skin.error(str(e))
        return
    if not supported:
        skin.error(
            f"Task '{task}' rejects DOWNLOAD in its headless parser (legacy "
            "handleSchemaHelp bridge command); prefetch it through the GUI "
            "dialog (ecvModelDownloader) or place catalog GGUFs under "
            "~/cloudViewer_data/extract/ manually.")
        return

    options = _parse_key_values(extra_options)
    if images:
        options["IMAGE"] = list(images)
    for key, value in (("INPUT_DIR", input_dir), ("INPUT_LIST", input_list),
                       ("MODEL", model), ("DEVICE", device),
                       ("THREADS", threads)):
        if value is not None:
            options[key] = value
    options["DOWNLOAD"] = True
    options.setdefault("OUT_DIR", out_dir or
                       str(Path.home() / "cloudViewer_data" / "extract" / task))
    result = backend.ai_run(task, options, timeout=timeout)
    get_session().snapshot(f"install models {task}")
    output(result)


def _probe_download_support(backend: "ACloudViewerBackend", task: str,
                            timeout: int = 60) -> bool:
    """Probe whether the binary's parser consumes DOWNLOAD for a task.

    A zero-side-effect `DOWNLOAD 1` probe (no inputs, so every command fails
    before model load): ecvAICoreBatch::prepare() commands accept the token
    and fail later on the missing OUT_DIR, while legacy handleSchemaHelp
    bridge commands reject it with "Unknown argument". The verdict follows
    whichever form the shipped binary uses, so migrating a command between
    the two forms flips it automatically — no hardcoded task list to drift.
    """
    try:
        backend.ai_run(task, {"DOWNLOAD": True}, timeout=timeout)
        return True  # defensive: never observed (OUT_DIR is required)
    except BackendError as exc:
        message = str(exc)
        if "Unknown argument" in message:
            return False
        if "does not provide" in message:
            # The binary lacks the task itself (old build); surface that.
            raise
        # Missing-argument / validation failures mean the parser accepted
        # DOWNLOAD and got further — the capability is present.
        return True


# ══════════════════════════════════════════════════════════════════════════
# GUI MODE — commands requiring a running ACloudViewer with JSON-RPC
# ══════════════════════════════════════════════════════════════════════════

@cli.command("open")
@click.argument("file_path", type=click.Path(exists=True))
@handle_error
def cmd_open(file_path):
    """Open a file in ACloudViewer (GUI mode)."""
    file_path = str(Path(file_path).resolve())
    result = get_backend().open_file(file_path)
    get_session().snapshot(f"open {file_path}")
    output(result)


# ══════════════════════════════════════════════════════════════════════════
# HEADLESS MODE — commands that invoke ACloudViewer binary in -SILENT mode
# ══════════════════════════════════════════════════════════════════════════

@cli.command("convert")
@click.argument("input_file", type=click.Path(exists=True))
@click.argument("output_file", type=click.Path())
@handle_error
def cmd_convert(input_file, output_file):
    """Convert between file formats using ACloudViewer binary."""
    result = get_backend().convert_format(input_file, output_file)
    get_session().snapshot(f"convert {input_file} → {output_file}")
    output(result)


@cli.command("batch-convert")
@click.argument("input_dir", type=click.Path(exists=True))
@click.argument("output_dir", type=click.Path())
@click.option("--format", "-f", "output_format", default=".ply")
@click.option("--filter-ext", multiple=True, default=None)
@handle_error
def cmd_batch_convert(input_dir, output_dir, output_format, filter_ext):
    """Convert all files in a directory to a target format."""
    exts = list(filter_ext) if filter_ext else None
    result = get_backend().batch_convert(
        input_dir, output_dir,
        output_format=output_format,
        input_extensions=exts)
    get_session().snapshot(f"batch-convert {input_dir} → {output_dir}")
    output(result)


@cli.command("formats")
@handle_error
def cmd_formats():
    """List all supported file formats."""
    skin = ReplSkin("acloudviewer", version=CLI_VERSION)
    if _json_output:
        output(ACloudViewerBackend.supported_formats())
    else:
        skin.section("Point Cloud")
        skin.info(", ".join(sorted(POINT_CLOUD_FORMATS)))
        skin.section("Mesh")
        skin.info(", ".join(sorted(MESH_FORMATS)))
        skin.section("Image")
        skin.info(", ".join(sorted(IMAGE_FORMATS)))


# ── Scene (GUI) ──

@cli.group("scene")
def scene_group():
    """[GUI] Scene tree operations."""
    pass


@scene_group.command("list")
@click.option("--recursive/--no-recursive", default=True)
@handle_error
def scene_list(recursive):
    """List all entities in the scene."""
    result = get_backend().scene_list(recursive=recursive)
    output(result)


@scene_group.command("info")
@click.argument("entity_id", type=int)
@handle_error
def scene_info(entity_id):
    """Show entity details."""
    result = get_backend().scene_info(entity_id)
    output(result)


@scene_group.command("remove")
@click.argument("entity_id", type=int)
@handle_error
def scene_remove(entity_id):
    """Remove an entity from the scene."""
    get_backend().scene_remove(entity_id)
    get_session().snapshot(f"scene remove {entity_id}")
    output({"entity_id": entity_id, "status": "removed"})


@scene_group.command("show")
@click.argument("entity_id", type=int)
@handle_error
def scene_show(entity_id):
    """Show (unhide) an entity."""
    get_backend().scene_set_visible(entity_id, True)
    output({"entity_id": entity_id, "visible": True})


@scene_group.command("hide")
@click.argument("entity_id", type=int)
@handle_error
def scene_hide(entity_id):
    """Hide an entity."""
    get_backend().scene_set_visible(entity_id, False)
    output({"entity_id": entity_id, "visible": False})


@scene_group.command("select")
@click.argument("entity_ids", nargs=-1, type=int, required=True)
@handle_error
def scene_select(entity_ids):
    """Select one or more entities."""
    get_backend().scene_select(list(entity_ids))
    output({"selected": list(entity_ids)})


@scene_group.command("clear")
@handle_error
def scene_clear():
    """Remove all entities from the scene."""
    get_backend().scene_clear()
    get_session().snapshot("scene clear")
    output({"status": "cleared"})


# ── Entity (GUI) ──

@cli.group("entity")
def entity_group():
    """[GUI] Entity manipulation."""
    pass


@entity_group.command("rename")
@click.argument("entity_id", type=int)
@click.argument("name")
@handle_error
def entity_rename(entity_id, name):
    """Rename an entity."""
    get_backend().entity_rename(entity_id, name)
    get_session().snapshot(f"entity rename {entity_id} → {name}")
    output({"entity_id": entity_id, "name": name})


@entity_group.command("set-color")
@click.argument("entity_id", type=int)
@click.argument("r", type=int)
@click.argument("g", type=int)
@click.argument("b", type=int)
@handle_error
def entity_set_color(entity_id, r, g, b):
    """Set entity display color (RGB 0-255)."""
    get_backend().entity_set_color(entity_id, r, g, b)
    output({"entity_id": entity_id, "color": [r, g, b]})


# ── Export ──

@cli.command("export")
@click.argument("entity_id", type=int)
@click.argument("output_file", type=click.Path())
@handle_error
def cmd_export(entity_id, output_file):
    """Export an entity to a file (GUI mode)."""
    output_file = str(Path(output_file).resolve())
    result = get_backend().export_file(entity_id, output_file)
    get_session().snapshot(f"export {entity_id} → {output_file}")
    output(result)


# ── Clear (deprecated alias for `scene clear`) ──

@cli.command("clear", deprecated=True)
@handle_error
def cmd_clear():
    """Clear all entities — use `scene clear` instead."""
    get_backend().scene_clear()
    get_session().snapshot("clear")
    output({"status": "cleared"})


# ── Methods ──

@cli.command("methods")
@handle_error
def cmd_methods():
    """List all available RPC methods (GUI mode)."""
    b = get_backend()
    if b.mode != "gui":
        raise BackendError("methods command requires GUI mode")
    result = b._rpc.list_methods()
    output(result)


# ── View (GUI) ──

@cli.group("view")
def view_group():
    """[GUI] View control."""
    pass


@view_group.command("screenshot")
@click.argument("filename", type=click.Path())
@handle_error
def view_screenshot(filename):
    """Capture viewport screenshot."""
    filename = str(Path(filename).resolve())
    result = get_backend().screenshot_gui(filename)
    get_session().snapshot(f"screenshot {filename}")
    output(result)


@view_group.command("camera")
@handle_error
def view_camera():
    """Get camera parameters."""
    result = get_backend().get_camera()
    output(result)


@view_group.command("orient")
@click.argument("direction", type=click.Choice(
    ["top", "bottom", "front", "back", "left", "right", "iso1", "iso2"],
    case_sensitive=False))
@handle_error
def view_orient(direction):
    """Set camera view orientation."""
    get_backend().view_set_orientation(direction.lower())
    output({"orientation": direction.lower()})


@view_group.command("zoom")
@click.option("--entity", "entity_id", type=int, default=None,
              help="Zoom to a specific entity")
@handle_error
def view_zoom(entity_id):
    """Zoom to fit all entities or a specific entity."""
    get_backend().view_zoom_fit(entity_id)
    output({"status": "zoomed", "entity_id": entity_id})


@view_group.command("refresh")
@handle_error
def view_refresh_cmd():
    """Force a display redraw."""
    get_backend().view_refresh()
    output({"status": "refreshed"})


@view_group.command("perspective")
@click.argument("mode", type=click.Choice(["object", "viewer"],
                case_sensitive=False))
@handle_error
def view_perspective(mode):
    """Set perspective projection mode."""
    get_backend().view_set_perspective(mode.lower())
    output({"perspective": mode.lower()})


@view_group.command("pointsize")
@click.argument("action", type=click.Choice(["+", "-", "increase", "decrease"]))
@handle_error
def view_pointsize(action):
    """Adjust point display size (+ or -)."""
    act = "increase" if action in ("+", "increase") else "decrease"
    get_backend().view_set_point_size(act)
    output({"point_size": act})


@view_group.command("list")
@handle_error
def view_list():
    """List all 3D views with their active flag (agent-test probe)."""
    output(get_backend().view_list())


@view_group.command("pick-entity")
@click.argument("x", type=float)
@click.argument("y", type=float)
@handle_error
def view_pick_entity(x, y):
    """Entity pick probe at logical pixel X Y (pickObject chain)."""
    output(get_backend().view_pick_entity(x, y))


@view_group.command("pick-point")
@click.argument("x", type=float)
@click.argument("y", type=float)
@handle_error
def view_pick_point(x, y):
    """Point-pick probe at logical pixel X Y (octree chain)."""
    output(get_backend().view_pick_point(x, y))


@view_group.command("select-region")
@click.argument("x1", type=float)
@click.argument("y1", type=float)
@click.argument("x2", type=float)
@click.argument("y2", type=float)
@handle_error
def view_select_region(x1, y1, x2, y2):
    """Selection probe over the logical-pixel rectangle X1 Y1 X2 Y2."""
    output(get_backend().view_select_region(x1, y1, x2, y2))


# ── Cloud (GUI) ──

@cli.group("cloud")
def cloud_group():
    """[GUI] Point cloud operations on scene entities."""
    pass


@cloud_group.command("paint-uniform")
@click.argument("entity_id", type=int)
@click.argument("r", type=int)
@click.argument("g", type=int)
@click.argument("b", type=int)
@handle_error
def cloud_paint_uniform(entity_id, r, g, b):
    """Paint all points with a uniform color (RGB 0-255)."""
    result = get_backend().cloud_paint_uniform_gui(entity_id, r, g, b)
    output(result)


@cloud_group.command("paint-by-height")
@click.argument("entity_id", type=int)
@click.option("--axis", type=click.Choice(["x", "y", "z"]), default="z")
@handle_error
def cloud_paint_by_height(entity_id, axis):
    """Colorize a point cloud by height gradient."""
    result = get_backend().cloud_paint_by_height_gui(entity_id, axis=axis)
    output(result)


@cloud_group.command("paint-by-scalar-field")
@click.argument("entity_id", type=int)
@click.option("--field", "field_name", default="", help="Scalar field name")
@handle_error
def cloud_paint_by_scalar_field(entity_id, field_name):
    """Colorize a point cloud by a scalar field."""
    result = get_backend().cloud_paint_by_scalar_field_gui(entity_id,
                                                           field_name=field_name)
    output(result)


@cloud_group.command("get-scalar-fields")
@click.argument("entity_id", type=int)
@handle_error
def cloud_get_scalar_fields(entity_id):
    """List all scalar fields on a point cloud."""
    result = get_backend().cloud_get_scalar_fields(entity_id)
    output(result)


@cloud_group.command("crop")
@click.argument("entity_id", type=int)
@click.option("--min-x", type=float, required=True)
@click.option("--min-y", type=float, required=True)
@click.option("--min-z", type=float, required=True)
@click.option("--max-x", type=float, required=True)
@click.option("--max-y", type=float, required=True)
@click.option("--max-z", type=float, required=True)
@handle_error
def cloud_crop_gui(entity_id, min_x, min_y, min_z, max_x, max_y, max_z):
    """Crop a point cloud by bounding box (GUI mode)."""
    result = get_backend().crop(
        "", "", min_x=min_x, min_y=min_y, min_z=min_z,
        max_x=max_x, max_y=max_y, max_z=max_z, entity_id=entity_id)
    output(result)


# ── Mesh (GUI) ──

@cli.group("mesh")
def mesh_group():
    """[GUI] Mesh operations on scene entities."""
    pass


@mesh_group.command("simplify")
@click.argument("entity_id", type=int)
@click.option("--method", type=click.Choice(["quadric", "vertex_clustering"]),
              default="quadric")
@click.option("--target-triangles", type=int, default=10000)
@click.option("--voxel-size", type=float, default=0.05)
@handle_error
def mesh_simplify(entity_id, method, target_triangles, voxel_size):
    """Simplify a triangle mesh."""
    result = get_backend().mesh_simplify_gui(
        entity_id, method=method,
        target_triangles=target_triangles, voxel_size=voxel_size)
    output(result)


@mesh_group.command("smooth")
@click.argument("entity_id", type=int)
@click.option("--method", type=click.Choice(["laplacian", "taubin", "simple"]),
              default="laplacian")
@click.option("--iterations", type=int, default=5)
@click.option("--lambda", "lambda_val", type=float, default=0.5)
@click.option("--mu", type=float, default=-0.53)
@handle_error
def mesh_smooth(entity_id, method, iterations, lambda_val, mu):
    """Smooth a triangle mesh."""
    result = get_backend().mesh_smooth_gui(
        entity_id, method=method, iterations=iterations,
        lambda_val=lambda_val, mu=mu)
    output(result)


@mesh_group.command("subdivide")
@click.argument("entity_id", type=int)
@click.option("--method", type=click.Choice(["midpoint", "loop"]),
              default="midpoint")
@click.option("--iterations", type=int, default=1)
@handle_error
def mesh_subdivide(entity_id, method, iterations):
    """Subdivide a triangle mesh."""
    result = get_backend().mesh_subdivide_gui(
        entity_id, method=method, iterations=iterations)
    output(result)


@mesh_group.command("sample-points")
@click.argument("entity_id", type=int)
@click.option("--method", type=click.Choice(["uniform", "poisson_disk"]),
              default="uniform")
@click.option("--count", type=int, default=100000)
@handle_error
def mesh_sample_points(entity_id, method, count):
    """Sample points from a mesh surface."""
    result = get_backend().mesh_sample_points_gui(
        entity_id, method=method, count=count)
    output(result)


# ── Transform ──

@cli.group("transform")
def transform_group():
    """[Mixed] Transformation operations (apply=GUI, apply-file=Headless)."""
    pass


@transform_group.command("apply")
@click.argument("entity_id", type=int)
@click.argument("matrix", nargs=16, type=float)
@handle_error
def transform_apply(entity_id, matrix):
    """Apply a 4x4 transformation matrix to an entity (GUI mode).

    MATRIX: 16 floats in column-major order (OpenGL convention).
    """
    get_backend().transform_apply_gui(entity_id, list(matrix))
    get_session().snapshot(f"transform apply {entity_id}")
    output({"entity_id": entity_id, "status": "transformed"})


@transform_group.command("apply-file")
@click.argument("input_file", type=click.Path(exists=True))
@click.argument("matrix_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def transform_apply_file(input_file, matrix_file, output_file):
    """Apply a transformation matrix from a file (headless mode)."""
    result = get_backend().apply_transformation(input_file, output_file, matrix_file)
    get_session().snapshot(f"transform apply-file {input_file}")
    output(result)


# ──Scalar Field Group (convenience wrapper for process sf-* commands) ──

@cli.group("sf")
def sf_group():
    """Scalar field shortcuts (headless). Aliases for `process sf-*` commands."""
    pass


# ── Normals Group (convenience aliases for process *-normals commands) ──

@cli.group("normals")
def normals_group():
    """Normal vector shortcuts (headless). Aliases for `process *-normals` commands."""
    pass


# ── AICore plugin batch inference ───────────────────────────────────────

@cli.group("ai")
def ai_group():
    """AICore plugin inference and reconstruction (GUI RPC or headless)."""
    pass


@ai_group.command("list")
@handle_error
def ai_list():
    """List stable AICore batch tasks the paired ACloudViewer supports."""
    output(get_backend().ai_list())


@ai_group.command("schema")
@click.argument("task")
@click.option("--timeout", type=int, default=60, show_default=True)
@handle_error
def ai_schema(task, timeout):
    """Query TASK's option schema from the actual ACloudViewer binary."""
    output(get_backend().ai_schema(task, timeout=timeout))


@ai_group.command("run")
@click.argument("task")
@click.option("--image", "images", multiple=True,
              type=click.Path(exists=True), help="Input image (repeatable)")
@click.option("--input-dir", type=click.Path(exists=True, file_okay=False))
@click.option("--input-list", type=click.Path(exists=True, dir_okay=False))
@click.option("--out-dir", type=click.Path(file_okay=False))
@click.option("--model")
@click.option("--device")
@click.option("--threads", type=int)
@click.option("--download/--no-download", default=None)
@click.option("--result-json", type=click.Path(dir_okay=False))
@click.option("--option", "extra_options", multiple=True,
              help="Any task option as KEY=VALUE; repeat for lists")
@click.option("--timeout", type=int, default=1800, show_default=True,
              help="Timeout in seconds")
@handle_error
def ai_run(task, images, input_dir, input_list, out_dir, model, device,
           threads, download, result_json, extra_options, timeout):
    """Run TASK over external data; all plugin options remain available."""
    options = _parse_key_values(extra_options)
    if images:
        options["IMAGE"] = list(images)
    for key, value in (("INPUT_DIR", input_dir), ("INPUT_LIST", input_list),
                       ("OUT_DIR", out_dir), ("MODEL", model),
                       ("DEVICE", device), ("THREADS", threads),
                       ("DOWNLOAD", download), ("RESULT_JSON", result_json)):
        if value is not None:
            options[key] = value
    result = get_backend().ai_run(task, options, timeout=timeout)
    get_session().snapshot(f"ai run {task}")
    output(result)


# ── Generic plugin command passthrough ──────────────────────────────────

@cli.group("plugin")
def plugin_group():
    """Run ordinary or third-party plugin CLI commands headlessly."""
    pass


@plugin_group.command("run")
@click.argument("command")
@click.option("--arg", "args", multiple=True,
              help="Raw trailing argument (repeatable, preserves order)")
@click.option("--option", "option_values", multiple=True,
              help="KEY=VALUE pair (repeatable; duplicate keys are retained)")
@click.option("--timeout", type=int, default=300, show_default=True)
@handle_error
def plugin_run(command, args, option_values, timeout):
    """Pass through any registered -COMMAND, including normal plugins."""
    result = get_backend().plugin_run(
        command, args=list(args), options=_parse_key_values(option_values),
        timeout=timeout)
    get_session().snapshot(f"plugin run {command}")
    output(result)


# ── Generic UI drivers (GUI) ──

@cli.group("ui")
def ui_group():
    """[GUI] Generic UI drivers: discover and trigger any QAction."""
    pass


@ui_group.command("list-actions")
@handle_error
def ui_list_actions():
    """List every triggerable QAction (plugins, menus, toolbars)."""
    output(get_backend().ui_list_actions())


@ui_group.command("trigger-action")
@click.argument("text")
@handle_error
def ui_trigger_action(text):
    """Trigger the QAction whose text matches TEXT (exact, else unique
    case-insensitive substring). This is how an agent opens any plugin
    dialog, e.g. 'LingBot-Map Reconstruction'."""
    output(get_backend().ui_trigger_action(text))


@cli.group("qt")
def qt_group():
    """[GUI] Qt-reflection invoke on any Q_INVOKABLE/slot (qt.invokeMethod)."""
    pass


@qt_group.command("invoke")
@click.option("--method", "method", required=True)
@click.option("--class-contains", default="")
@click.option("--object-contains", default="")
@click.option("--arg", "args", multiple=True,
              help="Literal argument (repeatable; JSON scalars parsed)")
@click.option("--all", "invoke_all", is_flag=True,
              help="Invoke on EVERY matching object, not just one")
@handle_error
def qt_invoke_cmd(method, class_contains, object_contains, args, invoke_all):
    """Invoke METHOD on the object matching --class-contains/--object-contains.

    Parameterized targets must take QVariant parameters (the RPC contract);
    0-arg methods have no type constraint. Example:

    qt invoke --method rpcStartReplay --class-contains LingbotMapDialog
    """
    parsed_args = []
    for raw in args:
        try:
            parsed_args.append(json.loads(raw))
        except (json.JSONDecodeError, ValueError):
            parsed_args.append(raw)
    result = get_backend().qt_invoke(
        method, class_contains=class_contains,
        object_contains=object_contains, args=list(parsed_args),
        invoke_all=invoke_all)
    output(result)


# ── qLingbotMap replay/display automation (GUI) ──

@cli.group("lingbotmap")
def lingbotmap_group():
    """[GUI] Drive the LingBot-Map plugin replay/display for regression
    verification.

    Entry path: `ui trigger-action "LingBot-Map Reconstruction"` opens the
    dialog; `run-test-scene` selects a scene and clicks the real Run button.
    Every command routes through the SAME signal chains the dialog buttons
    emit, so a passing CLI flow is a passing user flow.
    """
    pass


@lingbotmap_group.command("run-test-scene")
@click.argument("scene")
@handle_error
def lingbotmap_run_test_scene(scene):
    """Select test scene SCENE (int index or case-insensitive name
    fragment, e.g. "Loop") and click the REAL Run button."""
    value: Any = int(scene) if scene.isdigit() else scene
    output(get_backend().lingbotmap_run_test_scene(value))


@lingbotmap_group.command("replay")
@click.argument("action",
                type=click.Choice(["start", "pause", "stop", "seek"]))
@click.option("--frame", type=int, default=None,
              help="Target frame for seek (required for seek; refused "
                   "while playing, official viewer semantics)")
@handle_error
def lingbotmap_replay_cmd(action, frame):
    """Replay transport: start / pause / stop / seek --frame N.

    start = Play (or Resume from pause), pause = freeze on the current
    frame, stop = restore every frame and rewind.
    """
    output(get_backend().lingbotmap_replay(action, frame=frame))


@lingbotmap_group.command("display")
@click.option("--threshold", type=float, default=1.5, show_default=True,
              help="Visibility threshold (>= materialization threshold)")
@click.option("--point-size", type=int, default=3, show_default=True,
              help="Point size in pixels")
@click.option("--cam-size", type=int, default=260, show_default=True,
              help="Camera frustum size, % of auto baseline")
@click.option("--show-cameras/--no-show-cameras", default=True,
              show_default=True)
@click.option("--stride", type=int, default=3, show_default=True,
              help="Show one frustum every N frames")
@handle_error
def lingbotmap_display_cmd(threshold, point_size, cam_size, show_cameras,
                           stride):
    """Commit the Result-display state (ABSOLUTE apply — the same five
    values a manual slider release sends; pass all five for a
    deterministic state)."""
    output(get_backend().lingbotmap_display(
        threshold, point_size, cam_size, show_cameras, stride))


# ── Processing (headless) ──

@cli.group("process")
def process_group():
    """[Headless] Point cloud and mesh processing (no GUI needed)."""
    pass


@process_group.command("subsample")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--method", type=click.Choice(["SPATIAL", "RANDOM", "OCTREE"]),
              default="SPATIAL")
@click.option("--voxel-size", type=float, default=0.05,
              help="Spatial step or parameter")
@handle_error
def process_subsample(input_file, output_file, method, voxel_size):
    """Subsample a point cloud."""
    result = get_backend().subsample(input_file, output_file,
                                     method=method, parameter=voxel_size)
    get_session().snapshot(f"subsample {input_file}")
    output(result)


@process_group.command("normals")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--radius", type=float, default=0.0, help="Search radius (0=auto)")
@handle_error
def process_normals(input_file, output_file, radius):
    """Compute normals for a point cloud."""
    result = get_backend().compute_normals(input_file, output_file, radius=radius)
    get_session().snapshot(f"normals {input_file}")
    output(result)


@process_group.command("icp")
@click.argument("data_file", type=click.Path(exists=True))
@click.argument("reference_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path())
@click.option("--iterations", type=int, default=100)
@handle_error
def process_icp(data_file, reference_file, output_file, iterations):
    """ICP registration between two point clouds."""
    result = get_backend().icp_registration(
        data_file, reference_file,
        output_path=output_file, iterations=iterations)
    get_session().snapshot(f"icp {data_file} ↔ {reference_file}")
    output(result)


@process_group.command("sor")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--knn", type=int, default=6)
@click.option("--sigma", type=float, default=1.0)
@handle_error
def process_sor(input_file, output_file, knn, sigma):
    """Statistical outlier removal."""
    result = get_backend().sor_filter(input_file, output_file, knn=knn, sigma=sigma)
    get_session().snapshot(f"sor {input_file}")
    output(result)


@process_group.command("c2c-dist")
@click.argument("compared_file", type=click.Path(exists=True))
@click.argument("reference_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path())
@click.option("--max-dist", type=float, default=0.0)
@handle_error
def process_c2c_dist(compared_file, reference_file, output_file, max_dist):
    """Compute cloud-to-cloud distances."""
    result = get_backend().c2c_distance(
        compared_file, reference_file,
        output_path=output_file, max_dist=max_dist)
    get_session().snapshot(f"c2c-dist {compared_file} ↔ {reference_file}")
    output(result)


@process_group.command("c2m-dist")
@click.argument("cloud_file", type=click.Path(exists=True))
@click.argument("mesh_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path())
@click.option("--max-dist", type=float, default=0.0)
@handle_error
def process_c2m_dist(cloud_file, mesh_file, output_file, max_dist):
    """Compute cloud-to-mesh distances."""
    result = get_backend().c2m_distance(
        cloud_file, mesh_file,
        output_path=output_file, max_dist=max_dist)
    get_session().snapshot(f"c2m-dist {cloud_file} ↔ {mesh_file}")
    output(result)


@process_group.command("crop")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--min-x", type=float, required=True)
@click.option("--min-y", type=float, required=True)
@click.option("--min-z", type=float, required=True)
@click.option("--max-x", type=float, required=True)
@click.option("--max-y", type=float, required=True)
@click.option("--max-z", type=float, required=True)
@handle_error
def process_crop(input_file, output_file, min_x, min_y, min_z, max_x, max_y, max_z):
    """Crop a point cloud by axis-aligned bounding box (headless)."""
    result = get_backend().crop(
        input_file, output_file,
        min_x, min_y, min_z, max_x, max_y, max_z)
    get_session().snapshot(f"crop {input_file}")
    output(result)


@process_group.command("density")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--radius", type=float, default=0.5)
@handle_error
def process_density(input_file, output_file, radius):
    """Compute local density."""
    result = get_backend().density(input_file, output_file, radius=radius)
    get_session().snapshot(f"density {input_file}")
    output(result)


@process_group.command("curvature")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--type", "curv_type", type=click.Choice(["MEAN", "GAUSS"]),
              default="MEAN")
@click.option("--radius", type=float, default=0.5)
@handle_error
def process_curvature(input_file, output_file, curv_type, radius):
    """Compute curvature."""
    result = get_backend().curvature(input_file, output_file,
                                     curvature_type=curv_type, radius=radius)
    get_session().snapshot(f"curvature {input_file}")
    output(result)


@process_group.command("roughness")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--radius", type=float, default=0.5)
@handle_error
def process_roughness(input_file, output_file, radius):
    """Compute roughness."""
    result = get_backend().roughness(input_file, output_file, radius=radius)
    get_session().snapshot(f"roughness {input_file}")
    output(result)


@process_group.command("delaunay")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--max-edge-length", type=float, default=0.0)
@handle_error
def process_delaunay(input_file, output_file, max_edge_length):
    """Delaunay triangulation (mesh reconstruction)."""
    result = get_backend().delaunay(input_file, output_file,
                                    max_edge_length=max_edge_length)
    get_session().snapshot(f"delaunay {input_file}")
    output(result)


@process_group.command("sample-mesh")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--points", type=int, default=100000)
@handle_error
def process_sample_mesh(input_file, output_file, points):
    """Sample points from a mesh surface."""
    result = get_backend().sample_mesh(input_file, output_file, points=points)
    get_session().snapshot(f"sample-mesh {input_file}")
    output(result)


@process_group.command("color-banding")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--axis", type=click.Choice(["X", "Y", "Z"]), default="Z")
@click.option("--frequency", type=float, default=10.0)
@handle_error
def process_color_banding(input_file, output_file, axis, frequency):
    """Apply color banding along an axis."""
    result = get_backend().color_banding(input_file, output_file,
                                          axis=axis, frequency=frequency)
    get_session().snapshot(f"color-banding {input_file}")
    output(result)


@process_group.command("pcv")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--n-rays", type=int, default=256, help="Number of rays")
@click.option("--resolution", type=int, default=1024, help="Grid resolution")
@click.option("--180", "mode_180", is_flag=True, help="Upper hemisphere only")
@click.option("--is-closed", is_flag=True, help="Treat mesh as closed")
@handle_error
def process_pcv(input_file, output_file, n_rays, resolution, mode_180, is_closed):
    """Compute PCV (ambient occlusion / sky visibility)."""
    result = get_backend().pcv(input_file, output_file,
                               n_rays=n_rays, resolution=resolution,
                               mode_180=mode_180, is_closed=is_closed)
    get_session().snapshot(f"pcv {input_file}")
    output(result)


@process_group.command("csf")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--scenes", type=click.Choice(["SLOPE", "RELIEF", "FLAT"], case_sensitive=False),
              default="RELIEF", help="Scene type: SLOPE, RELIEF, or FLAT")
@click.option("--cloth-resolution", type=float, default=2.0,
              help="Cloth grid resolution (default: 2.0)")
@click.option("--max-iteration", type=int, default=500)
@click.option("--class-threshold", type=float, default=0.5)
@click.option("--proc-slope", is_flag=True, help="Enable slope post-processing")
@click.option("--export-ground", is_flag=True, help="Export ground subset")
@click.option("--export-offground", is_flag=True, help="Export off-ground subset")
@handle_error
def process_csf(input_file, output_file, scenes, cloth_resolution, max_iteration,
                class_threshold, proc_slope, export_ground, export_offground):
    """CSF ground filtering (Cloth Simulation Filter)."""
    result = get_backend().csf(input_file, output_file,
                               scenes=scenes, cloth_resolution=cloth_resolution,
                               max_iteration=max_iteration, class_threshold=class_threshold,
                               proc_slope=proc_slope, export_ground=export_ground,
                               export_offground=export_offground)
    get_session().snapshot(f"csf {input_file}")
    output(result)


@process_group.command("ransac")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--epsilon", type=float, default=0.005, help="Absolute epsilon")
@click.option("--bitmap-epsilon", type=float, default=0.01)
@click.option("--support-points", type=int, default=500)
@click.option("--max-normal-dev", type=float, default=25.0, help="Max normal deviation (degrees)")
@click.option("--probability", type=float, default=0.01)
@click.option("--primitives", type=str, multiple=True,
              help="Primitives to detect: PLANE, SPHERE, CYLINDER, CONE, TORUS (can repeat)")
@handle_error
def process_ransac(input_file, output_file, epsilon, bitmap_epsilon, support_points,
                   max_normal_dev, probability, primitives):
    """RANSAC shape detection."""
    result = get_backend().ransac(input_file, output_file,
                                  epsilon=epsilon, bitmap_epsilon=bitmap_epsilon,
                                  support_points=support_points, max_normal_dev=max_normal_dev,
                                  probability=probability,
                                  primitives=list(primitives) if primitives else None)
    get_session().snapshot(f"ransac {input_file}")
    output(result)


@process_group.command("m3c2")
@click.argument("cloud1_file", type=click.Path(exists=True))
@click.argument("cloud2_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path())
@click.option("--params-file", type=click.Path(exists=True), required=True,
              help="M3C2 parameters file (required)")
@click.option("--core-points", type=click.Path(exists=True), default=None,
              help="Optional third cloud used as core points")
@handle_error
def process_m3c2(cloud1_file, cloud2_file, output_file, params_file, core_points):
    """Compute M3C2 distances between two point clouds."""
    result = get_backend().m3c2(cloud1_file, cloud2_file,
                                params_file=params_file,
                                output_path=output_file,
                                core_points_path=core_points)
    get_session().snapshot(f"m3c2 {cloud1_file} ↔ {cloud2_file}")
    output(result)


@process_group.command("canupo")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--classifier", type=click.Path(exists=True), required=True,
              help="CANUPO classifier file (.prm)")
@click.option("--use-confidence", type=float, default=None,
              help="Confidence threshold (>= 0) for classification")
@handle_error
def process_canupo(input_file, output_file, classifier, use_confidence):
    """Apply CANUPO classification."""
    result = get_backend().canupo(input_file, output_file, classifier_file=classifier,
                                  use_confidence=use_confidence)
    get_session().snapshot(f"canupo {input_file}")
    output(result)


@process_group.command("facets")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--algo", type=click.Choice(["KD_TREE", "FAST_MARCHING"]),
              default="KD_TREE", help="Extraction algorithm")
@click.option("--error-max", type=float, default=0.2, help="Max error per facet")
@click.option("--min-points", type=int, default=10, help="Min points per facet")
@click.option("--max-edge-length", type=float, default=1.0)
@click.option("--octree-level", type=int, default=8, help="For fast marching algo")
@click.option("--classify", is_flag=True, help="Classify facets by orientation")
@click.option("--export-shp", type=click.Path(), help="Export facets to shapefile")
@click.option("--export-csv", type=click.Path(), help="Export facets info to CSV")
@handle_error
def process_facets(input_file, output_file, algo, error_max, min_points,
                   max_edge_length, octree_level, classify, export_shp, export_csv):
    """Extract planar facets from a point cloud."""
    result = get_backend().facets(
        input_file, output_file, algo=algo, error_max=error_max,
        min_points=min_points, max_edge_length=max_edge_length,
        octree_level=octree_level, classify=classify,
        export_shp=export_shp, export_csv=export_csv)
    get_session().snapshot(f"facets {input_file}")
    output(result)


@process_group.command("hough-normals")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--k", "k_neighbors", type=int, default=100, help="Number of neighbors")
@click.option("--t", "t_accumulators", type=int, default=1000, help="Number of accumulators")
@click.option("--n-phi", type=int, default=15, help="Number of phi bins")
@click.option("--n-rot", type=int, default=5, help="Number of rotations")
@handle_error
def process_hough_normals(input_file, output_file, k_neighbors, t_accumulators, n_phi, n_rot):
    """Compute normals using Hough transform method."""
    result = get_backend().hough_normals(
        input_file, output_file, k=k_neighbors, t=t_accumulators,
        n_phi=n_phi, n_rot=n_rot)
    get_session().snapshot(f"hough-normals {input_file}")
    output(result)


# ── qPCL plugin (PCL_* CLI) ──

@process_group.command("pcl-sor")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--k", type=int, default=6, help="Number of neighbors")
@click.option("--std", type=float, default=1.0, help="Standard deviation multiplier")
@handle_error
def process_pcl_sor(input_file, output_file, k, std):
    """PCL statistical outlier removal (-PCL_SOR)."""
    result = get_backend().pcl_sor(input_file, output_file, k=k, std=std)
    get_session().snapshot(f"pcl-sor {input_file}")
    output(result)


@process_group.command("pcl-normal-estimation")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--knn", type=float, default=10.0, help="KNN mode: neighbor count")
@click.option("--radius", type=float, default=None,
              help="If set, use radius search instead of KNN")
@click.option("--no-curvature", is_flag=True, help="Skip curvature scalar field")
@handle_error
def process_pcl_normal_estimation(input_file, output_file, knn, radius, no_curvature):
    """PCL normal estimation (-PCL_NORMAL_ESTIMATION)."""
    result = get_backend().pcl_normal_estimation(
        input_file, output_file,
        knn=knn, radius=radius, curvature=not no_curvature)
    get_session().snapshot(f"pcl-normal-estimation {input_file}")
    output(result)


@process_group.command("pcl-mls")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--search-radius", type=float, default=0.03)
@click.option("--order", type=int, default=2, help="Polynomial order")
@click.option("--compute-normals", is_flag=True)
@handle_error
def process_pcl_mls(input_file, output_file, search_radius, order, compute_normals):
    """PCL MLS smoothing (-PCL_MLS)."""
    result = get_backend().pcl_mls(
        input_file, output_file,
        search_radius=search_radius, order=order,
        compute_normals=compute_normals)
    get_session().snapshot(f"pcl-mls {input_file}")
    output(result)


@process_group.command("pcl-euclidean-cluster")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--tolerance", type=float, default=0.02)
@click.option("--min-size", type=int, default=100)
@click.option("--max-size", type=int, default=250000)
@handle_error
def process_pcl_euclidean_cluster(input_file, output_file, tolerance, min_size, max_size):
    """PCL Euclidean clustering (-PCL_EUCLIDEAN_CLUSTER)."""
    result = get_backend().pcl_euclidean_cluster(
        input_file, output_file,
        tolerance=tolerance, min_size=min_size, max_size=max_size)
    get_session().snapshot(f"pcl-euclidean-cluster {input_file}")
    output(result)


@process_group.command("pcl-sac-segmentation")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--model", type=int, default=0)
@click.option("--dist-thresh", type=float, default=0.01)
@click.option("--method", type=int, default=0)
@click.option("--max-iter", type=int, default=100)
@click.option("--probability", type=float, default=0.95)
@click.option("--normal-dist-weight", type=float, default=0.1)
@click.option("--min-radius", type=float, default=-10000.0)
@click.option("--max-radius", type=float, default=10000.0)
@handle_error
def process_pcl_sac_segmentation(input_file, output_file, model, dist_thresh, method,
                                 max_iter, probability, normal_dist_weight,
                                 min_radius, max_radius):
    """PCL SAC segmentation (-PCL_SAC_SEGMENTATION)."""
    result = get_backend().pcl_sac_segmentation(
        input_file, output_file,
        model=model, dist_thresh=dist_thresh, method=method, max_iter=max_iter,
        probability=probability, normal_dist_weight=normal_dist_weight,
        min_radius=min_radius, max_radius=max_radius)
    get_session().snapshot(f"pcl-sac-segmentation {input_file}")
    output(result)


@process_group.command("pcl-region-growing")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--smoothness", type=float, default=3.0)
@click.option("--curvature", type=float, default=1.0)
@click.option("--min-size", type=int, default=50)
@click.option("--max-size", type=int, default=100000)
@click.option("--neighbors", type=int, default=30)
@handle_error
def process_pcl_region_growing(input_file, output_file, smoothness, curvature,
                               min_size, max_size, neighbors):
    """PCL region growing (-PCL_REGION_GROWING)."""
    result = get_backend().pcl_region_growing(
        input_file, output_file,
        smoothness=smoothness, curvature=curvature,
        min_size=min_size, max_size=max_size, neighbors=neighbors)
    get_session().snapshot(f"pcl-region-growing {input_file}")
    output(result)


@process_group.command("pcl-greedy-triangulation")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--search-radius", type=int, default=25)
@click.option("--max-neighbors", type=int, default=100)
@click.option("--max-surface-angle", type=int, default=45)
@click.option("--min-angle", type=int, default=10)
@click.option("--max-angle", type=int, default=120)
@click.option("--weighting", type=float, default=2.5)
@handle_error
def process_pcl_greedy_triangulation(input_file, output_file, search_radius,
                                     max_neighbors, max_surface_angle, min_angle,
                                     max_angle, weighting):
    """PCL greedy surface triangulation (-PCL_GREEDY_TRIANGULATION); needs normals."""
    result = get_backend().pcl_greedy_triangulation(
        input_file, output_file,
        search_radius=search_radius, max_neighbors=max_neighbors,
        max_surface_angle=max_surface_angle, min_angle=min_angle,
        max_angle=max_angle, weighting=weighting)
    get_session().snapshot(f"pcl-greedy-triangulation {input_file}")
    output(result)


@process_group.command("pcl-poisson-recon")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--depth", type=int, default=8)
@click.option("--scale", type=float, default=1.25)
@click.option("--samples-per-node", type=float, default=3.0)
@click.option("--degree", type=int, default=2)
@click.option("--iso-divide", type=int, default=8)
@click.option("--solver-divide", type=int, default=8)
@handle_error
def process_pcl_poisson_recon(input_file, output_file, depth, scale,
                              samples_per_node, degree, iso_divide, solver_divide):
    """PCL Poisson surface reconstruction (-PCL_POISSON_RECON); needs normals."""
    result = get_backend().pcl_poisson_recon(
        input_file, output_file,
        depth=depth, scale=scale, samples_per_node=samples_per_node,
        degree=degree, iso_divide=iso_divide, solver_divide=solver_divide)
    get_session().snapshot(f"pcl-poisson-recon {input_file}")
    output(result)


@process_group.command("pcl-marching-cubes")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--method", type=int, default=0)
@click.option("--grid-res", type=int, default=50)
@click.option("--iso-level", type=float, default=0.0)
@click.option("--epsilon", type=float, default=0.01)
@handle_error
def process_pcl_marching_cubes(input_file, output_file, method, grid_res,
                               iso_level, epsilon):
    """PCL marching cubes (-PCL_MARCHING_CUBES); needs normals."""
    result = get_backend().pcl_marching_cubes(
        input_file, output_file,
        method=method, grid_res=grid_res, iso_level=iso_level, epsilon=epsilon)
    get_session().snapshot(f"pcl-marching-cubes {input_file}")
    output(result)


@process_group.command("pcl-convex-hull")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--alpha", type=float, default=0.0,
              help="Concave hull if >0; convex hull if 0")
@click.option("--dimension", type=int, default=3)
@handle_error
def process_pcl_convex_hull(input_file, output_file, alpha, dimension):
    """PCL convex/concave hull (-PCL_CONVEX_HULL)."""
    result = get_backend().pcl_convex_hull(
        input_file, output_file, alpha=alpha, dimension=dimension)
    get_session().snapshot(f"pcl-convex-hull {input_file}")
    output(result)


@process_group.command("pcl-don-segmentation")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--small-scale", type=float, default=5.0, help="Small normal scale multiplier")
@click.option("--large-scale", type=float, default=10.0, help="Large normal scale multiplier")
@click.option("--min-don", type=float, default=0.3, help="Min DoN magnitude")
@click.option("--max-don", type=float, default=1.3, help="Max DoN magnitude")
@click.option("--field", type=str, default="curvature", help="Filter field name")
@click.option("--cluster-tol", type=float, default=0.02, help="Cluster tolerance multiplier")
@click.option("--min-size", type=int, default=100, help="Min cluster size")
@click.option("--max-size", type=int, default=25000, help="Max cluster size")
@handle_error
def process_pcl_don(input_file, output_file, small_scale, large_scale,
                    min_don, max_don, field, cluster_tol, min_size, max_size):
    """PCL Difference of Normals segmentation."""
    result = get_backend().pcl_don_segmentation(
        input_file, output_file, small_scale=small_scale,
        large_scale=large_scale, min_don=min_don, max_don=max_don,
        field=field, cluster_tol=cluster_tol, min_size=min_size, max_size=max_size)
    get_session().snapshot(f"pcl-don-segmentation {input_file}")
    output(result)


@process_group.command("pcl-mincut-segmentation")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--fx", type=float, required=True, help="Foreground seed X")
@click.option("--fy", type=float, required=True, help="Foreground seed Y")
@click.option("--fz", type=float, required=True, help="Foreground seed Z")
@click.option("--neighbors", type=int, default=14, help="Number of neighbors")
@click.option("--sigma", type=float, default=0.25, help="Sigma for smooth cost")
@click.option("--back-radius", type=float, default=0.8, help="Background penalty radius")
@click.option("--fore-weight", type=float, default=0.5, help="Foreground penalty weight")
@handle_error
def process_pcl_mincut(input_file, output_file, fx, fy, fz,
                       neighbors, sigma, back_radius, fore_weight):
    """PCL Min-Cut segmentation (requires foreground seed point)."""
    result = get_backend().pcl_mincut_segmentation(
        input_file, output_file, fx=fx, fy=fy, fz=fz,
        neighbors=neighbors, sigma=sigma,
        back_radius=back_radius, fore_weight=fore_weight)
    get_session().snapshot(f"pcl-mincut-segmentation {input_file}")
    output(result)


@process_group.command("pcl-fast-global-registration")
@click.argument("input_file", type=click.Path(exists=True))
@click.argument("reference_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--feature-radius", type=float, required=True,
              help="FPFH feature radius")
@handle_error
def process_pcl_fgr(input_file, reference_file, output_file, feature_radius):
    """PCL Fast Global Registration (both clouds need normals)."""
    result = get_backend().pcl_fast_global_registration(
        input_file, reference_file, output_file,
        feature_radius=feature_radius)
    get_session().snapshot(f"pcl-fast-global-registration {input_file}")
    output(result)


@process_group.command("pcl-extract-sift")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--mode", type=click.Choice(["RGB", "SF"]), required=True,
              help="SIFT mode: RGB or scalar field")
@click.option("--octaves", type=int, required=True, help="Number of octaves")
@click.option("--min-scale", type=float, required=True, help="Minimum scale")
@click.option("--scales-per-octave", type=int, required=True,
              help="Number of scales per octave")
@click.option("--field", type=str, default=None, help="SF name (required for SF mode)")
@click.option("--min-contrast", type=float, default=None, help="Min contrast threshold")
@handle_error
def process_pcl_sift(input_file, output_file, mode, octaves, min_scale,
                     scales_per_octave, field, min_contrast):
    """PCL SIFT keypoint extraction."""
    result = get_backend().pcl_extract_sift(
        input_file, output_file, mode=mode, octaves=octaves,
        min_scale=min_scale, scales_per_octave=scales_per_octave,
        field=field, min_contrast=min_contrast)
    get_session().snapshot(f"pcl-extract-sift {input_file}")
    output(result)


@process_group.command("pcl-projection-filter")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--a", "plane_a", type=float, default=0.0, help="Plane coefficient A")
@click.option("--b", "plane_b", type=float, default=0.0, help="Plane coefficient B")
@click.option("--c", "plane_c", type=float, default=1.0, help="Plane coefficient C")
@click.option("--d", "plane_d", type=float, default=0.0, help="Plane coefficient D")
@handle_error
def process_pcl_proj(input_file, output_file, plane_a, plane_b, plane_c, plane_d):
    """PCL project points onto plane Ax+By+Cz+D=0."""
    result = get_backend().pcl_projection_filter(
        input_file, output_file, a=plane_a, b=plane_b, c=plane_c, d=plane_d)
    get_session().snapshot(f"pcl-projection-filter {input_file}")
    output(result)


@process_group.command("pcl-general-filters")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--mode", type=click.Choice(["PASS", "VOXEL"]), required=True,
              help="Filter mode: PASS (passthrough) or VOXEL (voxel grid)")
@click.option("--field", type=str, default="z", help="PassThrough field name")
@click.option("--min-val", type=float, default=0.1, help="PassThrough min value")
@click.option("--max-val", type=float, default=1.1, help="PassThrough max value")
@click.option("--leaf", type=float, default=None, help="VoxelGrid uniform leaf size")
@click.option("--leaf-x", type=float, default=None, help="VoxelGrid leaf X")
@click.option("--leaf-y", type=float, default=None, help="VoxelGrid leaf Y")
@click.option("--leaf-z", type=float, default=None, help="VoxelGrid leaf Z")
@handle_error
def process_pcl_genfilt(input_file, output_file, mode, field, min_val, max_val,
                        leaf, leaf_x, leaf_y, leaf_z):
    """PCL general filters: PassThrough or VoxelGrid."""
    result = get_backend().pcl_general_filters(
        input_file, output_file, mode=mode, field=field,
        min_val=min_val, max_val=max_val,
        leaf=leaf, leaf_x=leaf_x, leaf_y=leaf_y, leaf_z=leaf_z)
    get_session().snapshot(f"pcl-general-filters {input_file}")
    output(result)


@process_group.command("pcl-template-alignment")
@click.argument("target_file", type=click.Path(exists=True))
@click.argument("template_files", nargs=-1, type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--normal-radius", type=float, default=0.02, help="Normal estimation radius")
@click.option("--feature-radius", type=float, default=0.02, help="FPFH feature radius")
@click.option("--max-iterations", type=int, default=500, help="SAC-IA max iterations")
@click.option("--min-sample-dist", type=float, default=0.05, help="Min sample distance")
@click.option("--max-corr-dist", type=float, default=0.01, help="Max correspondence distance")
@click.option("--voxel-leaf", type=float, default=None, help="Voxel grid leaf size")
@handle_error
def process_pcl_template_align(target_file, template_files, output_file,
                               normal_radius, feature_radius, max_iterations,
                               min_sample_dist, max_corr_dist, voxel_leaf):
    """PCL template alignment (SAC-IA with FPFH features)."""
    result = get_backend().pcl_template_alignment(
        target_file, list(template_files), output_file,
        normal_radius=normal_radius, feature_radius=feature_radius,
        max_iterations=max_iterations, min_sample_dist=min_sample_dist,
        max_corr_dist=max_corr_dist, voxel_leaf=voxel_leaf)
    get_session().snapshot(f"pcl-template-alignment {target_file}")
    output(result)


@process_group.command("pcl-correspondence-matching")
@click.argument("scene_file", type=click.Path(exists=True))
@click.argument("model_files", nargs=-1, type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--model-radius", type=float, default=0.02, help="Model uniform sampling radius")
@click.option("--scene-radius", type=float, default=0.03, help="Scene uniform sampling radius")
@click.option("--shot-radius", type=float, default=0.03, help="SHOT descriptor radius")
@click.option("--normal-k", type=float, default=10.0, help="Normal K-search")
@click.option("--gc/--hough", "gc_mode", default=True, help="GC or Hough3D grouping")
@click.option("--gc-resolution", type=float, default=0.01, help="GC consensus resolution")
@click.option("--gc-min-cluster", type=float, default=20.0, help="GC min cluster size")
@click.option("--hough-bin", type=float, default=0.01, help="Hough bin size")
@click.option("--hough-threshold", type=float, default=5.0, help="Hough threshold")
@click.option("--hough-lrf", type=float, default=0.015, help="Hough LRF radius")
@click.option("--voxel-leaf", type=float, default=None, help="Voxel grid leaf size")
@handle_error
def process_pcl_corr_match(scene_file, model_files, output_file,
                           model_radius, scene_radius, shot_radius, normal_k,
                           gc_mode, gc_resolution, gc_min_cluster,
                           hough_bin, hough_threshold, hough_lrf, voxel_leaf):
    """PCL correspondence matching (GC or Hough3D grouping)."""
    result = get_backend().pcl_correspondence_matching(
        scene_file, list(model_files), output_file,
        model_radius=model_radius, scene_radius=scene_radius,
        shot_radius=shot_radius, normal_k=normal_k,
        gc_mode=gc_mode, gc_resolution=gc_resolution,
        gc_min_cluster=gc_min_cluster, hough_bin=hough_bin,
        hough_threshold=hough_threshold, hough_lrf=hough_lrf,
        voxel_leaf=voxel_leaf)
    get_session().snapshot(f"pcl-correspondence-matching {scene_file}")
    output(result)


@process_group.command("poisson-recon")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--depth", type=int, default=8, help="Octree depth")
@click.option("--samples-per-node", type=float, default=1.5)
@click.option("--point-weight", type=float, default=2.0)
@click.option("--boundary", type=click.Choice(["FREE", "DIRICHLET", "NEUMANN"]),
              default="NEUMANN")
@click.option("--with-colors", is_flag=True, help="Preserve colors")
@click.option("--density", is_flag=True, help="Compute density scalar field")
@handle_error
def process_poisson_recon(input_file, output_file, depth, samples_per_node,
                          point_weight, boundary, with_colors, density):
    """Poisson surface reconstruction (requires normals)."""
    result = get_backend().poisson_recon(
        input_file, output_file, depth=depth,
        samples_per_node=samples_per_node, point_weight=point_weight,
        boundary=boundary, with_colors=with_colors, density=density)
    get_session().snapshot(f"poisson-recon {input_file}")
    output(result)


@process_group.command("cork-boolean")
@click.argument("mesh1_file", type=click.Path(exists=True))
@click.argument("mesh2_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--operation", type=click.Choice(["UNION", "INTERSECT", "DIFF", "SYM_DIFF"]),
              default="UNION")
@click.option("--swap", is_flag=True, help="Swap mesh A/B order")
@handle_error
def process_cork_boolean(mesh1_file, mesh2_file, output_file, operation, swap):
    """Mesh boolean (CSG) operation using Cork library."""
    result = get_backend().cork_boolean(mesh1_file, mesh2_file, output_file,
                                        operation=operation, swap=swap)
    get_session().snapshot(f"cork-boolean {mesh1_file} ∩ {mesh2_file}")
    output(result)


@process_group.command("voxfall")
@click.argument("mesh1_file", type=click.Path(exists=True))
@click.argument("mesh2_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--voxel-size", type=float, default=0.1)
@click.option("--azimuth", type=float, default=0.0, help="Slope azimuth in degrees")
@click.option("--export-meshes", is_flag=True, help="Export per-cluster voxel meshes")
@click.option("--loss-gain", is_flag=True, help="Compute loss/gain classification")
@handle_error
def process_voxfall(mesh1_file, mesh2_file, output_file, voxel_size, azimuth, export_meshes, loss_gain):
    """VoxFall voxel-based change detection between two meshes."""
    result = get_backend().voxfall(mesh1_file, mesh2_file, output_file,
                                   voxel_size=voxel_size, azimuth=azimuth,
                                   export_meshes=export_meshes, loss_gain=loss_gain)
    get_session().snapshot(f"voxfall {mesh1_file} ↔ {mesh2_file}")
    output(result)


# ── Plugin-specific commands (Standard) ──

@process_group.command("3dmasc")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--classifier", type=click.Path(exists=True), required=True,
              help="3DMASC classifier file (.txt)")
@click.option("--cloud-roles", type=str, required=True,
              help="Cloud role assignment (e.g. 'PC1=1 PC2=2')")
@click.option("--keep-attributes", is_flag=True, help="Keep computed attributes")
@click.option("--only-features", is_flag=True, help="Only compute features, skip classification")
@click.option("--skip-features", type=click.Path(), default=None,
              help="Skip feature computation, load from file")
@handle_error
def process_3dmasc(input_file, output_file, classifier, cloud_roles,
                   keep_attributes, only_features, skip_features):
    """3DMASC point cloud classification."""
    result = get_backend().classify_3dmasc(
        input_file, output_file, classifier_file=classifier,
        cloud_roles=cloud_roles, keep_attributes=keep_attributes,
        only_features=only_features, skip_features=skip_features)
    get_session().snapshot(f"3dmasc {input_file}")
    output(result)


@process_group.command("animation")
@click.option("--fps", type=int, default=30, help="Frames per second")
@click.option("--total-frames", type=int, default=0, help="Total number of frames")
@click.option("--super-resolution", type=int, default=1, help="Super resolution factor")
@click.option("--output", "-o", "output_file", type=click.Path(), help="Output video file path")
@handle_error
def process_animation(fps, total_frames, super_resolution, output_file):
    """Configure animation export settings (GUI mode recommended)."""
    result = get_backend().animation(
        fps=fps, total_frames=total_frames,
        super_resolution=super_resolution, output_file=output_file)
    get_session().snapshot("animation config")
    output(result)


@process_group.command("cloud-layers")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", type=int, default=-1, help="Scalar field index (-1 = current)")
@click.option("--config", type=click.Path(exists=True), help="Layer configuration file")
@click.option("--apply", is_flag=True, help="Apply classification")
@handle_error
def process_cloud_layers(input_file, output_file, sf_index, config, apply):
    """Apply ASPRS cloud layer classification."""
    result = get_backend().cloud_layers(
        input_file, output_file, sf_index=sf_index,
        config_file=config, apply=apply)
    get_session().snapshot(f"cloud-layers {input_file}")
    output(result)


@process_group.command("color-seg-rgb")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--r-min", type=int, default=0, help="Red minimum (0-255)")
@click.option("--r-max", type=int, default=255, help="Red maximum (0-255)")
@click.option("--g-min", type=int, default=0, help="Green minimum (0-255)")
@click.option("--g-max", type=int, default=255, help="Green maximum (0-255)")
@click.option("--b-min", type=int, default=0, help="Blue minimum (0-255)")
@click.option("--b-max", type=int, default=255, help="Blue maximum (0-255)")
@handle_error
def process_color_seg_rgb(input_file, output_file, r_min, r_max, g_min, g_max, b_min, b_max):
    """Filter point cloud by RGB color range."""
    result = get_backend().color_seg_rgb(
        input_file, output_file, r_min=r_min, r_max=r_max,
        g_min=g_min, g_max=g_max, b_min=b_min, b_max=b_max)
    get_session().snapshot(f"color-seg-rgb {input_file}")
    output(result)


@process_group.command("color-seg-hsv")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--h-min", type=float, default=0, help="Hue minimum (0-360)")
@click.option("--h-max", type=float, default=360, help="Hue maximum (0-360)")
@click.option("--s-min", type=float, default=0, help="Saturation minimum (0-100)")
@click.option("--s-max", type=float, default=100, help="Saturation maximum (0-100)")
@click.option("--v-min", type=float, default=0, help="Value minimum (0-100)")
@click.option("--v-max", type=float, default=100, help="Value maximum (0-100)")
@handle_error
def process_color_seg_hsv(input_file, output_file, h_min, h_max, s_min, s_max, v_min, v_max):
    """Filter point cloud by HSV color range."""
    result = get_backend().color_seg_hsv(
        input_file, output_file, h_min=h_min, h_max=h_max,
        s_min=s_min, s_max=s_max, v_min=v_min, v_max=v_max)
    get_session().snapshot(f"color-seg-hsv {input_file}")
    output(result)


@process_group.command("color-seg-scalar")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--scalar-min", type=float, default=None, help="Scalar minimum")
@click.option("--scalar-max", type=float, default=None, help="Scalar maximum")
@handle_error
def process_color_seg_scalar(input_file, output_file, scalar_min, scalar_max):
    """Filter point cloud by scalar field value range."""
    result = get_backend().color_seg_scalar(
        input_file, output_file, scalar_min=scalar_min, scalar_max=scalar_max)
    get_session().snapshot(f"color-seg-scalar {input_file}")
    output(result)


@process_group.command("g3point")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--max-radius", type=float, default=0, help="Maximum grain radius")
@click.option("--min-radius", type=float, default=0, help="Minimum grain radius")
@click.option("--n-neighbors", type=int, default=30, help="Number of neighbors")
@click.option("--export-ellipsoids", is_flag=True, help="Export fitted ellipsoids")
@handle_error
def process_g3point(input_file, output_file, max_radius, min_radius,
                    n_neighbors, export_ellipsoids):
    """G3Point grain analysis on point cloud."""
    result = get_backend().g3point(
        input_file, output_file, max_radius=max_radius,
        min_radius=min_radius, n_neighbors=n_neighbors,
        export_ellipsoids=export_ellipsoids)
    get_session().snapshot(f"g3point {input_file}")
    output(result)


# ── IO plugin settings commands ──

@process_group.command("draco-settings")
@click.option("--quantization", type=int, default=11, help="Quantization bits (0-30)")
@click.option("--compression-level", type=int, default=7, help="Compression level (0-10)")
@click.option("--speed", type=int, default=5, help="Encoding speed (0-10)")
@handle_error
def process_draco_settings(quantization, compression_level, speed):
    """Configure Draco encoding settings."""
    result = get_backend().draco_settings(
        quantization=quantization, compression_level=compression_level, speed=speed)
    get_session().snapshot("draco-settings")
    output(result)


@process_group.command("e57-settings")
@click.option("--ignore-intensity", is_flag=True, help="Ignore intensity data")
@click.option("--ignore-color", is_flag=True, help="Ignore color data")
@handle_error
def process_e57_settings(ignore_intensity, ignore_color):
    """Configure E57 import settings."""
    result = get_backend().e57_settings(
        ignore_intensity=ignore_intensity, ignore_color=ignore_color)
    get_session().snapshot("e57-settings")
    output(result)


@process_group.command("las-settings")
@click.option("--extra-fields", is_flag=True, help="Enable extra fields")
@click.option("--tile-size", type=float, default=0, help="Tile size (0=no tiling)")
@click.option("--save-laz", is_flag=True, help="Save as compressed LAZ")
@click.option("--version", "las_version", type=str, default=None, help="LAS version (e.g. 1.4)")
@handle_error
def process_las_settings(extra_fields, tile_size, save_laz, las_version):
    """Configure LAS/LAZ import/export settings."""
    result = get_backend().las_settings(
        extra_fields=extra_fields, tile_size=tile_size,
        save_laz=save_laz, las_version=las_version)
    get_session().snapshot("las-settings")
    output(result)


@process_group.command("csv-matrix-settings")
@click.option("--separator", type=str, default=",", help="Column separator character")
@click.option("--skip-header", is_flag=True, help="Skip header row")
@click.option("--invert-rows", is_flag=True, help="Invert row order")
@handle_error
def process_csv_matrix_settings(separator, skip_header, invert_rows):
    """Configure CSV matrix import settings."""
    result = get_backend().csv_matrix_settings(
        separator=separator, skip_header=skip_header, invert_rows=invert_rows)
    get_session().snapshot("csv-matrix-settings")
    output(result)


@process_group.command("photoscan-settings")
@click.option("--load-keypoints", is_flag=True, help="Load keypoints")
@click.option("--load-cameras", is_flag=True, help="Load camera positions")
@handle_error
def process_photoscan_settings(load_keypoints, load_cameras):
    """Configure Photoscan/Metashape import settings."""
    result = get_backend().photoscan_settings(
        load_keypoints=load_keypoints, load_cameras=load_cameras)
    get_session().snapshot("photoscan-settings")
    output(result)


@process_group.command("mesh-io-settings")
@click.option("--scale", type=float, default=1.0, help="Scale factor")
@click.option("--up-axis", type=click.Choice(["X", "Y", "Z"]), default="Y", help="Up axis")
@click.option("--merge-nodes", is_flag=True, help="Merge scene nodes")
@handle_error
def process_mesh_io_settings(scale, up_axis, merge_nodes):
    """Configure mesh IO settings (Assimp-based formats)."""
    result = get_backend().mesh_io_settings(
        scale=scale, up_axis=up_axis, merge_nodes=merge_nodes)
    get_session().snapshot("mesh-io-settings")
    output(result)


@process_group.command("core-io-settings")
@click.option("--format", "io_format", type=str, default=None, help="Default IO format")
@click.option("--precision", type=int, default=-1, help="Output precision")
@handle_error
def process_core_io_settings(io_format, precision):
    """Configure core IO settings."""
    result = get_backend().core_io_settings(format=io_format, precision=precision)
    get_session().snapshot("core-io-settings")
    output(result)


@process_group.command("python-script")
@click.argument("script_file", type=click.Path(exists=True))
@click.argument("script_args", nargs=-1)
@handle_error
def process_python_script(script_file, script_args):
    """Run a Python script in ACloudViewer's embedded Python runtime."""
    result = get_backend().python_script(script_file, list(script_args) if script_args else None)
    output(result)


@process_group.command("mplane")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--nx", type=float, default=0, help="Plane normal X component")
@click.option("--ny", type=float, default=0, help="Plane normal Y component")
@click.option("--nz", type=float, default=1, help="Plane normal Z component")
@click.option("--d", type=float, default=0, help="Plane distance from origin")
@handle_error
def process_mplane(input_file, output_file, nx, ny, nz, d):
    """Compute plane-to-cloud distance (qMPlane plugin)."""
    result = get_backend().mplane(input_file, output_file, nx=nx, ny=ny, nz=nz, d=d)
    output(result)


@process_group.command("auto-seg")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--mortar-maps", is_flag=True, help="Generate mortar maps")
@click.option("--contours", is_flag=True, help="Generate contours")
@click.option("--profile", "profile_file", type=click.Path(exists=True), help="Profile file")
@handle_error
def process_auto_seg(input_file, output_file, mortar_maps, contours, profile_file):
    """Automatic masonry segmentation (qAutoSeg)."""
    result = get_backend().auto_seg(input_file, output_file,
                                    mortar_maps=mortar_maps, contours=contours,
                                    profile_file=profile_file)
    output(result)


@process_group.command("manual-seg")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--mortar-maps", is_flag=True, help="Generate mortar maps")
@click.option("--contours", is_flag=True, help="Generate contours")
@click.option("--profile", "profile_file", type=click.Path(exists=True), help="Profile file")
@handle_error
def process_manual_seg(input_file, output_file, mortar_maps, contours, profile_file):
    """Manual masonry segmentation (qManualSeg)."""
    result = get_backend().manual_seg(input_file, output_file,
                                      mortar_maps=mortar_maps, contours=contours,
                                      profile_file=profile_file)
    output(result)


@process_group.command("compass-export")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--format", "fmt", type=click.Choice(["csv", "xml"]), default="csv",
              help="Export format")
@handle_error
def process_compass_export(input_file, output_file, fmt):
    """Export Compass measurements to CSV or XML."""
    result = get_backend().compass_export(input_file, output_file, fmt=fmt)
    output(result)


@process_group.command("compass-import-fol")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--dip-sf", default="Dip", help="Scalar field name for dip")
@click.option("--dipdir-sf", default="DipDir", help="Scalar field name for dip direction")
@click.option("--plane-size", type=float, default=2.0, help="Foliation plane size")
@handle_error
def process_compass_import_fol(input_file, output_file, dip_sf, dipdir_sf, plane_size):
    """Import foliations from scalar fields (qCompass)."""
    result = get_backend().compass_import_fol(input_file, output_file,
                                              dip_sf=dip_sf, dipdir_sf=dipdir_sf,
                                              plane_size=plane_size)
    output(result)


@process_group.command("compass-import-lin")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--trend-sf", default="Trend", help="Scalar field name for trend")
@click.option("--plunge-sf", default="Plunge", help="Scalar field name for plunge")
@click.option("--length", type=float, default=2.0, help="Lineation display length")
@handle_error
def process_compass_import_lin(input_file, output_file, trend_sf, plunge_sf, length):
    """Import lineations from scalar fields (qCompass)."""
    result = get_backend().compass_import_lin(input_file, output_file,
                                              trend_sf=trend_sf, plunge_sf=plunge_sf,
                                              length=length)
    output(result)


@process_group.command("compass-refit")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_compass_refit(input_file, output_file):
    """Refit Compass trace planes."""
    result = get_backend().compass_refit(input_file, output_file)
    output(result)


@process_group.command("compass-p21")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--radius", type=float, default=10.0, help="Search radius")
@click.option("--subsample", type=int, default=25, help="Subsample rate")
@handle_error
def process_compass_p21(input_file, output_file, radius, subsample):
    """Estimate P21 fracture intensity (qCompass)."""
    result = get_backend().compass_p21(input_file, output_file,
                                       radius=radius, subsample=subsample)
    output(result)


@process_group.command("sra")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--profile", "profile_path", type=click.Path(exists=True), required=True,
              help="Revolution profile file")
@click.option("--axis", type=click.Choice(["X", "Y", "Z"]), default="Z",
              help="Revolution axis")
@handle_error
def process_sra(input_file, output_file, profile_path, axis):
    """Compute SRA radial distance from surface of revolution."""
    result = get_backend().sra(input_file, output_file,
                               profile_path=profile_path, axis=axis)
    output(result)


@process_group.command("treeiso")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--lambda1", type=float, default=1.0, help="Initial seg regularization strength")
@click.option("--k1", type=int, default=5, help="Initial seg min neighbors")
@click.option("--decimate-res1", type=float, default=0.05, help="Initial seg decimation resolution")
@click.option("--lambda2", type=int, default=20, help="Intermediate seg regularization strength")
@click.option("--k2", type=int, default=20, help="Intermediate seg min neighbors")
@click.option("--max-gap", type=float, default=2.0, help="Max gap between segments")
@click.option("--decimate-res2", type=float, default=0.1, help="Intermediate seg decimation resolution")
@click.option("--rho", type=float, default=0.5, help="Relative height-to-length ratio")
@click.option("--vertical-weight", type=float, default=0.5, help="Vertical overlap weight")
@handle_error
def process_treeiso(input_file, output_file, lambda1, k1, decimate_res1,
                    lambda2, k2, max_gap, decimate_res2, rho, vertical_weight):
    """Individual tree segmentation (qTreeIso)."""
    result = get_backend().tree_iso(
        input_file, output_file,
        lambda1=lambda1, k1=k1, decimate_res1=decimate_res1,
        lambda2=lambda2, k2=k2, max_gap=max_gap, decimate_res2=decimate_res2,
        rho=rho, vertical_weight=vertical_weight)
    output(result)


@process_group.command("fbx-settings")
@click.option("--export-format", default="FBX", help="FBX export format string")
@handle_error
def process_fbx_settings(export_format):
    """Configure FBX IO export format."""
    result = get_backend().fbx_settings(export_format=export_format)
    output(result)


@process_group.command("lasfwf-load")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--global-shift", default="AUTO",
              help="Global shift mode: AUTO, FIRST, NONE, or 'X Y Z'")
@handle_error
def process_lasfwf_load(input_file, output_file, global_shift):
    """Load a Full Waveform LAS file (qLASFWFIO)."""
    result = get_backend().lasfwf_load(input_file, output_file, global_shift=global_shift)
    output(result)


@process_group.command("lasfwf-save")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--compressed", is_flag=True, help="Save as compressed LAZ")
@click.option("--all-at-once", is_flag=True, help="Save all clouds in one file")
@handle_error
def process_lasfwf_save(input_file, output_file, compressed, all_at_once):
    """Save clouds as Full Waveform LAS (qLASFWFIO)."""
    result = get_backend().lasfwf_save(input_file, output_file,
                                       compressed=compressed, all_at_once=all_at_once)
    output(result)


@process_group.command("bundler-import")
@click.argument("bundler_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--alt-keypoints", default="", help="Alternative keypoints file")
@click.option("--scale-factor", type=float, default=1.0, help="Scale factor")
@click.option("--undistort", is_flag=True, help="Undistort images")
@click.option("--color-dtm-vertices", type=int, default=0,
              help="Generate colored DTM with N vertices (0=disabled)")
@handle_error
def process_bundler_import(bundler_file, output_file, alt_keypoints,
                           scale_factor, undistort, color_dtm_vertices):
    """Import a Bundler reconstruction file (qAdditionalIO)."""
    result = get_backend().bundler_import(
        bundler_file, output_file,
        alt_keypoints=alt_keypoints, scale_factor=scale_factor,
        undistort=undistort, color_dtm_vertices=color_dtm_vertices)
    output(result)


# ── Scalar field operations ──

@process_group.command("set-active-sf")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", type=str, default="0", help="Scalar field index or name")
@handle_error
def process_set_active_sf(input_file, output_file, sf_index):
    """Set the active scalar field."""
    try:
        sf_idx = int(sf_index)
    except ValueError:
        sf_idx = sf_index
    result = get_backend().set_active_sf(input_file, output_file, sf_index=sf_idx)
    output(result)


@process_group.command("remove-all-sfs")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_remove_all_sfs(input_file, output_file):
    """Remove all scalar fields."""
    result = get_backend().remove_all_sfs(input_file, output_file)
    output(result)


@process_group.command("remove-sf")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", type=int, default=0)
@handle_error
def process_remove_sf(input_file, output_file, sf_index):
    """Remove a specific scalar field by index."""
    result = get_backend().remove_sf(input_file, output_file, sf_index=sf_index)
    output(result)


@process_group.command("rename-sf")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", type=str, default="0")
@click.option("--new-name", required=True)
@handle_error
def process_rename_sf(input_file, output_file, sf_index, new_name):
    """Rename a scalar field."""
    try:
        sf_idx = int(sf_index)
    except ValueError:
        sf_idx = sf_index
    result = get_backend().rename_sf(input_file, output_file,
                                     sf_index=sf_idx, new_name=new_name)
    output(result)


@process_group.command("sf-arithmetic")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", type=str, default="0")
@click.option("--operation", type=str, default="SQRT",
              help="SQRT, ABS, INV, EXP, LOG, LOG10, etc.")
@handle_error
def process_sf_arithmetic(input_file, output_file, sf_index, operation):
    """Apply a unary arithmetic operation to a scalar field."""
    try:
        sf_idx = int(sf_index)
    except ValueError:
        sf_idx = sf_index
    result = get_backend().sf_arithmetic(input_file, output_file,
                                         sf_index=sf_idx, operation=operation)
    output(result)


@process_group.command("sf-op")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", type=str, default="0")
@click.option("--operation", type=click.Choice(["ADD", "SUB", "MULTIPLY", "DIVIDE"]),
              default="ADD")
@click.option("--value", type=float, required=True)
@handle_error
def process_sf_op(input_file, output_file, sf_index, operation, value):
    """Apply an arithmetic operation with a scalar value to a SF."""
    try:
        sf_idx = int(sf_index)
    except ValueError:
        sf_idx = sf_index
    result = get_backend().sf_operation(input_file, output_file,
                                        sf_index=sf_idx, operation=operation,
                                        value=value)
    output(result)


@process_group.command("coord-to-sf")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--dimension", type=click.Choice(["X", "Y", "Z"]), default="Z")
@handle_error
def process_coord_to_sf(input_file, output_file, dimension):
    """Export a coordinate dimension as a scalar field."""
    result = get_backend().coord_to_sf(input_file, output_file, dimension=dimension)
    output(result)


@process_group.command("sf-gradient")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--euclidean", is_flag=True, help="Use Euclidean gradient")
@handle_error
def process_sf_gradient(input_file, output_file, euclidean):
    """Compute scalar field gradient."""
    result = get_backend().sf_gradient(input_file, output_file, euclidean=euclidean)
    output(result)


@process_group.command("filter-sf")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--min", "min_val", type=str, default="MIN")
@click.option("--max", "max_val", type=str, default="MAX")
@handle_error
def process_filter_sf(input_file, output_file, min_val, max_val):
    """Filter points by active scalar field value range."""
    result = get_backend().filter_sf(input_file, output_file,
                                     min_val=min_val, max_val=max_val)
    output(result)


@process_group.command("sf-color-scale")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--scale-file", type=click.Path(exists=True), required=True)
@handle_error
def process_sf_color_scale(input_file, output_file, scale_file):
    """Apply a color scale file to the active scalar field."""
    result = get_backend().sf_color_scale(input_file, output_file,
                                          scale_file=scale_file)
    output(result)


@process_group.command("sf-to-rgb")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_sf_to_rgb(input_file, output_file):
    """Convert the active scalar field to RGB colors."""
    result = get_backend().sf_convert_to_rgb(input_file, output_file)
    output(result)


# ── Advanced normals ──

@process_group.command("octree-normals")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--radius", type=str, default="AUTO", help="Radius or AUTO")
@click.option("--orient", type=str, default="", help="Normal orientation mode")
@click.option("--model", type=click.Choice(["", "LS", "TRI", "QUADRIC"]), default="")
@handle_error
def process_octree_normals(input_file, output_file, radius, orient, model):
    """Compute normals using octree method."""
    try:
        r = float(radius)
    except ValueError:
        r = radius
    result = get_backend().octree_normals(input_file, output_file,
                                          radius=r, orient=orient, model=model)
    output(result)


@process_group.command("orient-normals")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--knn", type=int, default=6)
@handle_error
def process_orient_normals(input_file, output_file, knn):
    """Orient normals via Minimum Spanning Tree."""
    result = get_backend().orient_normals_mst(input_file, output_file, knn=knn)
    output(result)


@process_group.command("invert-normals")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_invert_normals(input_file, output_file):
    """Invert point cloud normals."""
    result = get_backend().invert_normals(input_file, output_file)
    output(result)


@process_group.command("clear-normals")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_clear_normals(input_file, output_file):
    """Remove all normals from a point cloud."""
    result = get_backend().clear_normals(input_file, output_file)
    output(result)


@process_group.command("normals-to-dip")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_normals_to_dip(input_file, output_file):
    """Convert normals to dip/dip-direction scalar fields."""
    result = get_backend().normals_to_dip(input_file, output_file)
    output(result)


@process_group.command("normals-to-sfs")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_normals_to_sfs(input_file, output_file):
    """Convert normals to Nx/Ny/Nz scalar fields."""
    result = get_backend().normals_to_sfs(input_file, output_file)
    output(result)


# ── Geometry / analysis ──

@process_group.command("extract-cc")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--octree-level", type=int, default=8)
@click.option("--min-points", type=int, default=100)
@handle_error
def process_extract_cc(input_file, output_file, octree_level, min_points):
    """Extract connected components."""
    result = get_backend().extract_connected_components(
        input_file, output_file, octree_level=octree_level, min_points=min_points)
    output(result)


@process_group.command("approx-density")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--type", "density_type", type=str, default="",
              help="Density type filter")
@handle_error
def process_approx_density(input_file, output_file, density_type):
    """Compute approximate point density."""
    result = get_backend().approx_density(input_file, output_file,
                                          density_type=density_type)
    output(result)


@process_group.command("feature")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--type", "feature_type", type=click.Choice([
    "SUM_OF_EIGENVALUES", "OMNIVARIANCE", "EIGENTROPY", "ANISOTROPY",
    "PLANARITY", "LINEARITY", "PCA1", "PCA2", "SURFACE_VARIATION",
    "SPHERICITY", "VERTICALITY", "EIGENVALUE1", "EIGENVALUE2", "EIGENVALUE3",
]), default="SURFACE_VARIATION")
@click.option("--kernel-size", type=float, default=0.1)
@handle_error
def process_feature(input_file, output_file, feature_type, kernel_size):
    """Compute a geometric feature as a scalar field."""
    result = get_backend().feature(input_file, output_file,
                                   feature_type=feature_type,
                                   kernel_size=kernel_size)
    output(result)


@process_group.command("moment")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--kernel-size", type=float, default=0.1)
@handle_error
def process_moment(input_file, output_file, kernel_size):
    """Compute 1st order moment."""
    result = get_backend().moment(input_file, output_file,
                                  kernel_size=kernel_size)
    output(result)


@process_group.command("best-fit-plane")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--make-horiz", is_flag=True)
@click.option("--keep-loaded", is_flag=True)
@handle_error
def process_best_fit_plane(input_file, output_file, make_horiz, keep_loaded):
    """Compute best fit plane for a point cloud."""
    result = get_backend().best_fit_plane(input_file, output_file,
                                          make_horiz=make_horiz,
                                          keep_loaded=keep_loaded)
    output(result)


@process_group.command("mesh-volume")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output-file", type=click.Path(), default="",
              help="File to write volume result")
@handle_error
def process_mesh_volume(input_file, output_file):
    """Compute mesh enclosed volume."""
    result = get_backend().mesh_volume(input_file, output_file=output_file)
    output(result)


@process_group.command("extract-vertices")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_extract_vertices(input_file, output_file):
    """Extract mesh vertices as a point cloud."""
    result = get_backend().extract_vertices(input_file, output_file)
    output(result)


@process_group.command("flip-triangles")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_flip_triangles(input_file, output_file):
    """Flip mesh triangle normals."""
    result = get_backend().flip_triangles(input_file, output_file)
    output(result)


# ── Merge ──

@process_group.command("merge-clouds")
@click.argument("input_files", nargs=-1, type=click.Path(exists=True), required=True)
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_merge_clouds(input_files, output_file):
    """Merge multiple point clouds into one."""
    result = get_backend().merge_clouds(list(input_files), output_file)
    output(result)


@process_group.command("merge-meshes")
@click.argument("input_files", nargs=-1, type=click.Path(exists=True), required=True)
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_merge_meshes(input_files, output_file):
    """Merge multiple meshes into one."""
    result = get_backend().merge_meshes(list(input_files), output_file)
    output(result)


# ── Cleanup ──

@process_group.command("remove-rgb")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_remove_rgb(input_file, output_file):
    """Remove RGB colors from a point cloud."""
    result = get_backend().remove_rgb(input_file, output_file)
    output(result)


@process_group.command("remove-scan-grids")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_remove_scan_grids(input_file, output_file):
    """Remove scan grid info from a point cloud."""
    result = get_backend().remove_scan_grids(input_file, output_file)
    output(result)


@process_group.command("match-centers")
@click.argument("input_files", nargs=-1, type=click.Path(exists=True), required=True)
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_match_centers(input_files, output_file):
    """Match bounding-box centers of multiple entities."""
    result = get_backend().match_centers(list(input_files), output_file)
    output(result)


@process_group.command("drop-global-shift")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_drop_global_shift(input_file, output_file):
    """Remove the global coordinate shift from a cloud."""
    result = get_backend().drop_global_shift(input_file, output_file)
    output(result)


@process_group.command("closest-point-set")
@click.argument("input_files", nargs=-1, type=click.Path(exists=True), required=True)
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def process_closest_point_set(input_files, output_file):
    """Compute closest point set between two clouds."""
    result = get_backend().closest_point_set(list(input_files), output_file)
    output(result)


# ── Rasterize / Volume ──

@process_group.command("rasterize")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--grid-step", type=float, default=1.0)
@click.option("--vert-dir", type=int, default=2, help="0=X, 1=Y, 2=Z")
@click.option("--output-cloud", is_flag=True, default=True)
@click.option("--output-mesh", is_flag=True)
@click.option("--proj", type=click.Choice(["MIN", "MAX", "AVG"]), default="AVG")
@click.option("--empty-fill", type=click.Choice(["MIN_H", "MAX_H", "CUSTOM_H", "INTERP"]),
              default="MIN_H")
@handle_error
def process_rasterize(input_file, output_file, grid_step, vert_dir,
                      output_cloud, output_mesh, proj, empty_fill):
    """2.5D rasterization of a point cloud."""
    result = get_backend().rasterize(
        input_file, output_file, grid_step=grid_step, vert_dir=vert_dir,
        output_cloud=output_cloud, output_mesh=output_mesh,
        proj=proj, empty_fill=empty_fill)
    output(result)


@process_group.command("stat-test")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--distribution", type=click.Choice(["GAUSS", "WEIBULL"]), default="GAUSS")
@click.option("--p-value", type=float, default=0.0001)
@click.option("--knn", type=int, default=16)
@handle_error
def process_stat_test(input_file, output_file, distribution, p_value, knn):
    """Statistical outlier test."""
    result = get_backend().stat_test(
        input_file, output_file, distribution=distribution,
        p_value=p_value, knn=knn)
    output(result)


@process_group.command("cross-section")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--polyline", "polyline_file", type=click.Path(exists=True), default="",
              help="Polyline file defining the cross-section path")
@handle_error
def process_cross_section(input_file, output_file, polyline_file):
    """Extract cross-section from point cloud or mesh."""
    result = get_backend().cross_section(input_file, output_file,
                                         polyline_file=polyline_file)
    output(result)


@process_group.command("volume-25d")
@click.argument("input_files", nargs=-1, type=click.Path(exists=True), required=True)
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--grid-step", type=float, default=1.0)
@click.option("--vert-dir", type=int, default=2, help="0=X, 1=Y, 2=Z")
@click.option("--const-height", type=float, default=None,
              help="Constant height for ground (if only one cloud)")
@handle_error
def process_volume_25d(input_files, output_file, grid_step, vert_dir, const_height):
    """[Headless] Compute 2.5D volume between two clouds."""
    result = get_backend().volume_25d(
        list(input_files), output_file,
        grid_step=grid_step, vert_dir=vert_dir, const_height=const_height)
    output(result)


@process_group.command("crop-2d")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--dim", "orthogonal_dim", type=click.Choice(["X", "Y", "Z"]), default="Z",
              help="Dimension orthogonal to the cropping plane")
@click.option("--polygon", type=str, default="",
              help="Polygon vertices as 'x1,y1;x2,y2;...' (semicolon-separated)")
@handle_error
def process_crop_2d(input_file, output_file, orthogonal_dim, polygon):
    """[Headless] Crop by 2D polygon."""
    pts = []
    if polygon:
        for pair in polygon.split(";"):
            x, y = pair.split(",")
            pts.append((float(x.strip()), float(y.strip())))
    result = get_backend().crop_2d(
        input_file, output_file,
        orthogonal_dim=orthogonal_dim, polygon=pts)
    output(result)


# ── Reconstruct (headless, uses Colmap binary) ──

@cli.group("reconstruct")
def reconstruct_group():
    """[Headless] 3D reconstruction (Colmap SfM/MVS pipeline)."""
    pass


@reconstruct_group.command("mesh")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--max-edge-length", type=float, default=0.0)
@handle_error
def reconstruct_mesh(input_file, output_file, max_edge_length):
    """Reconstruct mesh from point cloud (Delaunay via ACloudViewer)."""
    result = get_backend().delaunay(input_file, output_file,
                                    max_edge_length=max_edge_length)
    get_session().snapshot(f"reconstruct mesh {input_file}")
    output(result)


def _get_colmap():
    from cli_anything.acloudviewer.utils.colmap_backend import ColmapBackend
    return ColmapBackend()


@reconstruct_group.command("auto")
@click.argument("image_path", type=click.Path(exists=True))
@click.option("--workspace", "-w", "workspace_path", type=click.Path(), required=True)
@click.option("--quality", type=click.Choice(["low", "medium", "high", "extreme"],
              case_sensitive=False), default="high")
@click.option("--data-type", type=click.Choice(["individual", "video", "internet"],
              case_sensitive=False), default="individual")
@click.option("--mesher", type=click.Choice(["poisson", "delaunay"],
              case_sensitive=False), default="poisson")
@click.option("--mapper", type=click.Choice(["incremental", "hierarchical", "global"],
              case_sensitive=False), default="incremental",
              help="Sparse mapper (non-incremental selects the COLMAP sparse mode)")
@click.option("--random-seed", type=int,
              help="Seed every stochastic stage of the automatic reconstructor.")
@click.option("--camera-model", default="", help="Camera model (e.g. SIMPLE_RADIAL)")
@click.option("--single-camera", is_flag=True, help="All images from one camera")
@click.option("--no-sparse", is_flag=True, help="Skip sparse reconstruction")
@click.option("--no-dense", is_flag=True, help="Skip dense reconstruction")
@click.option("--no-gpu", is_flag=True, help="Disable GPU acceleration")
@click.option("--import/--no-import", "import_results", default=None,
              help="Import results into ACloudViewer (default: gui=on, headless=off)")
@handle_error
def reconstruct_auto(image_path, workspace_path, quality, data_type,
                     mesher, mapper, random_seed, camera_model, single_camera,
                     no_sparse, no_dense, no_gpu, import_results):
    """Automatic end-to-end reconstruction from images (Colmap)."""
    result = _get_colmap().automatic_reconstruct(
        workspace_path, image_path,
        quality=quality, data_type=data_type,
        mesher=mesher, camera_model=camera_model,
        single_camera=single_camera,
        sparse=not no_sparse, dense=not no_dense,
        use_gpu=not no_gpu, mapper=mapper, random_seed=random_seed)
    get_session().snapshot("reconstruct auto")

    backend = get_backend()
    if import_results is None:
        import_results = (backend.mode == "gui")

    if import_results:
        imported = []
        # Import cameras + sparse points through the GUI's reconstruction
        # owner (ReconstructionWidget::ImportReconstruction), which builds
        # ccCameraSensor entities from COLMAP's EXIF-corrected sensor W/H
        # without decoding images (lightweight, no ortho-rectification).
        if backend.mode == "gui":
            sparse_dir = Path(workspace_path) / "sparse" / "0"
            if sparse_dir.is_dir():
                try:
                    backend.qt_invoke("ImportReconstruction",
                                      class_contains="ReconstructionWidget",
                                      args=[str(sparse_dir)])
                    imported.append(str(sparse_dir))
                except Exception as e:
                    result["camera_import_error"] = str(e)
        for category in ("textured_mesh", "mesh", "fused_ply"):
            for path in result.get("outputs", {}).get(category, []):
                try:
                    backend.open_file(path, silent=True)
                    imported.append(path)
                except Exception:
                    pass
        result["imported"] = imported

    output(result)


@reconstruct_group.command("extract-features")
@click.argument("image_path", type=click.Path(exists=True))
@click.option("--database", "-d", "database_path", type=click.Path(), required=True)
@click.option("--camera-model", default="SIMPLE_RADIAL")
@click.option("--single-camera", is_flag=True)
@click.option("--no-gpu", is_flag=True)
@click.option("--max-features", type=int, default=8192)
@click.option("--num-threads", type=click.IntRange(min=1),
              help="FeatureExtraction.num_threads; 1 gives run-independent image ids.")
@handle_error
def reconstruct_extract_features(image_path, database_path, camera_model,
                                 single_camera, no_gpu, max_features,
                                 num_threads):
    """Extract features from images (Colmap feature_extractor)."""
    result = _get_colmap().feature_extractor(
        database_path, image_path,
        camera_model=camera_model, single_camera=single_camera,
        use_gpu=not no_gpu, max_num_features=max_features,
        num_threads=num_threads)
    output(result)


@reconstruct_group.command("match")
@click.argument("database_path", type=click.Path(exists=True))
@click.option("--method", type=click.Choice(["exhaustive", "sequential", "vocab_tree", "spatial"]),
              default="exhaustive")
@click.option("--overlap", type=int, default=10, help="Sequence overlap (sequential only)")
@click.option("--vocab-tree", type=click.Path(), default="", help="Vocab tree path (vocab_tree only)")
@click.option("--no-gpu", is_flag=True)
@click.option("--random-seed", type=click.IntRange(min=0),
              help="Pass the same seed to COLMAP as TwoViewGeometry.random_seed.")
@handle_error
def reconstruct_match(database_path, method, overlap, vocab_tree, no_gpu,
                      random_seed):
    """Match features between images (Colmap matcher)."""
    colmap = _get_colmap()
    use_gpu = not no_gpu
    if method == "exhaustive":
        result = colmap.exhaustive_matcher(database_path, use_gpu=use_gpu,
                                           random_seed=random_seed)
    elif method == "sequential":
        result = colmap.sequential_matcher(database_path, overlap=overlap,
                                           use_gpu=use_gpu,
                                           random_seed=random_seed)
    elif method == "vocab_tree":
        if not vocab_tree:
            raise click.BadParameter("--vocab-tree required for vocab_tree method")
        result = colmap.vocab_tree_matcher(database_path, vocab_tree,
                                           use_gpu=use_gpu,
                                           random_seed=random_seed)
    else:
        result = colmap.spatial_matcher(database_path, use_gpu=use_gpu,
                                        random_seed=random_seed)
    output(result)


def _parse_mapper_options(raw_options: tuple[str, ...], random_seed: int | None) -> dict[str, str]:
    """Convert repeated KEY=VALUE CLI arguments to COLMAP option values."""
    mapper_options: dict[str, str] = {}
    for raw_option in raw_options:
        key, separator, value = raw_option.partition("=")
        if not separator or not key or key.startswith("-") or "=" in value:
            raise click.BadParameter(
                "must use KEY=VALUE with an unprefixed option name",
                param_hint="--mapper-option")
        if key in mapper_options:
            raise click.BadParameter(
                f"duplicates mapper option {key!r}", param_hint="--mapper-option")
        mapper_options[key] = value

    if random_seed is not None:
        if "Mapper.random_seed" in mapper_options:
            raise click.BadParameter(
                "conflicts with --mapper-option Mapper.random_seed=...",
                param_hint="--random-seed")
        mapper_options["Mapper.random_seed"] = str(random_seed)
    return mapper_options


@reconstruct_group.command("sparse")
@click.option("--database", "-d", "database_path", type=click.Path(exists=True), required=True)
@click.option("--image-path", type=click.Path(exists=True), required=True)
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@click.option("--method", type=click.Choice(["incremental", "hierarchical"]),
              default="incremental")
@click.option("--random-seed", type=int,
              help="Pass the same seed to COLMAP as Mapper.random_seed.")
@click.option("--mapper-option", "mapper_options", multiple=True, metavar="KEY=VALUE",
              help="Raw COLMAP mapper option; may be repeated.")
@handle_error
def reconstruct_sparse(database_path, image_path, output_path, method, random_seed,
                       mapper_options):
    """Run sparse reconstruction / SfM (Colmap mapper)."""
    mapper_options = _parse_mapper_options(mapper_options, random_seed)
    colmap = _get_colmap()
    if method == "hierarchical":
        result = colmap.hierarchical_mapper(
            database_path, image_path, output_path, mapper_options)
    else:
        result = colmap.mapper(database_path, image_path, output_path, mapper_options)
    output(result)


@reconstruct_group.command("undistort")
@click.option("--image-path", type=click.Path(exists=True), required=True)
@click.option("--input", "-i", "input_path", type=click.Path(exists=True), required=True,
              help="Sparse model path (e.g. sparse/0)")
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@click.option("--max-image-size", type=int, default=0)
@handle_error
def reconstruct_undistort(image_path, input_path, output_path, max_image_size):
    """Undistort images and prepare dense workspace (Colmap)."""
    result = _get_colmap().image_undistorter(
        image_path, input_path, output_path, max_image_size=max_image_size)
    output(result)


@reconstruct_group.command("dense-stereo")
@click.argument("workspace_path", type=click.Path(exists=True))
@click.option("--no-geom-consistency", is_flag=True)
@handle_error
def reconstruct_dense_stereo(workspace_path, no_geom_consistency):
    """Run PatchMatch multi-view stereo (Colmap)."""
    result = _get_colmap().patch_match_stereo(
        workspace_path, geom_consistency=not no_geom_consistency)
    output(result)


@reconstruct_group.command("fuse")
@click.argument("workspace_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@handle_error
def reconstruct_fuse(workspace_path, output_path):
    """Fuse depth maps into a dense point cloud (Colmap stereo_fusion)."""
    result = _get_colmap().stereo_fusion(workspace_path, output_path)
    output(result)


@reconstruct_group.command("poisson")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@handle_error
def reconstruct_poisson(input_path, output_path):
    """Poisson surface reconstruction from dense point cloud (Colmap)."""
    result = _get_colmap().poisson_mesher(input_path, output_path)
    output(result)


@reconstruct_group.command("delaunay-mesh")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@handle_error
def reconstruct_delaunay_mesh(input_path, output_path):
    """Delaunay meshing with visibility constraints (Colmap)."""
    result = _get_colmap().delaunay_mesher(input_path, output_path)
    output(result)


@reconstruct_group.command("simplify-mesh")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@click.option("--face-ratio", type=float, default=0.5, help="Target face ratio (0-1)")
@handle_error
def reconstruct_simplify_mesh(input_path, output_path, face_ratio):
    """Simplify mesh (Colmap mesh_simplifier)."""
    result = _get_colmap().mesh_simplifier(input_path, output_path,
                                           target_face_ratio=face_ratio)
    output(result)


@reconstruct_group.command("texture-mesh")
@click.argument("input_path", type=click.Path(exists=True),
                metavar="RECONSTRUCTION_PATH")
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@click.option("--mesh", "mesh_path", type=click.Path(exists=True),
              default="", help="Path to mesh file (auto-detected if omitted)")
@handle_error
def reconstruct_texture_mesh(input_path, output_path, mesh_path):
    """Texture a mesh from multi-view images (Colmap image_texturer)."""
    result = _get_colmap().image_texturer(input_path, output_path,
                                          mesh_path=mesh_path)
    output(result)


@reconstruct_group.command("convert-model")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@click.option("--output-type", type=click.Choice(["BIN", "TXT", "NVM", "Bundler",
              "VRML", "PLY", "R3D", "CAM"]), default="PLY")
@handle_error
def reconstruct_convert_model(input_path, output_path, output_type):
    """Convert Colmap model to other formats."""
    result = _get_colmap().model_converter(input_path, output_path,
                                           output_type=output_type)
    output(result)


@reconstruct_group.command("analyze-model")
@click.argument("input_path", type=click.Path(exists=True))
@handle_error
def reconstruct_analyze_model(input_path):
    """Analyze a sparse reconstruction model (Colmap)."""
    result = _get_colmap().model_analyzer(input_path)
    output(result)


@reconstruct_group.command("bundle-adjust")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@handle_error
def reconstruct_bundle_adjust(input_path, output_path):
    """Bundle-adjust a sparse model (Colmap bundle_adjuster)."""
    result = _get_colmap().bundle_adjuster(input_path, output_path)
    get_session().snapshot(f"reconstruct bundle-adjust {input_path}")
    output(result)


@reconstruct_group.command("hierarchical-sparse")
@click.option("--database", "database_path", type=click.Path(exists=True), required=True)
@click.option("--image-path", type=click.Path(exists=True), required=True)
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@handle_error
def reconstruct_hierarchical_sparse(database_path, image_path, output_path):
    """Sparse reconstruction with hierarchical partitioning for large scenes (Colmap)."""
    result = _get_colmap().hierarchical_mapper(database_path, image_path, output_path)
    get_session().snapshot("reconstruct hierarchical-sparse")
    output(result)


@reconstruct_group.command("triangulate")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@handle_error
def reconstruct_triangulate(input_path, output_path):
    """Triangulate known camera poses into new points (Colmap point_triangulator)."""
    result = _get_colmap().point_triangulator(input_path, output_path)
    get_session().snapshot(f"reconstruct triangulate {input_path}")
    output(result)


@reconstruct_group.command("filter-points")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@click.option("--min-track-len", type=int, default=2)
@click.option("--max-reproj-error", type=float, default=4.0)
@click.option("--min-tri-angle", type=float, default=1.5)
@handle_error
def reconstruct_filter_points(input_path, output_path, min_track_len,
                              max_reproj_error, min_tri_angle):
    """Filter sparse points by track/reprojection/angle thresholds (Colmap)."""
    result = _get_colmap().point_filtering(
        input_path, output_path,
        min_track_len=min_track_len,
        max_reproj_error=max_reproj_error,
        min_tri_angle=min_tri_angle)
    get_session().snapshot(f"reconstruct filter-points {input_path}")
    output(result)


@reconstruct_group.command("register-images")
@click.option("--database", "database_path", type=click.Path(exists=True), required=True)
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@handle_error
def reconstruct_register_images(database_path, input_path, output_path):
    """Register images with known poses into a model (Colmap image_registrator)."""
    result = _get_colmap().image_registrator(database_path, input_path, output_path)
    get_session().snapshot(f"reconstruct register-images {input_path}")
    output(result)


@reconstruct_group.command("transform-model")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@click.option("--transform", "transform_path", type=click.Path(exists=True), required=True,
              help="Path to a 3x4/4x4 transform text file")
@click.option("--inverse", is_flag=True, help="Apply the inverse transform")
@handle_error
def reconstruct_transform_model(input_path, output_path, transform_path, inverse):
    """Apply a stored transform to a model (Colmap model_transformer)."""
    result = _get_colmap().model_transformer(
        input_path, output_path, transform_path, is_inverse=inverse)
    get_session().snapshot(f"reconstruct transform-model {input_path}")
    output(result)


@reconstruct_group.command("advancing-front")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@handle_error
def reconstruct_advancing_front(input_path, output_path):
    """Dense mesh via advancing-front from the stereo workspace (Colmap)."""
    result = _get_colmap().advancing_front_mesher(input_path, output_path)
    get_session().snapshot(f"reconstruct advancing-front {input_path}")
    output(result)


@reconstruct_group.command("crop-model")
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@click.option("--boundary", default="", help="AABB min-x,y,z max-x,y,z")
@click.option("--gps-transform-path", default="")
@handle_error
def reconstruct_crop_model(input_path, output_path, boundary, gps_transform_path):
    """Crop a model to a boundary box (Colmap model_cropper)."""
    result = _get_colmap().model_cropper(
        input_path, output_path,
        boundary=boundary, gps_transform_path=gps_transform_path)
    get_session().snapshot(f"reconstruct crop-model {input_path}")
    output(result)


@reconstruct_group.command("create-database")
@click.argument("database_path", type=click.Path())
@handle_error
def reconstruct_create_database(database_path):
    """Create an empty COLMAP feature database (Colmap database_creator)."""
    result = _get_colmap().database_creator(database_path)
    get_session().snapshot(f"reconstruct create-database {database_path}")
    output(result)


@reconstruct_group.command("color-extract")
@click.option("--image-path", type=click.Path(exists=True), required=True)
@click.argument("input_path", type=click.Path(exists=True))
@click.option("--output", "-o", "output_path", type=click.Path(), required=True)
@handle_error
def reconstruct_color_extract(image_path, input_path, output_path):
    """Extract image colors into a sparse model's points (Colmap color_extractor)."""
    result = _get_colmap().color_extractor(image_path, input_path, output_path)
    get_session().snapshot(f"reconstruct color-extract {input_path}")
    output(result)


# ── SIBR Dataset Tools (headless) ──

@cli.group("sibr")
def sibr_group():
    """[Headless] SIBR dataset preprocessing (requires SIBR plugin)."""
    pass


@sibr_group.command("viewer")
@click.argument("viewer_type", type=click.Choice([
    "gaussian", "ulr", "ulrv2", "texturedmesh", 
    "pointbased", "remoteGaussian"
]))
@click.option("--path", type=click.Path(exists=True), 
              help="Dataset directory")
@click.option("--model-path", type=click.Path(exists=True), 
              help="Trained model directory (for gaussian viewer)")
@click.option("--mesh", type=click.Path(exists=True), 
              help="Mesh file (for texturedmesh viewer)")
@click.option("--width", type=int, default=1280, 
              help="Window width (C++ default: 1280)")
@click.option("--height", type=int, default=720, 
              help="Window height")
@click.option("--iteration", type=int, 
              help="Specific iteration to load (gaussian viewer)")
@click.option("--device", type=int, default=0, 
              help="CUDA device ID")
@click.option("--no-interop", is_flag=True, 
              help="Disable CUDA-OpenGL interop")
@click.option("--ip", default="127.0.0.1", 
              help="IP address for remote connection (remoteGaussian)")
@click.option("--port", type=int, default=6009, 
              help="Port for remote connection (remoteGaussian)")
@handle_error
def sibr_viewer(viewer_type, path, model_path, mesh, width, height, 
                iteration, device, no_interop, ip, port):
    """Launch a SIBR viewer for novel view synthesis visualization.
    
    \b
    Available viewer types:
      gaussian       - Gaussian Splatting viewer (requires --model-path and --path)
      ulr            - Unstructured Lumigraph Rendering
      ulrv2          - ULR version 2
      texturedmesh   - Textured mesh viewer (requires --mesh and --path)
      pointbased     - Point-based rendering
      remoteGaussian - Remote Gaussian viewer (requires --ip and --port)
    
    \b
    Examples:
      cli-anything-acloudviewer sibr viewer gaussian --model-path ./output/ --path ./dataset/
      cli-anything-acloudviewer sibr viewer ulr --path ./dataset/
      cli-anything-acloudviewer sibr viewer remoteGaussian --ip 127.0.0.1 --port 6009
    """
    result = get_backend().launch_sibr_viewer(
        viewer_type,
        path=path,
        model_path=model_path,
        mesh=mesh,
        width=width,
        height=height,
        iteration=iteration,
        device=device,
        no_interop=no_interop,
        ip=ip,
        port=port
    )
    output(result)


@sibr_group.command("tool")
@click.argument("tool_name")
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_tool(tool_name, extra_args):
    """Run any SIBR tool by name with passthrough arguments.

    Available tools: prepareColmap4Sibr, tonemapper, unwrapMesh, textureMesh,
    clippingPlanes, cropFromCenter, nvmToSIBR, distordCrop, cameraConverter,
    alignMeshes.
    """
    result = get_backend().sibr_tool(tool_name, list(extra_args) if extra_args else None)
    output(result)


@sibr_group.command("prepare-colmap")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.option("--fix-metadata", is_flag=True, help="Fix metadata issues in the dataset")
@handle_error
def sibr_prepare_colmap(dataset_path, fix_metadata):
    """Prepare Colmap output for SIBR rendering."""
    result = get_backend().sibr_prepare_colmap(dataset_path, fix_metadata)
    output(result)


@sibr_group.command("texture-mesh")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_texture_mesh(dataset_path, extra_args):
    """Generate textured mesh from SIBR dataset."""
    result = get_backend().sibr_texture_mesh(dataset_path, list(extra_args) if extra_args else None)
    output(result)


@sibr_group.command("unwrap-mesh")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_unwrap_mesh(dataset_path, extra_args):
    """UV-unwrap a mesh for texturing."""
    result = get_backend().sibr_unwrap_mesh(dataset_path, list(extra_args) if extra_args else None)
    output(result)


@sibr_group.command("tonemapper")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_tonemap(dataset_path, extra_args):
    """Apply tonemapping to HDR images in a dataset."""
    result = get_backend().sibr_tonemap(dataset_path, list(extra_args) if extra_args else None)
    output(result)


@sibr_group.command("align-meshes")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_align_meshes(dataset_path, extra_args):
    """Align meshes in the dataset."""
    result = get_backend().sibr_align_meshes(dataset_path, list(extra_args) if extra_args else None)
    output(result)


@sibr_group.command("camera-converter")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_camera_converter(dataset_path, extra_args):
    """Convert camera formats for SIBR."""
    result = get_backend().sibr_camera_converter(dataset_path, list(extra_args) if extra_args else None)
    output(result)


@sibr_group.command("nvm-to-sibr")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_nvm_to_sibr(dataset_path, extra_args):
    """Convert NVM format to SIBR dataset layout."""
    result = get_backend().sibr_nvm_to_sibr(dataset_path, list(extra_args) if extra_args else None)
    output(result)


@sibr_group.command("crop-from-center")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_crop_from_center(dataset_path, extra_args):
    """Crop dataset from center coordinates."""
    result = get_backend().sibr_crop_from_center(dataset_path, list(extra_args) if extra_args else None)
    output(result)


@sibr_group.command("clipping-planes")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_clipping_planes(dataset_path, extra_args):
    """Compute or apply clipping planes for a dataset."""
    result = get_backend().sibr_clipping_planes(dataset_path, list(extra_args) if extra_args else None)
    output(result)


@sibr_group.command("distord-crop")
@click.argument("dataset_path", type=click.Path(exists=True))
@click.argument("extra_args", nargs=-1)
@handle_error
def sibr_distord_crop(dataset_path, extra_args):
    """Apply distortion-aware cropping to images."""
    result = get_backend().sibr_distord_crop(dataset_path, list(extra_args) if extra_args else None)
    output(result)


# ── Session ──────────────────────────────────────────────────────────────

@cli.group("session")
def session_group():
    """Session management."""
    pass


@session_group.command("status")
@handle_error
def session_status():
    """Show session status."""
    output(get_session().status())


@session_group.command("undo")
@handle_error
def session_undo():
    """Undo last operation."""
    s = get_session().undo()
    output({"undone": s.description if s else None})


@session_group.command("redo")
@handle_error
def session_redo():
    """Redo last undone operation."""
    s = get_session().redo()
    output({"redone": s.description if s else None})


@session_group.command("save")
@click.argument("project_path", type=click.Path())
@handle_error
def session_save(project_path):
    """Save session/project state."""
    from cli_anything.acloudviewer.core.scene import save_project, create_project
    sess = get_session()
    if hasattr(sess, '_project') and sess._project:
        save_project(sess._project, project_path)
    else:
        proj = create_project(project_path)
        save_project(proj, project_path)
    output({"saved": project_path})


@session_group.command("history")
@handle_error
def session_history():
    """Show full undo/redo history."""
    sess = get_session()
    status = sess.status()
    history = status.get("history", [])
    output({"history": history, "length": len(history)})


# ══════════════════════════════════════════════════════════════════════════
# SF Group Commands (convenience wrappers for process sf-* commands)
# ══════════════════════════════════════════════════════════════════════════

@sf_group.command("coord-to-sf")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--dimension", type=click.Choice(["X", "Y", "Z"]), default="Z")
@handle_error
def sf_coord_to_sf(input_file, output_file, dimension):
    """Export a coordinate dimension as a scalar field."""
    result = get_backend().coord_to_sf(input_file, output_file, dimension=dimension)
    output(result)


@sf_group.command("arithmetic")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", "--sf", type=str, default="0", help="Scalar field index or name")
@click.option("--operation", type=str, default="SQRT",
              help="SQRT, ABS, INV, EXP, LOG, LOG10, etc.")
@handle_error
def sf_arithmetic(input_file, output_file, sf_index, operation):
    """Apply a unary arithmetic operation to a scalar field."""
    try:
        sf_idx = int(sf_index)
    except ValueError:
        sf_idx = sf_index
    result = get_backend().sf_arithmetic(input_file, output_file,
                                         sf_index=sf_idx, operation=operation)
    output(result)


@sf_group.command("operation")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", "--sf", type=str, default="0", help="Scalar field index or name")
@click.option("--operation", type=click.Choice(["ADD", "SUB", "MULTIPLY", "DIVIDE"]),
              default="ADD")
@click.option("--value", type=float, required=True)
@handle_error
def sf_operation(input_file, output_file, sf_index, operation, value):
    """Apply an arithmetic operation with a scalar value to a SF."""
    try:
        sf_idx = int(sf_index)
    except ValueError:
        sf_idx = sf_index
    result = get_backend().sf_operation(input_file, output_file,
                                        sf_index=sf_idx, operation=operation,
                                        value=value)
    output(result)


@sf_group.command("gradient")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", "--sf", type=str, default=None, help="SF index/name (uses active if not specified)")
@click.option("--radius", type=float, default=0.1, help="Search radius")
@click.option("--euclidean", is_flag=True, help="Use Euclidean gradient")
@handle_error
def sf_gradient(input_file, output_file, sf_index, radius, euclidean):
    """Compute scalar field gradient."""
    # If sf_index specified, set it as active first
    if sf_index is not None:
        temp_file = output_file.replace(".ply", "_temp.ply")
        try:
            sf_idx = int(sf_index)
        except ValueError:
            sf_idx = sf_index
        get_backend().set_active_sf(input_file, temp_file, sf_index=sf_idx)
        input_file = temp_file
    
    result = get_backend().sf_gradient(input_file, output_file, euclidean=euclidean)
    output(result)


@sf_group.command("filter")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", "--sf", type=str, default=None, help="SF index/name (uses active if not specified)")
@click.option("--min", "min_val", type=str, default="MIN")
@click.option("--max", "max_val", type=str, default="MAX")
@handle_error
def sf_filter(input_file, output_file, sf_index, min_val, max_val):
    """Filter points by scalar field value range."""
    # If sf_index specified, set it as active first
    if sf_index is not None:
        temp_file = output_file.replace(".ply", "_temp.ply")
        try:
            sf_idx = int(sf_index)
        except ValueError:
            sf_idx = sf_index
        get_backend().set_active_sf(input_file, temp_file, sf_index=sf_idx)
        input_file = temp_file
    
    result = get_backend().filter_sf(input_file, output_file,
                                     min_val=min_val, max_val=max_val)
    output(result)


@sf_group.command("color-scale")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", "--sf", type=str, default=None, help="SF index/name (uses active if not specified)")
@click.option("--scale-file", type=click.Path(exists=True), required=True,
              help="Color scale XML file path")
@handle_error
def sf_color_scale(input_file, output_file, sf_index, scale_file):
    """Apply a color scale file to a scalar field."""
    # If sf_index specified, set it as active first
    if sf_index is not None:
        temp_file = output_file.replace(".ply", "_temp.ply")
        try:
            sf_idx = int(sf_index)
        except ValueError:
            sf_idx = sf_index
        get_backend().set_active_sf(input_file, temp_file, sf_index=sf_idx)
        input_file = temp_file
    
    result = get_backend().sf_color_scale(input_file, output_file,
                                          scale_file=scale_file)
    output(result)


@sf_group.command("convert-to-rgb")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", "--sf", type=str, default=None, help="SF index/name (uses active if not specified)")
@handle_error
def sf_convert_to_rgb(input_file, output_file, sf_index):
    """Convert a scalar field to RGB colors."""
    # If sf_index specified, set it as active first
    if sf_index is not None:
        temp_file = output_file.replace(".ply", "_temp.ply")
        try:
            sf_idx = int(sf_index)
        except ValueError:
            sf_idx = sf_index
        get_backend().set_active_sf(input_file, temp_file, sf_index=sf_idx)
        input_file = temp_file
    
    result = get_backend().sf_convert_to_rgb(input_file, output_file)
    output(result)


@sf_group.command("set-active")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", "--sf", type=str, default="0", help="Scalar field index or name")
@handle_error
def sf_set_active(input_file, output_file, sf_index):
    """Set the active scalar field."""
    try:
        sf_idx = int(sf_index)
    except ValueError:
        sf_idx = sf_index
    result = get_backend().set_active_sf(input_file, output_file, sf_index=sf_idx)
    output(result)


@sf_group.command("rename")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--old", "--sf-index", type=str, default="0", help="Current SF index or name to rename")
@click.option("--new", "--new-name", "new_name", required=True, help="New name for the scalar field")
@handle_error
def sf_rename(input_file, output_file, old, new_name):
    """Rename a scalar field."""
    try:
        sf_idx = int(old)
    except ValueError:
        sf_idx = old
    result = get_backend().rename_sf(input_file, output_file,
                                     sf_index=sf_idx, new_name=new_name)
    output(result)


@sf_group.command("remove")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--sf-index", "--sf", type=str, default="0", help="Scalar field index or name to remove")
@handle_error
def sf_remove(input_file, output_file, sf_index):
    """Remove a specific scalar field."""
    try:
        sf_idx = int(sf_index)
    except ValueError:
        sf_idx = sf_index
    result = get_backend().remove_sf(input_file, output_file, sf_index=sf_idx)
    output(result)


@sf_group.command("remove-all")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def sf_remove_all(input_file, output_file):
    """Remove all scalar fields."""
    result = get_backend().remove_all_sfs(input_file, output_file)
    output(result)


# ══════════════════════════════════════════════════════════════════════════
# Normals Group Commands (convenience wrappers for process *-normals commands)
# ══════════════════════════════════════════════════════════════════════════

@normals_group.command("octree")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--radius", type=str, default="AUTO", help="Radius or AUTO")
@click.option("--orient", type=str, default="", help="Normal orientation mode")
@click.option("--model", type=click.Choice(["", "LS", "TRI", "QUADRIC"]), default="")
@handle_error
def normals_octree(input_file, output_file, radius, orient, model):
    """Compute normals using octree method."""
    try:
        r = float(radius)
    except ValueError:
        r = radius
    result = get_backend().octree_normals(input_file, output_file,
                                          radius=r, orient=orient, model=model)
    output(result)


@normals_group.command("orient-mst")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@click.option("--knn", type=int, default=6)
@handle_error
def normals_orient_mst(input_file, output_file, knn):
    """Orient normals via Minimum Spanning Tree."""
    result = get_backend().orient_normals_mst(input_file, output_file, knn=knn)
    output(result)


@normals_group.command("invert")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def normals_invert(input_file, output_file):
    """Invert point cloud normals."""
    result = get_backend().invert_normals(input_file, output_file)
    output(result)


@normals_group.command("clear")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def normals_clear(input_file, output_file):
    """Remove all normals from a point cloud."""
    result = get_backend().clear_normals(input_file, output_file)
    output(result)


@normals_group.command("to-dip")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def normals_to_dip(input_file, output_file):
    """Convert normals to dip/dip-direction scalar fields."""
    result = get_backend().normals_to_dip(input_file, output_file)
    output(result)


@normals_group.command("to-sfs")
@click.argument("input_file", type=click.Path(exists=True))
@click.option("--output", "-o", "output_file", type=click.Path(), required=True)
@handle_error
def normals_to_sfs(input_file, output_file):
    """Convert normals to Nx/Ny/Nz scalar fields."""
    result = get_backend().normals_to_sfs(input_file, output_file)
    output(result)


# ── REPL ─────────────────────────────────────────────────────────────────

@cli.command()
@click.option("--project", "project_path", type=str, default=None)
@handle_error
def repl(project_path):
    """Start interactive REPL session."""
    global _repl_mode
    _repl_mode = True

    skin = ReplSkin("acloudviewer", version=CLI_VERSION)

    if project_path:
        sess = get_session()
        proj = open_project(project_path)
        sess.set_project(proj, project_path)

    skin.print_banner()

    pt_session = skin.create_prompt_session()

    _repl_commands = {
        # ── General (no backend required) ──
        "info":          "show backend info",
        "check":         "check installation status",
        "install":       "auto|app|wheel — install components",
        "formats":       "list supported formats",
        "session":       "status|undo|redo|save|history — session management",
        "methods":       "[GUI] list available RPC methods",
        # ── Headless (binary -SILENT mode, no GUI needed) ──
        "convert":       "[headless] convert <in> <out>",
        "batch-convert": "[headless] batch-convert <dir-in> <dir-out> [-f .ply]",
        "process":       "[headless] subsample|normals|icp|sor|c2c-dist|c2m-dist|crop|density|curvature|roughness|delaunay|sample-mesh|...",
        "sf":            "[headless] coord-to-sf|arithmetic|operation|gradient|filter|color-scale|convert-to-rgb|set-active|rename|remove|...",
        "normals":       "[headless] octree|orient-mst|invert|clear|to-dip|to-sfs",
        "reconstruct":   "[headless] mesh|auto|extract-features|match|sparse|undistort|dense-stereo|fuse|poisson|...",
        "sibr":          "[headless] viewer|tool|prepare-colmap|texture-mesh|unwrap-mesh|tonemapper|align-meshes|...",
        "transform":     "[headless/GUI] apply|apply-file — transformation",
        # ── GUI (requires running ACloudViewer with JSON-RPC) ──
        "open":          "[GUI] open <file> in ACloudViewer",
        "export":        "[GUI] export <entity_id> <output>",
        "clear":         "[GUI] clear all entities from scene",
        "scene":         "[GUI] list|info|remove|show|hide|select|clear",
        "entity":        "[GUI] rename|set-color — entity manipulation",
        "view":          "[GUI] screenshot|camera|orient|zoom|refresh|perspective|pointsize",
        "cloud":         "[GUI] paint-uniform|paint-by-height|paint-by-scalar-field|get-scalar-fields|crop",
        "mesh":          "[GUI] simplify|smooth|subdivide|sample-points",
        # ──
        "help":          "show this help",
        "quit":          "exit REPL",
    }

    while True:
        try:
            sess = get_session()
            project_name = ""
            modified = False
            if hasattr(sess, "project_path") and sess.project_path:
                project_name = os.path.basename(sess.project_path)
            if hasattr(sess, "_modified"):
                modified = sess._modified

            line = skin.get_input(
                pt_session, project_name=project_name, modified=modified
            ).strip()
            if not line:
                continue
            if line.lower() in ("quit", "exit", "q"):
                skin.print_goodbye()
                break
            if line.lower() == "help":
                skin.help(_repl_commands)
                continue

            try:
                args = shlex.split(line, posix=(os.name != "nt"))
            except ValueError:
                args = line.split()
            try:
                cli.main(args, standalone_mode=False)
            except SystemExit:
                pass
            except click.exceptions.UsageError as e:
                skin.warning(f"Usage error: {e}")
            except Exception as e:
                skin.error(str(e))

        except (EOFError, KeyboardInterrupt):
            skin.print_goodbye()
            break

    _repl_mode = False


# ── Entry point ──────────────────────────────────────────────────────────

def _tolerate_unencodable_output() -> None:
    """Keep human-mode glyphs from aborting a command on narrow encodings.

    A redirected stdout/stderr uses the locale encoding (cp1252 on Windows
    runners), which cannot represent the REPL skin's box-drawing characters.
    Keep the encoding the consumer decodes with and substitute only the
    characters it cannot represent; --json output is ASCII and unaffected.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


def main():
    _tolerate_unencodable_output()
    cli()


# ── Spirula Studio (3DGS training; BUILD_SPIRULA) ────────────────────────


def _get_spirula():
    from cli_anything.acloudviewer.utils.spirula_backend import SpirulaBackend
    return SpirulaBackend()


@cli.group("spirula")
def spirula_group():
    """[Headless] Spirula Studio 3DGS training (standalone executable)."""
    pass


@spirula_group.command("version")
@handle_error
def spirula_version():
    """Show the spirula executable version and location."""
    backend = _get_spirula()
    output({"version": backend.version(), "exe": backend._binary})


@spirula_group.command("devices")
@click.option("--timeout", type=int, default=10,
              help="Enumeration bound in seconds (Vulkan runtime required)")
@handle_error
def spirula_devices(timeout):
    """List compute devices usable by the spirula Vulkan backend."""
    output(_get_spirula().devices(timeout=timeout))


@spirula_group.command("train")
@click.argument("dataset", type=click.Path(exists=True))
@click.option("--output-name", "-n", default=None,
              help="Run directory name under outputs/ (upstream layout)")
@click.option("--device", default="auto",
              help=" spirula --device selector: auto|index|name|uuid:hex")
@click.option("--extra-args", "-x", default="",
              help="Verbatim extra spirula train arguments")
@click.option("--timeout", type=int, default=3600)
@handle_error
def spirula_train(dataset, output_name, device, extra_args, timeout):
    """Train a 3DGS model headlessly from a dataset folder."""
    result = _get_spirula().train(dataset, output_name=output_name,
                                  device=device, extra_args=extra_args,
                                  timeout=timeout)
    get_session().snapshot(f"spirula train {dataset}")
    output(result)


@spirula_group.command("mesh")
@click.argument("run_dir", type=click.Path(exists=True))
@click.option("--extra-args", "-x", default="")
@click.option("--timeout", type=int, default=3600)
@handle_error
def spirula_mesh(run_dir, extra_args, timeout):
    """Extract a mesh from a trained run directory."""
    args = [run_dir] + (extra_args.split() if extra_args else [])
    output(_get_spirula().run("mesh", args, timeout=timeout))


@spirula_group.command("run")
@click.argument("subcommand",
                type=click.Choice(["sfm", "sam", "geometry", "e57", "lidar",
                                   "partition", "encode"]))
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@click.option("--timeout", type=int, default=3600)
@handle_error
def spirula_run(subcommand, args, timeout):
    """Passthrough for any other headless spirula subcommand."""
    output(_get_spirula().run(subcommand, list(args), timeout=timeout))


@spirula_group.command("progress")
@click.argument("run_dir", type=click.Path(exists=True))
@handle_error
def spirula_progress(run_dir):
    """Structured progress from a spirula run directory (zero-patch)."""
    output(_get_spirula().progress(run_dir))


@spirula_group.command("launch")
@handle_error
def spirula_launch():
    """Start the official Spirula Studio GUI (detached)."""
    pid = _get_spirula().launch_gui()
    output({"launched": True, "pid": pid})

if __name__ == "__main__":
    main()
