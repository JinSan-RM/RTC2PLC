"""Equipment profile selection. The active mode stays fixed for the process lifetime."""
from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

INTEGRATED = "integrated"
PLC = "plc"
LABELS = {INTEGRATED: "일체형", PLC: "분리형"}
PREFERENCE = Path(__file__).with_name("equipment_mode.json")


def validate(mode):
    if mode not in LABELS:
        raise ValueError(f"지원하지 않는 장비 유형입니다. {mode}")
    return mode


def is_integrated(app):
    # Older camera tools have no equipment selector and use the PLC pipeline.
    return getattr(app, "equipment_mode", PLC) == INTEGRATED


def config_path(mode, base):
    base = Path(base)
    return base if validate(mode) == INTEGRATED else base.with_name("config_plc.json")


def preferred_mode(path=PREFERENCE):
    try:
        return validate(json.loads(Path(path).read_text(encoding="utf-8"))["mode"])
    except (OSError, ValueError, KeyError, TypeError):
        return INTEGRATED


def save_json(path, values):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(values, indent=4, ensure_ascii=False)
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            os.replace(tmp, path)
        finally:
            stream.close()
            tmp.unlink(missing_ok=True)


def save_preference(mode, path=PREFERENCE):
    save_json(path, {"mode": validate(mode)})
