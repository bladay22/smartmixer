import asyncio
import json
import re
import threading
import time
import webbrowser
from pathlib import Path

import comtypes
from comtypes import CLSCTX_ALL
from fastapi import FastAPI, File, UploadFile
from fastapi.responses import FileResponse
from PIL import Image, ImageDraw
import psutil
import pystray
from pycaw.constants import EDataFlow
from pycaw.pycaw import (
    AudioUtilities,
    IAudioSessionControl2,
    IAudioSessionManager2,
    ISimpleAudioVolume,
)
import uvicorn
import winsdk.windows.media.control as wmc

BASE_DIR = Path(__file__).resolve().parent
RULES_PATH = BASE_DIR / "rules.json"
WEB_INDEX = BASE_DIR / "web" / "index.html"
HOST = "127.0.0.1"
PORT = 8765

EXE_SKIP_TOKENS = (
    "unins",
    "crash",
    "setup",
    "vc_redist",
    "dxsetup",
    "ueprereq",
    "eac_",
    "be_service",
)

state_lock = threading.Lock()
stop_event = threading.Event()

live_state = {
    "matched_rule": None,
    "flags": {
        "media_active": False,
        "media_source_id": None,
        "media_exe": None,
        "discord_call": False,
        "discord_mic_active": False,
        "game_active": False,
        "active_game_exe": None,
    },
    "sessions": [],
    "applied_volumes": {},
    "last_error": None,
}


def load_config() -> dict:
    with RULES_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: dict) -> None:
    tmp_path = RULES_PATH.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    tmp_path.replace(RULES_PATH)


def evaluate_rule(cfg: dict, flags: dict) -> dict | None:
    rules = sorted(cfg.get("rules", []), key=lambda r: r.get("priority", 0), reverse=True)
    for rule in rules:
        conds = rule.get("when", {})
        if all(flags.get(k) is v for k, v in conds.items()):
            return rule
    return None


def extract_library_paths_from_vdf(vdf_text: str) -> list[Path]:
    paths: list[Path] = []
    for match in re.finditer(r'"path"\s*"([^"]+)"', vdf_text):
        raw = match.group(1).replace("\\\\", "\\")
        p = Path(raw)
        if p not in paths:
            paths.append(p)
    return paths


def scan_steam_exes_from_vdf_text(
    vdf_text: str, max_depth: int = 3
) -> tuple[list[str], list[str]]:
    libs = extract_library_paths_from_vdf(vdf_text)
    found_exes: set[str] = set()
    scanned_libs: list[str] = []

    for lib in libs:
        common_dir = lib / "steamapps" / "common"
        if not common_dir.is_dir():
            continue
        scanned_libs.append(str(common_dir))
        for exe_path in common_dir.rglob("*.exe"):
            try:
                rel_parts = exe_path.relative_to(common_dir).parts
            except ValueError:
                continue
            if len(rel_parts) > max_depth + 1:
                continue
            name = exe_path.name.lower()
            if any(tok in name for tok in EXE_SKIP_TOKENS):
                continue
            found_exes.add(name)

    return scanned_libs, sorted(found_exes)


def resolve_media_exe(
    source_id: str | None, aliases: dict[str, str], session_exes: set[str]
) -> str | None:
    if not source_id:
        return None
    low = source_id.lower()

    for key, exe in aliases.items():
        exe_low = exe.lower()
        if key.lower() in low or exe_low in low:
            return exe_low

    for exe in session_exes:
        stem = exe[:-4] if exe.endswith(".exe") else exe
        if exe in low or (len(stem) > 2 and stem in low):
            return exe

    if "spotify" in low:
        return "spotify.exe"
    return None


async def _read_smtc_async() -> tuple[bool, str | None]:
    mgr = await wmc.GlobalSystemMediaTransportControlsSessionManager.request_async()
    if mgr is None:
        return False, None

    session = mgr.get_current_session()
    candidates = [session] if session is not None else []
    for s in mgr.get_sessions():
        if s not in candidates:
            candidates.append(s)

    for s in candidates:
        if s is None:
            continue
        info = s.get_playback_info()
        # 4 == PlaybackStatus.Playing
        if info is not None and int(info.playback_status) == 4:
            return True, s.source_app_user_model_id
    return False, None


def get_smtc_media_state() -> tuple[bool, str | None]:
    try:
        return asyncio.run(_read_smtc_async())
    except Exception:
        return False, None


def is_process_using_mic(target_exes: set[str] = {"discord.exe"}) -> bool:
    """Returns True if any matching executable has an active microphone capture session."""
    enumerator = AudioUtilities.GetDeviceEnumerator()
    collection = enumerator.EnumAudioEndpoints(EDataFlow.eCapture.value, 1)
    count = collection.GetCount()

    for i in range(count):
        device = collection.Item(i)
        try:
            mgr_ptr = device.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None)
            mgr = mgr_ptr.QueryInterface(IAudioSessionManager2)
            session_enum = mgr.GetSessionEnumerator()
            session_count = session_enum.GetCount()

            for j in range(session_count):
                ctl = session_enum.GetSession(j)
                ctl2 = ctl.QueryInterface(IAudioSessionControl2)
                if ctl2.GetState() != 1:
                    continue
                pid = ctl2.GetProcessId()
                if not pid:
                    continue
                try:
                    if psutil.Process(pid).name().lower() in target_exes:
                        return True
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        except Exception:
            continue
    return False


def make_tray_icon() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (20, 24, 32, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((8, 8, 56, 56), radius=14, fill=(45, 125, 246, 255))
    draw.rectangle((18, 34, 24, 48), fill=(255, 255, 255, 255))
    draw.rectangle((29, 22, 35, 48), fill=(255, 255, 255, 255))
    draw.rectangle((40, 14, 46, 48), fill=(255, 255, 255, 255))
    return img


def audio_worker() -> None:
    comtypes.CoInitialize()
    last_discord_mic_ts = 0.0

    try:
        while not stop_event.is_set():
            poll_s = 0.4
            try:
                cfg = load_config()
                poll_s = max(0.15, float(cfg.get("poll_interval_ms", 400)) / 1000.0)
                hold_s = float(cfg.get("discord_hold_seconds", 4.0))
                game_exes = {e.lower() for e in cfg.get("game_executables", [])}
                aliases = cfg.get("app_aliases", {})

                sessions = AudioUtilities.GetAllSessions()
                session_map: dict[str, list] = {}
                session_rows = []
                active_game_exe = None
                fallback_media_exe = None

                for s in sessions:
                    if not s.Process:
                        continue
                    try:
                        exe = s.Process.name().lower()
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        continue

                    is_active = getattr(s, "State", 0) == 1
                    vol_iface = s._ctl.QueryInterface(ISimpleAudioVolume)
                    current_vol = round(vol_iface.GetMasterVolume() * 100)

                    session_map.setdefault(exe, []).append(vol_iface)
                    session_rows.append({"exe": exe, "active": is_active, "volume": current_vol})

                    if exe in game_exes and is_active and active_game_exe is None:
                        active_game_exe = exe
                    if exe == "spotify.exe" and is_active and fallback_media_exe is None:
                        fallback_media_exe = exe

                smtc_playing, smtc_source_id = get_smtc_media_state()
                media_exe = resolve_media_exe(smtc_source_id, aliases, set(session_map.keys()))
                if not media_exe and fallback_media_exe:
                    media_exe = fallback_media_exe

                media_active = bool(smtc_playing or fallback_media_exe)

                discord_mic_active = is_process_using_mic({"discord.exe"})
                now = time.monotonic()
                if discord_mic_active:
                    last_discord_mic_ts = now
                discord_call = discord_mic_active or (
                    last_discord_mic_ts > 0.0 and (now - last_discord_mic_ts) <= hold_s
                )

                flags = {
                    "media_active": media_active,
                    "media_source_id": smtc_source_id,
                    "media_exe": media_exe,
                    "discord_call": discord_call,
                    "discord_mic_active": discord_mic_active,
                    "game_active": active_game_exe is not None,
                    "active_game_exe": active_game_exe,
                }

                matched = evaluate_rule(cfg, flags)
                applied = {}

                if not cfg.get("paused", False) and matched:
                    raw_targets = matched.get("volumes", {})
                    targets = {}
                    for key, pct in raw_targets.items():
                        if key == "__game__":
                            exe_target = active_game_exe
                        elif key == "__media__":
                            exe_target = media_exe
                        else:
                            exe_target = key.lower()
                        if exe_target:
                            targets[exe_target] = max(0.0, min(1.0, float(pct) / 100.0))

                    for exe, level in targets.items():
                        for vol_iface in session_map.get(exe, []):
                            vol_iface.SetMasterVolume(level, None)
                            applied[exe] = round(level * 100)

                with state_lock:
                    live_state["matched_rule"] = matched["name"] if matched else None
                    live_state["flags"] = flags
                    live_state["sessions"] = session_rows
                    live_state["applied_volumes"] = applied
                    live_state["last_error"] = None

            except Exception as exc:
                with state_lock:
                    live_state["last_error"] = str(exc)

            stop_event.wait(poll_s)
    finally:
        comtypes.CoUninitialize()


api = FastAPI(title="SmartMix Local API")


@api.get("/")
def dashboard():
    return FileResponse(WEB_INDEX)


@api.get("/api/config")
def get_config():
    return load_config()


@api.put("/api/config")
def put_config(cfg: dict):
    save_config(cfg)
    return {"ok": True}


@api.post("/api/steam/scan-vdf")
async def scan_steam_vdf(file: UploadFile = File(...)):
    raw_bytes = await file.read()
    vdf_text = raw_bytes.decode("utf-8", errors="replace")
    scanned_libs, found_exes = scan_steam_exes_from_vdf_text(vdf_text)

    cfg = load_config()
    existing = {e.lower() for e in cfg.get("game_executables", [])}
    added = [exe for exe in found_exes if exe not in existing]
    cfg["game_executables"] = sorted(existing | set(found_exes))
    save_config(cfg)

    return {
        "ok": True,
        "libraries_scanned": scanned_libs,
        "added_count": len(added),
        "total_executables": len(cfg["game_executables"]),
    }


@api.get("/api/state")
def get_state():
    with state_lock:
        return dict(live_state)


def run_server() -> None:
    config = uvicorn.Config(api, host=HOST, port=PORT, log_level="warning")
    server = uvicorn.Server(config)
    server.run()


def run_tray() -> None:
    def open_ui(icon, item):
        webbrowser.open(f"http://{HOST}:{PORT}")

    def toggle_pause(icon, item):
        cfg = load_config()
        cfg["paused"] = not cfg.get("paused", False)
        save_config(cfg)

    def quit_app(icon, item):
        stop_event.set()
        icon.stop()

    tray = pystray.Icon(
        "SmartMix",
        make_tray_icon(),
        "SmartMix Auto-Mixer",
        menu=pystray.Menu(
            pystray.MenuItem("Open Dashboard", open_ui, default=True),
            pystray.MenuItem(
                "Pause Auto-Mix",
                toggle_pause,
                checked=lambda item: load_config().get("paused", False),
            ),
            pystray.MenuItem("Quit", quit_app),
        ),
    )
    tray.run()


def main() -> None:
    if not RULES_PATH.exists():
        save_config({
            "paused": False,
            "poll_interval_ms": 400,
            "discord_hold_seconds": 4.0,
            "app_aliases": {},
            "game_executables": [],
            "rules": [],
        })

    threading.Thread(target=audio_worker, daemon=True).start()
    threading.Thread(target=run_server, daemon=True).start()
    run_tray()


if __name__ == "__main__":
    main()