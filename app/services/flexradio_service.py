"""
Persistent TCP listener for FlexRadio SmartSDR API (port 4992).

Connects to the radio, subscribes to slice status updates, and maintains
in-memory state for slice 0 (the primary slice). Broadcasts a WebSocket
message to dashboard clients whenever the frequency changes.

SmartSDR TCP protocol:
  - Radio sends on connect: V<firmware_version>  then  H<hex_handle>
  - Client sends:  C1|client program Ham-Shack-Navigator\n
  - Client sends:  C2|sub slice all\n
  - Radio pushes:  S<handle>|slice 0 in_use=1 freq=14.225000 mode=USB ...
"""
import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone

from sqlalchemy import select

from database import AsyncSessionLocal
from models import Setting
from ws_manager import manager

logger = logging.getLogger(__name__)

FLEX_PORT = 4992

_flex_task: asyncio.Task | None = None
_ping_task: asyncio.Task | None = None
_ping_status: bool | None = None
_ping_rtt_ms: float | None = None
_writer: asyncio.StreamWriter | None = None
_seq: int = 0
_flex_state: dict = {
    "connected": False,
    "slices": {},        # {slice_index: {"RF_frequency": str, "mode": str, "in_use": str}}
    "transmit": {},      # {"rfpower": str, "tunepower": str, ...}
    "interlock": {},     # {"state": "READY" | "TRANSMITTING" | ...}
    "atu": {},           # {"atu_enabled": str, "status": str}
    "meters": {},        # {meter_id: float}
    "meter_names": {},   # {meter_id: str}
    "updated_at": None,
}

# rfpower grace period: after we command a power change, ignore subscription pushes
# of the OLD value for up to 2 s (the radio fires a pre-change state dump before
# applying the command, which would otherwise immediately overwrite our optimistic state).
_rfpower_set_at: float = 0.0
_rfpower_set_to: str | None = None

# Tune-carrier state: tracks whether we started a manual tune sequence
_tune_active: bool = False
_pre_tune_rfpower: int | None = None   # rfpower before tune started, so we can restore it
_pre_tune_mode: str | None = None      # mode before tune started, so we can restore it
_pre_tune_slice: int = 0               # slice index used for mode switch

# ── FlexRadio helpers ────────────────────────────────────────────────────────

def _get_swr() -> float | None:
    names = _flex_state["meter_names"]
    meters = _flex_state["meters"]
    for mid, name in names.items():
        if "swr" in name.lower():
            val = meters.get(mid)
            if val is not None:
                return round(val, 2)
    return None


async def send_command(cmd: str) -> bool:
    """Send a raw command to the radio. Returns False if not connected."""
    global _seq
    if _writer is None or _writer.is_closing():
        return False
    _seq += 1
    logger.info("FlexRadio TX C%d|%s", _seq, cmd)
    _writer.write(f"C{_seq}|{cmd}\n".encode())
    await _writer.drain()
    return True


async def update_transmit_power(rf_power: int) -> None:
    """Update local rfpower state and broadcast after a successful rfpower command."""
    global _rfpower_set_at, _rfpower_set_to
    _flex_state["transmit"]["rfpower"] = str(rf_power)
    _flex_state["updated_at"] = datetime.now(timezone.utc).isoformat()
    _rfpower_set_at = time.monotonic()
    _rfpower_set_to = str(rf_power)
    await manager.broadcast({"type": "flexradio_update", "rfpower": str(rf_power)})


async def start_tune() -> bool:
    """Switch to AM (guaranteed unmodulated carrier), lower power to tunepower, key TX."""
    global _tune_active, _pre_tune_rfpower, _pre_tune_mode, _pre_tune_slice
    if not _flex_state["connected"]:
        return False
    # Find active slice
    slice_idx = 0
    for idx, sdata in _flex_state["slices"].items():
        if sdata.get("in_use") == "1":
            slice_idx = idx
            break
    # Capture state before any awaits so mode-switch side-effects don't corrupt it
    current_mode = _flex_state["slices"].get(slice_idx, {}).get("mode", "")
    rfpower_raw = _flex_state["transmit"].get("rfpower")
    tunepower_raw = _flex_state["transmit"].get("tunepower")
    _pre_tune_slice = slice_idx
    _pre_tune_mode = current_mode if current_mode.upper() != "AM" else None
    _pre_tune_rfpower = int(rfpower_raw) if rfpower_raw is not None else None
    tunepower = int(tunepower_raw) if tunepower_raw is not None else 10
    logger.info(
        "start_tune: slice=%s saved_mode=%r saved_rfpower=%s tunepower=%s",
        slice_idx, _pre_tune_mode, _pre_tune_rfpower, tunepower,
    )
    # AM transmits a carrier without audio or key input; CW break-in blocks MOX-only TX
    if _pre_tune_mode is not None:
        await send_command(f"slice set {slice_idx} mode=AM")
    await send_command(f"transmit set rfpower={tunepower}")
    # Update local state immediately so status poll reflects the new power
    _flex_state["transmit"]["rfpower"] = str(tunepower)
    ok = await send_command("xmit 1")
    if ok:
        _tune_active = True
        await manager.broadcast({"type": "flexradio_update", "tune_active": True, "rfpower": str(tunepower)})
    return ok


async def stop_tune() -> bool:
    """Un-key the transmitter, restore pre-tune mode and power."""
    global _tune_active, _pre_tune_rfpower, _pre_tune_mode, _pre_tune_slice
    # Copy to locals before any awaits — the interlock READY handler fires during
    # the first await and clears the globals, so we'd lose the restore values.
    rfpower_to_restore = _pre_tune_rfpower
    mode_to_restore = _pre_tune_mode
    slice_to_restore = _pre_tune_slice
    _tune_active = False
    _pre_tune_rfpower = None
    _pre_tune_mode = None
    logger.info(
        "stop_tune: restoring slice=%s mode=%r rfpower=%s",
        slice_to_restore, mode_to_restore, rfpower_to_restore,
    )
    ok = await send_command("xmit 0")
    # Restore mode first — radio may apply per-mode stored power on mode switch.
    # Restore power last so our explicit command always wins.
    if mode_to_restore is not None:
        await send_command(f"slice set {slice_to_restore} mode={mode_to_restore}")
    if rfpower_to_restore is not None:
        await send_command(f"transmit set rfpower={rfpower_to_restore}")
        # Update local state immediately so status poll reflects the restored power
        _flex_state["transmit"]["rfpower"] = str(rfpower_to_restore)
    await manager.broadcast({
        "type": "flexradio_update",
        "tune_active": False,
        "rfpower": str(rfpower_to_restore) if rfpower_to_restore is not None else None,
    })
    return ok


def get_state() -> dict:
    """Return a shallow copy of the current radio state."""
    return {
        "connected": _flex_state["connected"],
        "slices": {k: dict(v) for k, v in _flex_state["slices"].items()},
        "transmit": dict(_flex_state["transmit"]),
        "interlock": dict(_flex_state["interlock"]),
        "atu": dict(_flex_state["atu"]),
        "tune_active": _tune_active,
        "swr": _get_swr(),
        "updated_at": _flex_state["updated_at"],
        "ping_online": _ping_status,
        "ping_rtt_ms": _ping_rtt_ms,
    }


async def _get_settings() -> dict:
    """Return the primary radio's settings as a flat dict.

    Handles both the legacy single-radio format and the new multi-radio list
    format ({"radios": [...]}). Returns the first enabled radio, or the first
    radio if none are enabled, or {} if no radios exist.
    """
    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(Setting).where(Setting.key == "flexradio"))
            row = result.scalar_one_or_none()
            if not row:
                return {}
            data = json.loads(row.value)
            if "radios" not in data:
                return data  # legacy single-radio format
            radios = data["radios"]
            for r in radios:
                if r.get("enabled"):
                    return r
            return radios[0] if radios else {}
    except Exception as exc:
        logger.debug("FlexRadio settings read error: %s", exc)
        return {}


def _parse_kv(text: str) -> dict:
    """Parse key=value pairs from a SmartSDR status message body."""
    result = {}
    for m in re.finditer(r'(\w+)=([^\s]+)', text):
        result[m.group(1)] = m.group(2)
    return result


async def _ping_once(ip: str) -> tuple[bool, float | None]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "ping", "-c", "1", "-W", "2", ip,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        success = proc.returncode == 0
        match = re.search(r'time=(\d+\.?\d*)\s*ms', stdout.decode())
        rtt_ms = round(float(match.group(1)), 2) if match else None
        return success, rtt_ms
    except Exception:
        return False, None


async def _send_flexradio_down_notification(settings: dict):
    radio_name = settings.get("name", "FlexRadio")
    ip = settings.get("ip", "")
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    message = f"Radio '{radio_name}' ({ip}) is not responding to pings.\nTime: {timestamp}"
    title = f"Ham Shack Navigator — Radio Down: {radio_name}"
    try:
        async with AsyncSessionLocal() as db:
            notif_row = await db.execute(select(Setting).where(Setting.key == "notifications"))
            notif_row = notif_row.scalar_one_or_none()
            notif = json.loads(notif_row.value) if notif_row else {}

            if settings.get("notify_ntfy"):
                try:
                    from services.ntfy_service import _get_ntfy_configs, _publish
                    for cfg in await _get_ntfy_configs(db):
                        if not cfg.get("notify_flexradio_down", True):
                            continue
                        try:
                            await _publish(cfg, title, message, priority="high", tags="warning,radio")
                            logger.info("FlexRadio down ntfy sent to %s", cfg.get("topic"))
                        except Exception as e:
                            logger.error("FlexRadio down ntfy to %s failed: %s", cfg.get("topic"), e)
                except Exception as e:
                    logger.error("FlexRadio down ntfy error: %s", e)
            if settings.get("notify_smtp") and notif.get("flexradio_down_email", True):
                try:
                    from services.email_service import _get_smtp_config, _send_email
                    smtp = await _get_smtp_config(db)
                    if smtp and smtp.get("host"):
                        await _send_email(smtp, title, message)
                        logger.info("FlexRadio down email sent")
                except Exception as e:
                    logger.error("FlexRadio down email error: %s", e)
            if settings.get("notify_telegram") and notif.get("flexradio_down_telegram", True):
                try:
                    from services.telegram_service import _get_telegram_config, _send_message
                    cfg = await _get_telegram_config(db)
                    if cfg and cfg.get("enabled") and cfg.get("bot_token") and cfg.get("chat_id"):
                        await _send_message(cfg["bot_token"], cfg["chat_id"],
                                            f"<b>{title}</b>\n{message}")
                        logger.info("FlexRadio down Telegram sent")
                except Exception as e:
                    logger.error("FlexRadio down Telegram error: %s", e)
            if settings.get("notify_ifttt") and notif.get("flexradio_down_ifttt", True):
                try:
                    from services.ifttt_service import _get_ifttt_config, _post_event
                    cfg = await _get_ifttt_config(db)
                    if cfg and cfg.get("enabled") and cfg.get("webhook_key"):
                        event_name = cfg.get("event_name_threshold", "ham_shack_alert")
                        await _post_event(cfg["webhook_key"], event_name,
                                          f"Radio Down: {radio_name}", ip, timestamp)
                        logger.info("FlexRadio down IFTTT sent")
                except Exception as e:
                    logger.error("FlexRadio down IFTTT error: %s", e)
    except Exception as e:
        logger.error("FlexRadio down notification session error: %s", e)


async def _ping_loop():
    global _ping_status, _ping_rtt_ms
    _fail_streak = 0

    while True:
        settings = await _get_settings()
        ip = settings.get("ip", "").strip()
        enabled = settings.get("enabled", False)
        interval = max(5, int(settings.get("ping_interval_sec", 30)))

        if not enabled or not ip:
            _ping_status = None
            _ping_rtt_ms = None
            _fail_streak = 0
            await asyncio.sleep(30)
            continue

        if not settings.get("ping_enabled", True):
            _ping_status = None
            _ping_rtt_ms = None
            _fail_streak = 0
            await asyncio.sleep(interval)
            continue

        _ping_status, _ping_rtt_ms = await _ping_once(ip)

        if _ping_status:
            _fail_streak = 0
        else:
            _fail_streak += 1
            threshold = max(1, int(settings.get("notify_consecutive_failures", 3)))
            if _fail_streak >= threshold:
                any_notify = any(settings.get(k, False) for k in (
                    "notify_smtp", "notify_ntfy", "notify_telegram", "notify_ifttt"
                ))
                if any_notify:
                    await _send_flexradio_down_notification(settings)
                cooldown_sec = max(60, int(settings.get("notify_cooldown_min", 30)) * 60)
                _fail_streak = 0
                await asyncio.sleep(cooldown_sec)
                continue

        await asyncio.sleep(interval)


async def _flex_listener():
    global _flex_state
    fail_count = 0

    while True:
        settings = await _get_settings()
        ip = settings.get("ip", "").strip()
        enabled = settings.get("enabled", False)

        if not enabled or not ip:
            await asyncio.sleep(30)
            continue

        global _writer, _seq, _tune_active, _pre_tune_rfpower, _pre_tune_mode, _pre_tune_slice
        _seq = 1
        last_resub_time: float = 0.0

        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, FLEX_PORT),
                timeout=10,
            )
            _writer = writer
            logger.info("FlexRadio connected to %s:%d", ip, FLEX_PORT)
            fail_count = 0
            _flex_state["connected"] = True
            await manager.broadcast({"type": "flexradio_update"})

            # Identify as program client only — do NOT send "client gui", which
            # makes the radio create a Pi-owned slice.
            writer.write(f"C{_seq}|client program Ham-Shack-Navigator\n".encode())
            _seq += 1
            writer.write(f"C{_seq}|sub slice all\n".encode())
            _seq += 1
            writer.write(f"C{_seq}|sub tx all\n".encode())
            _seq += 1
            writer.write(f"C{_seq}|sub interlock all\n".encode())
            _seq += 1
            writer.write(f"C{_seq}|sub meter all\n".encode())
            _seq += 1
            writer.write(f"C{_seq}|sub atu all\n".encode())
            _seq += 1
            writer.write(f"C{_seq}|meter list\n".encode())
            _seq += 1
            await writer.drain()

            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), timeout=60.0)
                except asyncio.TimeoutError:
                    writer.write(f"C{_seq}|ping\n".encode())
                    _seq += 1
                    await writer.drain()
                    continue

                if not line:
                    logger.debug("FlexRadio: connection closed by radio")
                    break

                text = line.decode("utf-8", errors="ignore").strip()
                if not text:
                    continue

                # Periodic re-subscription to pick up SmartSDR-initiated rfpower changes.
                # The readline timeout never fires because meter M-lines arrive constantly,
                # so we track elapsed time here instead.
                if (time.monotonic() - last_resub_time) >= 10.0:
                    last_resub_time = time.monotonic()
                    writer.write(f"C{_seq}|sub tx all\n".encode())
                    _seq += 1
                    await writer.drain()

                # Status message format: S<handle>|<type> key=value ...
                if text.startswith("S"):
                    _, _, body = text.partition("|")
                    logger.debug("FlexRadio S: %s", body[:300])

                    # Slice status
                    m = re.match(r"slice\s+(\d+)\s+(.*)", body)
                    if m:
                        slice_idx = int(m.group(1))
                        kv = _parse_kv(m.group(2))
                        old_freq = _flex_state["slices"].get(slice_idx, {}).get("RF_frequency")
                        old_mode = _flex_state["slices"].get(slice_idx, {}).get("mode", "")

                        if slice_idx not in _flex_state["slices"]:
                            _flex_state["slices"][slice_idx] = {}
                        _flex_state["slices"][slice_idx].update(kv)
                        _flex_state["updated_at"] = datetime.now(timezone.utc).isoformat()

                        # Broadcast when primary slice frequency or mode changes
                        if slice_idx == 0:
                            new_freq = _flex_state["slices"][0].get("RF_frequency")
                            new_mode = _flex_state["slices"][0].get("mode", "")
                            freq_changed = new_freq and new_freq != old_freq
                            mode_changed = new_mode != old_mode
                            if freq_changed or mode_changed:
                                await manager.broadcast({
                                    "type": "flexradio_update",
                                    "freq": new_freq,
                                    "mode": new_mode,
                                })

                    # Transmit status
                    m = re.match(r"transmit\s+(.*)", body)
                    if m:
                        kv = _parse_kv(m.group(1))
                        logger.info("FlexRadio transmit push: %s", kv)
                        # Grace period: the radio sends the pre-change state dump
                        # immediately after receiving a transmit set command, before
                        # applying the change.  Discard rfpower from that dump so it
                        # cannot overwrite the value we just commanded.
                        if "rfpower" in kv and _rfpower_set_to is not None:
                            age = time.monotonic() - _rfpower_set_at
                            if age < 2.0 and kv["rfpower"] != _rfpower_set_to:
                                logger.info(
                                    "FlexRadio rfpower push %s dropped (grace %0.2fs, expecting %s)",
                                    kv["rfpower"], age, _rfpower_set_to,
                                )
                                kv = {k: v for k, v in kv.items() if k != "rfpower"}
                        old_power = _flex_state["transmit"].get("rfpower")
                        _flex_state["transmit"].update(kv)
                        _flex_state["updated_at"] = datetime.now(timezone.utc).isoformat()
                        if "rfpower" in kv and kv["rfpower"] != old_power:
                            await manager.broadcast({
                                "type": "flexradio_update",
                                "rfpower": kv["rfpower"],
                            })

                    # Interlock status (PTT / TX state)
                    m = re.match(r"interlock\s+(.*)", body)
                    if m:
                        kv = _parse_kv(m.group(1))
                        if "state" in kv:
                            old_ilock = _flex_state["interlock"].get("state")
                            _flex_state["interlock"].update(kv)
                            _flex_state["updated_at"] = datetime.now(timezone.utc).isoformat()
                            if kv["state"] != old_ilock:
                                await manager.broadcast({
                                    "type": "flexradio_update",
                                    "interlock_state": kv["state"],
                                })
                            # If radio dropped to READY while we had tune active, clear it
                            if kv["state"] == "READY" and _tune_active:
                                _tune_active = False
                                _pre_tune_rfpower = None
                                _pre_tune_mode = None
                                await manager.broadcast({"type": "flexradio_update", "tune_active": False})

                    # ATU status
                    m = re.match(r"atu\s+(.*)", body)
                    if m:
                        kv = _parse_kv(m.group(1))
                        if "atu_enabled" in kv:
                            old_atu = _flex_state["atu"].get("atu_enabled")
                            _flex_state["atu"].update(kv)
                            _flex_state["updated_at"] = datetime.now(timezone.utc).isoformat()
                            if kv["atu_enabled"] != old_atu:
                                await manager.broadcast({
                                    "type": "flexradio_update",
                                    "atu_enabled": kv["atu_enabled"],
                                })

                    # Meter definition: S<h>|meter <id>.<key>=<val>#...
                    m = re.match(r"meter\s+(\d+)\.", body)
                    if m:
                        meter_id = int(m.group(1))
                        nam = re.search(r'\.nam=([^#\s]+)', body)
                        if nam:
                            _flex_state["meter_names"][meter_id] = nam.group(1)
                            logger.debug("FlexRadio meter %d = %s", meter_id, nam.group(1))

                # Meter update: M<handle>|<id>=<value> ...
                if text.startswith("M"):
                    _, _, body = text.partition("|")
                    old_swr = _get_swr()
                    for mv in re.finditer(r'(\d+)=(-?[\d.]+)', body):
                        _flex_state["meters"][int(mv.group(1))] = float(mv.group(2))
                    new_swr = _get_swr()
                    if new_swr is not None and new_swr != old_swr:
                        await manager.broadcast({
                            "type": "flexradio_update",
                            "swr": new_swr,
                        })

                # Command response: R<seq>|<code>|<data>
                if text.startswith("R"):
                    parts = text.split("|", 2)
                    if len(parts) == 3:
                        resp_seq_str = parts[0][1:]
                        resp_seq = int(resp_seq_str) if resp_seq_str.isdigit() else -1
                        code = parts[1]
                        data = parts[2]

                        if code != "0":
                            logger.warning("FlexRadio command R%s error %s: %s", resp_seq, code, data.strip())

                        # Meter list names
                        if code == "0" and data:
                            for nm in re.finditer(r'(\d+)\.name=([^,\s]+)', data):
                                _flex_state["meter_names"][int(nm.group(1))] = nm.group(2)

        except Exception as exc:
            fail_count += 1
            log = logger.warning if fail_count <= 3 else logger.debug
            log("FlexRadio connection error (attempt %d, %s): %s", fail_count, ip, exc)

        finally:
            _writer = None
            if _flex_state["connected"]:
                _flex_state["connected"] = False
                asyncio.create_task(manager.broadcast({"type": "flexradio_update"}))
            else:
                _flex_state["connected"] = False
            if _tune_active:
                _tune_active = False
                _pre_tune_rfpower = None
                _pre_tune_mode = None

        delay = min(10 * (3 ** max(0, fail_count - 1)), 30)
        await asyncio.sleep(delay)


def start_listener():
    """Start (or restart) the background FlexRadio listener and ping tasks."""
    global _flex_task, _ping_task
    if _flex_task is None or _flex_task.done():
        _flex_task = asyncio.create_task(_flex_listener())
        logger.info("FlexRadio listener task created")
    if _ping_task is None or _ping_task.done():
        _ping_task = asyncio.create_task(_ping_loop())
        logger.info("FlexRadio ping task created")


def stop_listener():
    """Cancel the background FlexRadio listener and ping tasks."""
    global _flex_task, _ping_task, _ping_status
    if _flex_task and not _flex_task.done():
        _flex_task.cancel()
        _flex_task = None
    if _ping_task and not _ping_task.done():
        _ping_task.cancel()
        _ping_task = None
    _ping_status = None
