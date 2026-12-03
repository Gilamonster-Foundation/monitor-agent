"""Command line entry point for monitor-dashboard."""

import argparse
from contextlib import nullcontext
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .config import load_profile


def main(argv=None):
    parser = argparse.ArgumentParser(description="Monitor Agent terminal dashboard")
    try:
        release = version("monitor-agent")
    except PackageNotFoundError:
        release = "0.0.1"
    parser.add_argument("--version", action="version", version=f"monitor-agent {release}")
    parser.add_argument("--config", type=Path, help="Use an explicit TOML profile")
    parser.add_argument("--replay", action="store_true", help="Open the photographed lab replay")
    parser.add_argument("--summary", action="store_true", help="Open Metrics Summary")
    parser.add_argument("--ascii", action="store_true", help="Use plain ASCII glyphs")
    parser.add_argument("--no-mouse", action="store_true", help="Disable mouse reporting")
    parser.add_argument("--check-config", action="store_true", help="Validate the selected TOML file and exit")
    parser.add_argument("--mcp-socket", type=Path, help="Expose dashboard MCP tools through a private Unix socket")
    parser.add_argument("--mcp-client", type=Path, help="Bridge MCP stdio to a running dashboard socket")
    args = parser.parse_args(argv)
    try:
        if args.mcp_client:
            from .setup_tools import bridge_stdio

            bridge_stdio(args.mcp_client)
            return
        profile = load_profile(args.config, replay=args.replay)
        if args.summary and "metrics" not in profile.screens:
            raise ValueError("--summary requires the Metrics tab")
        if args.check_config:
            print(f"OK {profile.label}")
            return
        from .app import Dashboard

        app = Dashboard(profile, force_ascii=args.ascii, force_no_mouse=args.no_mouse, summary=args.summary)
        socket = args.mcp_socket or profile.dashboard.get("mcp_socket")
        scope = nullcontext()
        if socket:
            from .setup_tools import setup_socket

            scope = setup_socket(Path(socket), app.make_setup_tools())
        with scope:
            app.run(mouse=app.mouse_enabled)
    except (OSError, ValueError, TypeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
