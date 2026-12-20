#!/usr/bin/env python3
from __future__ import annotations

import cmath
import json
import math
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

CONFIG_DIR = Path.home() / ".config" / "pw-eq"
PROFILES_DIR = CONFIG_DIR / "profiles"
ACTIVE_CONF = CONFIG_DIR / "active.conf"
STATE_FILE = CONFIG_DIR / "state.json"
SERVICE_NAME = "pw-eq.service"
SERVICE_FILE = Path.home() / ".config" / "systemd" / "user" / SERVICE_NAME

EQ_INPUT_NODE = "effect_input.pw_eq_smart"
EQ_OUTPUT_NODE = "effect_output.pw_eq"

FILTER_MAP = {
    "PK": "bq_peaking",
    "PEQ": "bq_peaking",
    "MODAL": "bq_peaking",
    "LS": "bq_lowshelf",
    "LSQ": "bq_lowshelf",
    "LSC": "bq_lowshelf",
    "LSCQ": "bq_lowshelf",
    "HS": "bq_highshelf",
    "HSQ": "bq_highshelf",
    "HSC": "bq_highshelf",
    "HSCQ": "bq_highshelf",
    "LP": "bq_lowpass",
    "LPQ": "bq_lowpass",
    "HP": "bq_highpass",
    "HPQ": "bq_highpass",
    "BP": "bq_bandpass",
    "NO": "bq_notch",
    "AP": "bq_allpass",
}
NO_GAIN_TYPES = {"bq_lowpass", "bq_highpass", "bq_bandpass", "bq_notch", "bq_allpass"}

_PREAMP_RE = re.compile(r"^\s*Preamp\s*:\s*([+-]?\d+(?:[.,]\d+)?)\s*(?:dB)?", re.I)
_FILTER_RE = re.compile(r"^(\s*Filter(?:\s+\d+)?\s*:\s*)(ON|OFF)(\s+([A-Za-z0-9_]+)\s*(.*))$", re.I)
_FC_RE = re.compile(r"\bFc\s+([+-]?\d+(?:[.,]\d+)?)\s*(?:Hz)?", re.I)
_GAIN_RE = re.compile(r"\bGain\s+([+-]?\d+(?:[.,]\d+)?)\s*(?:dB)?", re.I)
_Q_RE = re.compile(r"\bQ\s+([+-]?\d+(?:[.,]\d+)?)", re.I)
_BW_RE = re.compile(r"\bBW\s*Oct\s+([+-]?\d+(?:[.,]\d+)?)", re.I)
_S_RE = re.compile(r"\bS\s+([+-]?\d+(?:[.,]\d+)?)", re.I)


@dataclass
class EQBand:
    enabled: bool
    raw_type: str
    pw_type: str
    freq: float
    gain: float = 0.0
    q: float = 0.7071


@dataclass
class EQProfile:
    name: str
    preamp: float = 0.0
    bands: List[EQBand] = field(default_factory=list)
    raw_text: str = ""
    warnings: List[str] = field(default_factory=list)


def is_eq_node(node_name: str) -> bool:
    return node_name == EQ_INPUT_NODE


def ensure_dirs() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)


def sanitize_profile_name(name: str) -> str:
    clean = re.sub(r"[/\\\x00]+", "_", name).strip().lstrip(".")
    if not clean:
        raise ValueError("Invalid profile name.")
    return clean


def _num(s: str) -> float:
    s = s.strip()
    if re.match(r"^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$", s):
        return float(s.replace(",", ""))
    return float(s.replace(",", "."))


def _fmt(v: float) -> str:
    txt = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if txt in ("-0", "") else txt


def _bw_to_q(bw: float) -> float:
    p = 2.0 ** max(bw, 0.01)
    return math.sqrt(p) / (p - 1.0)


def _slope_to_q(slope: float, gain_db: float) -> float:
    slope = max(min(slope, 10.0), 0.05)
    a = 10.0 ** (gain_db / 40.0)
    inner = (a + 1.0 / a) * (1.0 / slope - 1.0) + 2.0
    return 0.7071 if inner <= 0.01 else 1.0 / math.sqrt(inner)


def _parse_filter_line(line: str) -> Tuple[Optional[re.Match], Optional[EQBand], Optional[str]]:
    fm = _FILTER_RE.match(line)
    if not fm:
        return None, None, None

    enabled = fm.group(2).upper() == "ON"
    raw_type = fm.group(4).upper()
    rest = re.sub(r"^\s*\d+\s*dB\b", "", fm.group(5), flags=re.I)

    pw_type = FILTER_MAP.get(raw_type)
    if not pw_type:
        return fm, None, f"Unsupported '{raw_type}'"

    fc_m = _FC_RE.search(rest)
    if not fc_m:
        return fm, None, "Missing Fc"

    freq = _num(fc_m.group(1))
    gm = _GAIN_RE.search(rest)
    gain = _num(gm.group(1)) if gm else 0.0

    if qm := _Q_RE.search(rest):
        q = _num(qm.group(1))
    elif bm := _BW_RE.search(rest):
        q = _bw_to_q(_num(bm.group(1)))
    elif (sm := _S_RE.search(rest)) and pw_type in ("bq_lowshelf", "bq_highshelf"):
        q = _slope_to_q(_num(sm.group(1)), gain)
    elif pw_type in NO_GAIN_TYPES or pw_type in ("bq_lowshelf", "bq_highshelf"):
        q = 0.7071
    else:
        q = 1.0

    return fm, EQBand(enabled, raw_type, pw_type, freq, gain, max(q, 0.05)), None


def parse_eq_text(text: str, name: str = "Untitled") -> EQProfile:
    profile = EQProfile(name=name, raw_text=text)
    for idx, line in enumerate(text.splitlines()):
        st = line.strip()
        if not st or st.startswith(("#", ";")):
            continue
        if pm := _PREAMP_RE.match(st):
            profile.preamp = _num(pm.group(1))
            continue
        _, band, err = _parse_filter_line(st)
        if err:
            profile.warnings.append(f"Line {idx + 1}: {err}")
        elif band:
            profile.bands.append(band)
    return profile


def update_preamp_in_text(text: str, preamp: float) -> str:
    lines = text.splitlines()
    new_line = f"Preamp: {_fmt(preamp)} dB"
    last_idx = -1
    for i, line in enumerate(lines):
        if _PREAMP_RE.match(line.strip()):
            last_idx = i
    if last_idx >= 0:
        lines[last_idx] = new_line
    else:
        lines.insert(0, new_line)
    return "\n".join(lines) + "\n"


def toggle_band_in_text(text: str, band_index: int, enabled: bool) -> str:
    lines = text.splitlines()
    current_band = 0
    for i, line in enumerate(lines):
        st = line.strip()
        if not st or st.startswith(("#", ";")) or _PREAMP_RE.match(st):
            continue
        fm, band, _ = _parse_filter_line(line)
        if band and fm:
            if current_band == band_index:
                lines[i] = f"{fm.group(1)}{'ON' if enabled else 'OFF'}{fm.group(3)}"
                break
            current_band += 1
    return "\n".join(lines) + "\n"


def _biquad_coeffs(pw_type: str, freq: float, gain: float, q: float, fs: float = 48000.0):
    freq = max(1.0, min(freq, fs / 2.0 - 1.0))
    q = max(q, 0.05)
    w0 = 2.0 * math.pi * freq / fs
    cw = math.cos(w0)
    sw = math.sin(w0)
    alpha = sw / (2.0 * q)
    a = 10.0 ** (gain / 40.0)

    if pw_type == "bq_peaking":
        return (1 + alpha * a, -2 * cw, 1 - alpha * a, 1 + alpha / a, -2 * cw, 1 - alpha / a)
    if pw_type == "bq_lowshelf":
        k = 2.0 * math.sqrt(a) * alpha
        return (
            a * ((a + 1) - (a - 1) * cw + k),
            2 * a * ((a - 1) - (a + 1) * cw),
            a * ((a + 1) - (a - 1) * cw - k),
            (a + 1) + (a - 1) * cw + k,
            -2 * ((a - 1) + (a + 1) * cw),
            (a + 1) + (a - 1) * cw - k,
        )
    if pw_type == "bq_highshelf":
        k = 2.0 * math.sqrt(a) * alpha
        return (
            a * ((a + 1) + (a - 1) * cw + k),
            -2 * a * ((a - 1) + (a + 1) * cw),
            a * ((a + 1) + (a - 1) * cw - k),
            (a + 1) - (a - 1) * cw + k,
            2 * ((a - 1) - (a + 1) * cw),
            (a + 1) - (a - 1) * cw - k,
        )
    if pw_type == "bq_lowpass":
        return ((1 - cw) / 2, 1 - cw, (1 - cw) / 2, 1 + alpha, -2 * cw, 1 - alpha)
    if pw_type == "bq_highpass":
        return ((1 + cw) / 2, -(1 + cw), (1 + cw) / 2, 1 + alpha, -2 * cw, 1 - alpha)
    if pw_type == "bq_bandpass":
        return (alpha, 0.0, -alpha, 1 + alpha, -2 * cw, 1 - alpha)
    if pw_type == "bq_notch":
        return (1.0, -2 * cw, 1.0, 1 + alpha, -2 * cw, 1 - alpha)
    if pw_type == "bq_allpass":
        return (1 - alpha, -2 * cw, 1 + alpha, 1 + alpha, -2 * cw, 1 - alpha)
    return (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def compute_response_curve(profile: EQProfile, n_points: int = 200, fs: float = 48000.0):
    freqs = [20.0 * ((20000.0 / 20.0) ** (i / (n_points - 1))) for i in range(n_points)]
    raw_db = [0.0] * n_points
    for b in profile.bands:
        if not b.enabled:
            continue
        b0, b1, b2, a0, a1, a2 = _biquad_coeffs(b.pw_type, b.freq, b.gain, b.q, fs)
        for i, f in enumerate(freqs):
            z1 = cmath.exp(-1j * (2.0 * math.pi * f / fs))
            z2 = z1 * z1
            den = a0 + a1 * z1 + a2 * z2
            mag = abs((b0 + b1 * z1 + b2 * z2) / den) if abs(den) > 1e-12 else 1.0
            raw_db[i] += 20.0 * math.log10(max(mag, 1e-12))
    total_db = [v + profile.preamp for v in raw_db]
    return freqs, raw_db, total_db


def recommended_preamp(profile: EQProfile) -> float:
    _, raw_db, _ = compute_response_curve(profile, n_points=300)
    peak = max(raw_db) if raw_db else 0.0
    return round(-max(0.0, peak), 2)


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def generate_pipewire_conf(profile: EQProfile, target_node: str = "", smart_filter: bool = True) -> str:
    fl = []
    if abs(profile.preamp) > 1e-4:
        fl.append(
            f"                                {{ type = bq_highshelf, freq = 0, gain = {_fmt(profile.preamp)}, q = 1.0 }}"
        )
    for b in profile.bands:
        if not b.enabled:
            continue
        if b.pw_type in NO_GAIN_TYPES:
            fl.append(
                f"                                {{ type = {b.pw_type}, freq = {_fmt(b.freq)}, q = {_fmt(b.q)} }}"
            )
        else:
            fl.append(
                f"                                {{ type = {b.pw_type}, freq = {_fmt(b.freq)}, gain = {_fmt(b.gain)}, q = {_fmt(b.q)} }}"
            )

    desc = _esc(f"Parametric EQ ({profile.name})")
    if smart_filter:
        smart = '                filter.smart      = true\n                filter.smart.name = "pw_eq"\n'
        if target_node:
            smart += f'                filter.smart.target = {{ node.name = "{_esc(target_node)}" }}\n'
        tgt = ""
    else:
        smart = ""
        tgt = f'                target.object = "{_esc(target_node)}"\n' if target_node else ""

    return f"""# Auto-generated by pw-eq
context.properties = {{ log.level = 0 }}
context.spa-libs = {{
    audio.convert.* = audioconvert/libspa-audioconvert
    support.*       = support/libspa-support
}}
context.modules = [
    {{ name = libpipewire-module-rt args = {{ nice.level = -11 }} flags = [ ifexists nofail ] }}
    {{ name = libpipewire-module-protocol-native }}
    {{ name = libpipewire-module-client-node }}
    {{ name = libpipewire-module-adapter }}
    {{ name = libpipewire-module-filter-chain
        args = {{
            node.description = "{desc}"
            media.name       = "{desc}"
            filter.graph = {{
                nodes = [
                    {{
                        type = builtin name = eq label = param_eq
                        config = {{
                            filters = [
{chr(10).join(fl)}
                            ]
                        }}
                    }}
                ]
                links = []
            }}
            audio.channels = 2
            audio.position = [ FL FR ]
            capture.props = {{
                node.name    = "{EQ_INPUT_NODE}"
                node.virtual = true
                media.class  = Audio/Sink
{smart}            }}
            playback.props = {{
                node.name    = "{EQ_OUTPUT_NODE}"
                node.passive = true
{tgt}            }}
        }}
    }}
]
"""


def load_state() -> dict:
    ensure_dirs()
    state = {
        "active_profile": "",
        "target_node": "",
        "smart_filter": True,
        "prev_default_sink": "",
        "prev_configured_sink": "",
    }
    if STATE_FILE.exists():
        try:
            state.update(json.loads(STATE_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return state


def save_state(state: dict) -> None:
    ensure_dirs()
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def list_profiles() -> List[str]:
    ensure_dirs()
    return sorted(p.stem for p in PROFILES_DIR.glob("*.txt"))


def get_profile_path(name: str) -> Path:
    return PROFILES_DIR / f"{sanitize_profile_name(name)}.txt"


def load_profile(name: str) -> EQProfile:
    clean = sanitize_profile_name(name)
    path = PROFILES_DIR / f"{clean}.txt"
    return parse_eq_text(path.read_text(encoding="utf-8"), name=clean)


def save_profile_text(name: str, text: str) -> str:
    ensure_dirs()
    clean = sanitize_profile_name(name)
    path = PROFILES_DIR / f"{clean}.txt"
    path.write_text(text, encoding="utf-8")
    return clean


def delete_profile(name: str) -> None:
    path = get_profile_path(name)
    if path.exists():
        path.unlink()


def _run(cmd: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def get_pw_sinks_and_defaults() -> Tuple[List[dict], str, str]:
    res = _run(["pw-dump"])
    if res.returncode != 0 or not res.stdout.strip():
        return [], "", ""
    try:
        objs = json.loads(res.stdout)
    except Exception:
        return [], "", ""

    sinks, default_sink, configured_sink = [], "", ""
    for obj in objs:
        t = obj.get("type")
        if t == "PipeWire:Interface:Node":
            props = obj.get("info", {}).get("props", {})
            if props.get("media.class") == "Audio/Sink":
                nn = props.get("node.name", "")
                sinks.append({
                    "id": obj.get("id"),
                    "name": nn,
                    "description": props.get("node.description") or props.get("node.nick") or nn,
                })
        elif t == "PipeWire:Interface:Metadata" and obj.get("props", {}).get("metadata.name") == "default":
            for entry in obj.get("metadata", []):
                val = entry.get("value")
                if isinstance(val, str):
                    try:
                        val = json.loads(val)
                    except Exception:
                        val = {}
                if isinstance(val, dict):
                    if entry.get("key") == "default.audio.sink":
                        default_sink = val.get("name", "")
                    elif entry.get("key") == "default.configured.audio.sink":
                        configured_sink = val.get("name", "")
    return sinks, default_sink, configured_sink


def _restore_hardware_default(state: dict) -> None:
    sinks, cur_default, _ = get_pw_sinks_and_defaults()
    if cur_default and not is_eq_node(cur_default):
        return
    for cand in (state.get("prev_configured_sink", ""), state.get("prev_default_sink", "")):
        if cand and not is_eq_node(cand):
            for s in sinks:
                if s["name"] == cand:
                    _run(["wpctl", "set-default", str(s["id"])])
                    return
    _run(["wpctl", "clear-default"])


def is_eq_running() -> bool:
    res = _run(["systemctl", "--user", "is-active", SERVICE_NAME])
    return res.returncode == 0 and res.stdout.strip() == "active"


def ensure_systemd_unit() -> None:
    SERVICE_FILE.parent.mkdir(parents=True, exist_ok=True)
    pw_bin = shutil.which("pipewire") or "/usr/bin/pipewire"
    unit = f"""[Unit]
Description=PipeWire Native Parametric EQ (pw-eq)
After=pipewire.service wireplumber.service
Wants=pipewire.service wireplumber.service
PartOf=pipewire.service

[Service]
Type=simple
ExecStart={pw_bin} -c %h/.config/pw-eq/active.conf
Restart=on-failure
RestartSec=1

[Install]
WantedBy=pipewire.service
"""
    if not SERVICE_FILE.exists() or SERVICE_FILE.read_text(encoding="utf-8") != unit:
        SERVICE_FILE.write_text(unit, encoding="utf-8")
        _run(["systemctl", "--user", "daemon-reload"])


def apply_profile(profile_name: str) -> Tuple[bool, str]:
    ensure_dirs()
    ensure_systemd_unit()
    state = load_state()
    use_smart = state.get("smart_filter", True)

    prof = load_profile(profile_name)
    if not prof.bands and abs(prof.preamp) < 1e-4:
        return False, f"Profile '{prof.name}' has no active EQ bands."

    _, cur_def, cur_cfg = get_pw_sinks_and_defaults()
    if cur_def and not is_eq_node(cur_def):
        state["prev_default_sink"] = cur_def
    state["prev_configured_sink"] = cur_cfg if (cur_cfg and not is_eq_node(cur_cfg)) else ""

    conf = generate_pipewire_conf(prof, state.get("target_node", ""), use_smart)
    ACTIVE_CONF.write_text(conf, encoding="utf-8")
    state["active_profile"] = prof.name
    save_state(state)

    if use_smart:
        _restore_hardware_default(state)
    _run(["systemctl", "--user", "enable", SERVICE_NAME])

    res = _run(["systemctl", "--user", "restart", SERVICE_NAME])
    if res.returncode != 0:
        return False, f"Failed to start {SERVICE_NAME}: {res.stderr.strip()}"

    eq_id = None
    for _ in range(20):
        sinks_now, _, _ = get_pw_sinks_and_defaults()
        for s in sinks_now:
            if s["name"] == EQ_INPUT_NODE:
                eq_id = s["id"]
                break
        if eq_id is not None:
            break
        time.sleep(0.15)

    if eq_id is not None:
        _run(["wpctl", "set-mute", str(eq_id), "0"])
        _run(["wpctl", "set-volume", str(eq_id), "1.0"])
        if not use_smart:
            _run(["wpctl", "set-default", str(eq_id)])

    active_bands = sum(1 for b in prof.bands if b.enabled)
    return True, f"Applied '{prof.name}' ({active_bands} active bands)"


def stop_eq() -> Tuple[bool, str]:
    state = load_state()
    _run(["systemctl", "--user", "stop", SERVICE_NAME])
    _run(["systemctl", "--user", "disable", SERVICE_NAME])
    _restore_hardware_default(state)
    return True, "Parametric EQ disabled (bypassed)."
