from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
from pathlib import Path

from .config import AppConfig
from .events import CodexEventWatcher
from .models import DashboardView, SUPPORTED_RESOLUTIONS
from .render import render_dashboard
from .logstats import default_log_path, filter_days, format_report, load_log, recent_day_bounds
from .service import collect_view, _transport, _once, _run_monitor


def _config(path: str | None) -> AppConfig:
    return AppConfig.load(path) if path else AppConfig()


def _save_preview(config: AppConfig, view: DashboardView, resolution: tuple[int, int], output: Path) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    image = render_dashboard(view, resolution, orientation=config.orientation)
    image.save(output, format="PNG", optimize=False)
    return output


def command_preview(args) -> int:
    config = _config(args.config)
    view = collect_view(config, live_quota=not args.no_live_quota)
    output = Path(args.output)
    if args.all:
        output.mkdir(parents=True, exist_ok=True)
        for resolution in SUPPORTED_RESOLUTIONS:
            path = output / f"codex-eink-{resolution[0]}x{resolution[1]}.png"
            _save_preview(config, view, resolution, path)
            print(path.resolve())
    else:
        resolution = tuple(args.resolution) if args.resolution else config.resolution or (296, 128)
        print(_save_preview(config, view, resolution, output).resolve())
    return 0


async def _probe(config: AppConfig):
    return await _transport(config).probe()


def command_probe(args) -> int:
    status = asyncio.run(_probe(_config(args.config)))
    print(json.dumps(dataclasses.asdict(status), ensure_ascii=False, indent=2))
    return 0


def command_once(args) -> int:
    config = _config(args.config)
    outcome = asyncio.run(_once(config, force=args.force, preview_path=Path(args.preview)))
    print(outcome.message)
    if outcome.status is not None:
        print(json.dumps(dataclasses.asdict(outcome.status), ensure_ascii=False, indent=2))
    return 0


def command_run(args) -> int:
    config = _config(args.config)
    preview = Path(args.preview)
    assert config.codex_home is not None
    with CodexEventWatcher(config.codex_home) as watcher:
        try:
            return asyncio.run(_run_monitor(config, preview, watcher))
        except KeyboardInterrupt:
            return 0


def command_stats(args) -> int:
    log_path = Path(args.log) if args.log else default_log_path()
    if not log_path.is_file():
        raise FileNotFoundError(f"log not found: {log_path}")
    days = load_log(log_path)
    since = args.since
    if args.last_days is not None and since is None and args.day is None:
        since = recent_day_bounds(args.last_days)
    selected = filter_days(days, day=args.day, since=since, last=args.last)
    if args.json:
        payload = [
            {
                "day": d.day,
                "uploaded": d.uploaded,
                "unchanged": d.unchanged,
                "retry": d.retry,
                "upload_ratio": round(d.upload_ratio, 4),
                "unchanged_ratio": round(d.unchanged_ratio, 4),
                "packets": d.packets,
                "max_upload_streak": d.max_upload_streak,
                "upload_bursts": d.upload_bursts,
                "service_start": d.service_start,
                "service_exit": d.service_exit,
                "service_error": d.service_error,
                "first_ts": d.first_ts,
                "last_ts": d.last_ts,
                "retries": dict(d.retries),
                "hourly": {h: dict(c) for h, c in sorted(d.hourly.items())},
            }
            for d in selected
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(format_report(selected, hourly=args.hourly))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Codex task/quota dashboard for SKD-CLOCK e-ink displays")
    parser.add_argument("--config", help="JSON configuration file")
    sub = parser.add_subparsers(dest="command", required=True)

    preview = sub.add_parser("preview", help="render without Bluetooth")
    preview.add_argument("--resolution", type=int, nargs=2, choices=range(104, 401))
    preview.add_argument("--all", action="store_true", help="render all supported panel profiles")
    preview.add_argument("--output", default="previews")
    preview.add_argument("--no-live-quota", action="store_true")
    preview.set_defaults(handler=command_preview)

    probe = sub.add_parser("probe", help="connect and read device status without image data")
    probe.set_defaults(handler=command_probe)

    once = sub.add_parser("once", help="render and upload one changed frame")
    once.add_argument("--force", action="store_true", help="upload even if the bitmap is unchanged")
    once.add_argument("--preview", default="previews/live.png")
    once.set_defaults(handler=command_once)

    run = sub.add_parser("run", help="keep monitoring at e-ink-safe intervals")
    run.add_argument("--preview", default="previews/live.png")
    run.set_defaults(handler=command_run)

    stats = sub.add_parser("stats", help="daily upload/unchanged/retry stats from dashboard.log")
    stats.add_argument("--log", help="path to dashboard.log (default: logs/dashboard.log)")
    stats.add_argument("--day", help="single day YYYY-MM-DD")
    stats.add_argument("--since", help="include days on/after YYYY-MM-DD")
    stats.add_argument("--last", type=int, help="keep only the last N days after other filters")
    stats.add_argument("--last-days", type=int, dest="last_days", help="shortcut: since (today - N + 1)")
    stats.add_argument("--hourly", action="store_true", help="include per-hour breakdown")
    stats.add_argument("--json", action="store_true", help="machine-readable JSON")
    stats.set_defaults(handler=command_stats)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        parser.exit(1, f"error: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
