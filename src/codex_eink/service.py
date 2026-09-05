from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from PIL import Image

from .ble import BleTransport, DeviceStatus
from .config import AppConfig
from .events import CodexEventWatcher
from .models import DashboardView, QuotaState
from .notifications import apply_terminal_notification_state
from .protocol import build_bw_packets, build_bwr_packets
from .quota import read_live_quota, read_quota_fallback
from .reducer import reduce_dashboard
from .render import render_dashboard
from .sessions import SessionSnapshotCache, TitleSnapshotCache, load_recent_thread_activity, load_unread_thread_ids, reconcile_live_activity

_QUOTA_POLL_SECONDS = 60


def frame_digest(image: Image.Image) -> str:
    payload = f"{image.width}x{image.height}:{image.mode}:".encode("ascii") + image.tobytes()
    return hashlib.sha256(payload).hexdigest()


def should_upload(current_digest: str, previous_digest: str | None) -> bool:
    return not previous_digest or current_digest != previous_digest


def quantize_sync_time(epoch: float, interval_seconds: int = 300) -> float:
    return float(int(epoch) - int(epoch) % interval_seconds)


def quantize_battery_voltage(
    voltage: float | None,
    previous_display: float | None = None,
    *,
    step: float = 0.1,
    hold: float = 0.08,
) -> float | None:
    """Stabilize BAT x.xV so millivolt noise cannot force full-frame refreshes.

    Keep the last displayed 0.1 V bucket until the live voltage moves at least
    ``hold`` volts away from that displayed value, then snap to the nearest step.
    """
    if voltage is None:
        return previous_display
    if previous_display is None or abs(float(voltage) - float(previous_display)) >= hold:
        return round(round(float(voltage) / step) * step, 1)
    return round(float(previous_display), 1)


class FrameCache:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._value: dict | None = None

    def load(self) -> dict:
        if self._value is None:
            try:
                value = json.loads(self.path.read_text(encoding="utf-8"))
                self._value = value if isinstance(value, dict) else {}
            except (OSError, json.JSONDecodeError):
                self._value = {}
        return self._value

    def save(
        self,
        *,
        digest: str,
        synced_at: float,
        resolution: tuple[int, int],
        battery_display: float | None = None,
    ) -> None:
        payload: dict = {
            "frame_digest": digest,
            "synced_at": synced_at,
            "resolution": list(resolution),
        }
        if battery_display is not None:
            payload["battery_display"] = round(float(battery_display), 1)
        self._value = payload
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as handle:
                temp_path = Path(handle.name)
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            os.replace(temp_path, self.path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)


@dataclasses.dataclass(frozen=True)
class UpdateOutcome:
    message: str
    status: DeviceStatus | None
    has_active_projects: bool


def _read_live_quota_with_retry(cancel_event: threading.Event | None = None) -> QuotaState | None:
    for attempt in range(2):
        if cancel_event is not None and cancel_event.is_set():
            return None
        try:
            quota = read_live_quota(timeout=10, cancel_event=cancel_event)
            if quota.primary or quota.secondary or (quota.plan_type or "").casefold() == "api":
                return quota
        except InterruptedError:
            return None
        except Exception as exc:
            if attempt:
                print(f"quota read failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        if not attempt:
            if cancel_event is None:
                time.sleep(0.25)
            elif cancel_event.wait(0.25):
                return None
    return None


@dataclasses.dataclass
class RuntimeState:
    quota: QuotaState = dataclasses.field(default_factory=QuotaState)
    quota_success_at: float = 0.0
    quota_read_ok: bool = False
    unread_ids: set[str] = dataclasses.field(default_factory=set)
    unread_success_at: float = 0.0
    unread_read_ok: bool = False
    activity: dict[str, float] | None = None
    activity_success_at: float = 0.0

    def accept_quota(self, quota: QuotaState | None) -> None:
        self.quota_read_ok = quota is not None
        if quota is not None:
            self.quota = quota
            self.quota_success_at = time.time()


def collect_view(
    config: AppConfig,
    *,
    live_quota: bool = True,
    use_quota_fallback: bool = True,
    project_cache: SessionSnapshotCache | None = None,
    changed_rollouts: Iterable[str | Path] | None = None,
    title_cache: TitleSnapshotCache | None = None,
    changed_sources: Iterable[str] | None = None,
    state: RuntimeState | None = None,
) -> DashboardView:
    codex_home = config.codex_home
    assert codex_home is not None
    state = state if state is not None else RuntimeState()
    project_cache = project_cache if project_cache is not None else SessionSnapshotCache(codex_home / "sessions")
    title_cache = title_cache if title_cache is not None else TitleSnapshotCache(codex_home)
    titles = title_cache.collect(changed_sources=changed_sources)
    projects = project_cache.collect(titles, changed_paths=changed_rollouts)
    now = time.time()
    activity_path = codex_home / "logs_2.sqlite"
    live_activity = load_recent_thread_activity(activity_path, now=now)
    if live_activity is not None:
        state.activity = live_activity
        state.activity_success_at = now
    projects = reconcile_live_activity(projects, state.activity, now=now)
    try:
        state.unread_ids = load_unread_thread_ids(codex_home / ".codex-global-state.json", strict=True)
        state.unread_success_at = now
        state.unread_read_ok = True
    except (OSError, ValueError):
        state.unread_read_ok = False
    projects = apply_terminal_notification_state(projects, state.unread_ids, now=now)
    if config.privacy_mode == "titles":
        projects = [dataclasses.replace(item, summary="") for item in projects]
    if config.account_mode == "api":
        quota = QuotaState(plan_type="api")
        quota_fresh = True
    else:
        if live_quota:
            state.accept_quota(_read_live_quota_with_retry())
        quota = state.quota
        if use_quota_fallback and not (quota.primary or quota.secondary or quota.plan_type == "api"):
            quota = read_quota_fallback(codex_home / "sessions")
            state.quota = quota
        # Historical values have no verified live timestamp; retain them visibly offline.
        quota_fresh = state.quota_success_at > 0 and now - state.quota_success_at <= 2 * _QUOTA_POLL_SECONDS + 15
    task_success_at = min(project_cache.last_success_at or 0.0, state.unread_success_at)
    if activity_path.exists() or state.activity is not None:
        task_success_at = min(task_success_at, state.activity_success_at)
    poll_seconds = config.active_poll_seconds if any(item.status.value in {"active", "waiting"} for item in projects) else config.idle_poll_seconds
    view = reduce_dashboard(projects, quota, now=now, last_success_at=task_success_at, poll_seconds=poll_seconds)
    tasks_fresh = view.fresh and task_success_at > 0
    fresh = tasks_fresh and quota_fresh
    return dataclasses.replace(
        view,
        global_status=view.global_status if fresh else "OFFLINE",
        fresh=fresh,
        tasks_fresh=tasks_fresh,
        quota_fresh=quota_fresh,
        quota_synced_at=state.quota_success_at,
        synced_at=quantize_sync_time(task_success_at),
    )


def _transport(config: AppConfig, *, keepalive_seconds: float | None = 0.0) -> BleTransport:
    return BleTransport(
        name_prefix=config.device_name_prefix,
        address=config.device_address,
        scan_timeout=config.scan_timeout_seconds,
        status_timeout=config.status_timeout_seconds,
        keepalive_seconds=keepalive_seconds,
    )


def _cached_resolution(config: AppConfig, cached: dict) -> tuple[int, int] | None:
    if config.resolution is not None:
        return config.resolution
    value = cached.get("resolution")
    if isinstance(value, list) and len(value) == 2:
        return int(value[0]), int(value[1])
    return None


def _cached_battery(cached: dict) -> float | None:
    value = cached.get("battery_display")
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _build_packets(config: AppConfig, image: Image.Image, status: DeviceStatus, resolution: tuple[int, int]):
    if status.is_bwr:
        red_plane = Image.new("1", resolution, 1)
        return build_bwr_packets(image, red_plane)
    return build_bw_packets(image, image_index=config.image_index)


async def _once(
    config: AppConfig,
    *,
    force: bool,
    preview_path: Path,
    live_quota: bool = True,
    use_quota_fallback: bool = True,
    project_cache: SessionSnapshotCache | None = None,
    changed_rollouts: Iterable[str | Path] | None = None,
    title_cache: TitleSnapshotCache | None = None,
    changed_sources: Iterable[str] | None = None,
    is_stale: Callable[[], bool] | None = None,
    transport: BleTransport | None = None,
    state: RuntimeState | None = None,
    cache: FrameCache | None = None,
) -> UpdateOutcome:
    """Render locally first; retry only the device session, then persist once."""
    active_transport = transport or _transport(config)
    cache = cache if cache is not None else FrameCache(preview_path.parent / ".state.json")
    cached = cache.load()
    resolution = _cached_resolution(config, cached)
    battery_display = _cached_battery(cached)
    previous = cached.get("frame_digest")
    stale = is_stale or (lambda: False)
    view = await asyncio.to_thread(
        collect_view, config, live_quota=live_quota, use_quota_fallback=use_quota_fallback,
        project_cache=project_cache, changed_rollouts=changed_rollouts,
        title_cache=title_cache, changed_sources=changed_sources, state=state,
    )
    view = dataclasses.replace(view, battery_voltage=battery_display)
    if resolution is not None:
        image = render_dashboard(view, resolution, orientation=config.orientation)
        if not force and not should_upload(frame_digest(image), previous):
            if not preview_path.exists():
                _persist_preview(image, preview_path)
            return UpdateOutcome("unchanged", None, bool(view.active_projects))
    if not force and stale():
        return UpdateOutcome("superseded", None, bool(view.active_projects))

    async def session(client):
        status = await active_transport.read_status(client)
        if resolution is not None and status.resolution != resolution:
            raise ValueError(f"device resolution {status.resolution} does not match frame {resolution}")
        live_resolution = status.resolution
        live_battery = quantize_battery_voltage(status.voltage, battery_display)
        live_view = dataclasses.replace(view, battery_voltage=live_battery)
        image = render_dashboard(live_view, live_resolution, orientation=config.orientation)
        digest = frame_digest(image)
        message = "unchanged"
        if force or should_upload(digest, previous):
            if not force and stale():
                message = "superseded"
            else:
                packets = _build_packets(config, image, status, live_resolution)
                await active_transport.write_packets(client, packets, expected_resolution=live_resolution, status=status)
                message = f"uploaded {len(packets)} packets"
        return UpdateOutcome(message, status, bool(view.active_projects)), image, digest, live_battery

    outcome, image, digest, battery = await active_transport.with_client(session, retries=2)
    if outcome.message != "superseded":
        assert outcome.status is not None
        try:
            # Cache updates memory before disk, so a failed save cannot resend this frame.
            cache.save(digest=digest, synced_at=time.time(), resolution=outcome.status.resolution, battery_display=battery)
        except OSError as exc:
            print(f"frame cache save failed: {exc}", file=sys.stderr, flush=True)
        if outcome.message != "unchanged" or not preview_path.exists():
            _persist_preview(image, preview_path)
    return outcome


def _persist_preview(image: Image.Image, path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        image.save(path, format="PNG", optimize=False)
    except OSError as exc:
        print(f"preview save failed: {exc}", file=sys.stderr, flush=True)


def wait_for_refresh(watcher, *, fallback_seconds: float, coalesce_seconds: float) -> bool:
    if not watcher.wait(fallback_seconds):
        return False
    watcher.wait_until_quiet(coalesce_seconds)
    return True


async def _run_monitor(config: AppConfig, preview: Path, watcher: CodexEventWatcher) -> int:
    assert config.codex_home is not None
    state = RuntimeState()
    cache = FrameCache(preview.parent / ".state.json")
    project_cache = SessionSnapshotCache(config.codex_home / "sessions")
    title_cache = TitleSnapshotCache(config.codex_home)
    changed_rollouts: Iterable[str | Path] | None = None
    changed_sources: Iterable[str] | None = None
    transport = _transport(config, keepalive_seconds=None if config.ble_always_connected else config.ble_keepalive_seconds)
    quota_task: asyncio.Task | None = None
    quota_cancel = threading.Event()
    next_quota_poll_at = 0.0
    superseded = False

    async def query_quota():
        try:
            quota = await asyncio.to_thread(_read_live_quota_with_retry, quota_cancel)
            fallback = None
            if quota is None and not state.quota_success_at and not quota_cancel.is_set():
                try:
                    fallback = await asyncio.to_thread(read_quota_fallback, config.codex_home / "sessions")
                except (OSError, ValueError):
                    pass
            return quota, fallback
        finally:
            watcher.wake()

    try:
        while True:
            # Quota deadlines are independent of file events and device failures.
            if quota_task is not None and quota_task.done():
                completed_quota = quota_task
                quota_task = None
                try:
                    quota, fallback = completed_quota.result()
                except Exception as exc:
                    print(f"quota worker failed: {exc}", file=sys.stderr, flush=True)
                    quota, fallback = None, None
                state.accept_quota(quota)
                if quota is None and fallback is not None:
                    state.quota = fallback
                next_quota_poll_at = time.monotonic() + _QUOTA_POLL_SECONDS
            if config.account_mode != "api" and quota_task is None and time.monotonic() >= next_quota_poll_at:
                quota_task = asyncio.create_task(query_quota())
            try:
                revision = watcher.revision
                outcome = await _once(
                    config, force=False, preview_path=preview, live_quota=False, use_quota_fallback=False,
                    project_cache=project_cache, changed_rollouts=changed_rollouts,
                    title_cache=title_cache, changed_sources=changed_sources,
                    # ponytail: drop at most one stale frame; sustained writes must still reach the screen.
                    is_stale=lambda expected=revision: not superseded and watcher.revision != expected,
                    transport=transport, state=state, cache=cache,
                )
                superseded = outcome.message == "superseded"
                changed_rollouts = frozenset()
                changed_sources = frozenset()
                print(time.strftime("%Y-%m-%d %H:%M:%S"), outcome.message, flush=True)
                if config.ble_always_connected and not superseded:
                    if await transport.ensure_connected():
                        print(time.strftime("%Y-%m-%d %H:%M:%S"), "BLE always-on connected", flush=True)
                delay = config.active_poll_seconds if outcome.has_active_projects else config.idle_poll_seconds
            except KeyboardInterrupt:
                return 0
            except Exception as exc:
                print(time.strftime("%Y-%m-%d %H:%M:%S"), f"retry: {exc}", file=sys.stderr, flush=True)
                delay = config.active_poll_seconds
                changed_rollouts = None
                changed_sources = None
            try:
                quota_wait = delay if quota_task is not None or config.account_mode == "api" else max(0.0, next_quota_poll_at - time.monotonic())
                # Harvest immediately if the quota completed while collecting/uploading.
                if quota_task is not None and quota_task.done():
                    continue
                event_triggered = await asyncio.to_thread(
                    wait_for_refresh, watcher,
                    fallback_seconds=min(delay, quota_wait), coalesce_seconds=config.coalesce_seconds,
                )
                if event_triggered:
                    changes = watcher.consume_changes()
                    changed_rollouts = None if "unknown" in changes.sources else changes.rollout_paths
                    changed_sources = None if "unknown" in changes.sources else changes.sources
            except KeyboardInterrupt:
                return 0
    finally:
        watcher.stop()
        quota_cancel.set()
        if quota_task is not None:
            quota_task.cancel()
            try:
                await quota_task
            except (asyncio.CancelledError, Exception):
                pass
        await transport.close()
