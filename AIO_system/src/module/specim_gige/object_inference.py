"""RAW foreground replay and bounded live inference for AIO (spectral-runtime 5f5bca3)."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np
from PIL import Image

from . import inference as ai
from .decision_tuning import DECISION_TUNING_MARGIN_KIND, classify_foreground_spectra
from .foreground import extract_foreground_components
from .live_foreground import StreamingForegroundDetector
from .object_profile import read_tuning


class ObjectClassifier:
    """Freeze the per-model policy for one acquisition or replay."""

    def __init__(self, selection, config):
        self.selection = selection
        self.profile = selection.profile
        policy, enabled, self.origin = read_tuning(selection, config)
        self.tuning = policy.bind(selection) if enabled else None

    @property
    def mode(self):
        return "RAW 객체 · " + (f"{self.origin} 보정" if self.tuning else "보정 꺼짐")

    def classify(self, components, first, numbers, stamps):
        if not components:
            return []
        decisions = classify_foreground_spectra(
            self.selection,
            np.stack([c.mean_spectrum for c in components]),
            tuning=self.tuning,
        )
        rows = []
        for component, decision in zip(components, decisions, strict=True):
            x, y, w, h = map(int, component.bbox_xywh)
            y -= first
            center = y + h // 2
            end = y + h - 1
            accepted = decision.status == "classified"
            rows.append(
                {
                    "class": decision.predicted_class if accepted else "Unknown",
                    "class_index": decision.class_index if accepted else -1,
                    "confidence": decision.score if accepted else 0.0,
                    "classification": decision.to_dict(),
                    "bbox": [x, y, w, h],
                    "pixel_count": component.pixel_count,
                    "start_frame": int(numbers[y]),
                    "end_frame": int(numbers[end]),
                    "center_frame": int(numbers[center]),
                    "center_timestamp_monotonic_s": float(stamps[center]),
                    "frame_range": [int(numbers[y]), int(numbers[end])],
                    "timestamp_range_s": [float(stamps[y]), float(stamps[end])],
                }
            )
        return rows


def replay_coordinates(objects, components, numbers):
    """Store camera coordinates alongside dense image coordinates as in Runtime events."""
    dense = np.arange(len(numbers))
    for index, (obj, component) in enumerate(zip(objects, components, strict=True)):
        x, y, w, h = obj["bbox"]
        start, end = obj["frame_range"]
        cx, cy = component.centroid_xy
        obj.update(
            object_id=index,
            bbox_window=[x, y, w, h],
            frame_range_window=[y, y + h - 1],
            bbox=[x, start, w, end - start + 1],
            centroid_window=[cx, cy],
            centroid=[cx, float(np.interp(cy, dense, numbers))],
        )


def _paint(preview, components, objects, *, maps=False):
    image = preview.copy()
    classes = np.zeros_like(preview) if maps else None
    colors = [(230, 57, 70), (29, 130, 200), (42, 180, 143), (233, 196, 106), (244, 162, 97)]
    box_colors = []
    for component, obj in zip(components, objects, strict=True):
        x, y, w, h = obj["bbox"]
        idx = obj["class_index"]
        color = colors[idx % len(colors)] if idx >= 0 else (160, 160, 160)
        region = image[y : y + h, x : x + w]
        region[component.mask] = region[component.mask] * 0.45 + np.array(color) * 0.55
        if maps:
            classes[y : y + h, x : x + w][component.mask] = color
        box_colors.append(color)
    overlay = image.copy() if maps else image
    for obj, color in zip(objects, box_colors, strict=True):
        x, y, w, h = obj["bbox"]
        text = obj["class"] if obj["class_index"] < 0 else f"{obj['class']} {obj['confidence']:.2f}"
        cv2.rectangle(overlay, (x, y), (x + w - 1, y + h - 1), color, 2)
        pos = (max(0, min(x, overlay.shape[1] - 76)), max(11, y - 3 if y >= 14 else y + 12))
        cv2.putText(overlay, text, pos, cv2.FONT_HERSHEY_SIMPLEX, 0.42, (12, 12, 12), 3, cv2.LINE_AA)
        cv2.putText(overlay, text, pos, cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1, cv2.LINE_AA)
    return overlay, image, classes


class ObjectStream:
    """Emit small previews immediately and repaint only the rows of a completed object."""

    def __init__(self, selected, config, rgb):
        self.classifier = ObjectClassifier(selected, config)
        profile = selected.profile
        if not profile.live_enabled:
            raise ValueError("재생 전용 RAW 객체 모델입니다.")
        self.detector = StreamingForegroundDetector(
            threshold=profile.foreground_threshold,
            min_area=profile.min_area,
            spectrum_method=profile.spectrum_method,
        )
        self.rgb = rgb
        self.pending = []
        self.history = []
        self.received = 0
        self.last_number = None
        self.gaps = 0
        self.total = 0

    def add(self, line, number, stamp):
        self.pending.append((line, number, stamp))
        if len(self.pending) == 8:
            return self._consume(False)

    def finish(self):
        return self._consume(True)

    def _consume(self, final):
        from features.bands import build_pseudo_rgb_preview

        start = self.received
        components = []
        if self.pending:
            cube = np.stack([line for line, _, _ in self.pending])
            preview = build_pseudo_rgb_preview(cube, self.rgb)
            first = 0
            for i, (_, number, stamp) in enumerate(self.pending):
                if self.last_number is not None and (
                    number <= self.last_number or number - self.last_number > 4
                ):
                    if i > first:
                        components.extend(self.detector.push(cube[first:i], dense_start=start + first))
                    self.gaps += int(self.detector.discard_pending())
                    first = i
                self.last_number = number
                self.history.append((preview[i].copy(), number, stamp))
            components.extend(self.detector.push(cube[first:], dense_start=start + first))
            self.received += len(self.pending)
            self.pending.clear()
        if final:
            components.extend(self.detector.finish())
        if self.received == start and not components:
            return None

        # All component y values are dense stream indices. Rebase them for the
        # displayed patch, retaining original camera indices and center times.
        first = min([start] + [c.frame_range[0] for c in components])
        rows = self.history[-(self.received - first) :]
        preview, numbers, stamps = zip(*rows)
        objects = self.classifier.classify(components, first, numbers, stamps)
        overlay, _, _ = _paint(np.stack(preview), components, objects)
        earliest = self.detector.pending_dense_start
        self.history = [] if earliest is None else self.history[-(self.received - earliest) :]
        self.total += len(objects)
        return {
            "inference_mode": "foreground_first",
            "frame_start": numbers[0],
            "frame_end": numbers[-1],
            "width": overlay.shape[1],
            "height": len(rows),
            "replace_rows": start - first,
            "data_body": overlay.tobytes(),
            "total_objects": len(objects),
            "objects": objects,
            "objects_per_class": dict(Counter(o["class"] for o in objects)),
        }

    def status(self):
        if self.detector.warmup_remaining:
            return f"RAW 객체 · 빈 벨트 기준 측정 중 · 남은 {self.detector.warmup_remaining}라인"
        text = f"{self.classifier.mode} · 누적 {self.total}개"
        if self.detector.dropped_stage_count:
            text += f" · 제외 {self.detector.dropped_stage_count}구간 (누락 {self.gaps})"
        return text


def replay(selected, config, session_dir, status):
    """Process the entire validated RAW session, including the portion past line 256."""
    from capture.replay import _load_replay_frame_indices, load_manifest
    from features.bands import build_pseudo_rgb_preview

    classifier = ObjectClassifier(selected, config)
    root = Path(session_dir).resolve()
    manifest = load_manifest(root)
    files = manifest.get("files", {})
    cube = np.load(root / files.get("lines", "lines.npy"), mmap_mode="r", allow_pickle=False)
    stamps = np.load(root / files.get("timestamps", "timestamps.npy"), mmap_mode="r", allow_pickle=False)
    numbers, provenance = _load_replay_frame_indices(
        session_dir=root,
        manifest=manifest,
        files=files,
        frame_count=len(cube),
    )
    profile = selected.profile
    components = extract_foreground_components(
        cube,
        threshold=profile.foreground_threshold,
        min_area=profile.min_area,
        spectrum_method=profile.spectrum_method,
    )
    objects = classifier.classify(components, 0, numbers, stamps)
    bands = status.get("rgb_bands") or config["camera"].get("rgb_bands")
    if bands and any(int(b) >= cube.shape[1] or int(b) < 0 for b in bands):
        bands = None
    preview = build_pseudo_rgb_preview(cube, bands)
    overlay, filled, classes = _paint(preview, components, objects, maps=True)
    folder = ai.REPORTS / "raw" / ("objects-" + uuid4().hex)
    folder.mkdir(parents=True)
    images = {}
    for name, img in (
        ("line_object_overlay", overlay),
        ("line_overlay", filled),
        ("line_class_map", classes),
        ("line_preview", preview),
    ):
        path = folder / (name + ".png")
        Image.fromarray(img).save(path)
        images[name + "_png"] = str(path)
    summary = {
        "ok": True,
        "return_code": 0,
        "input_kind": "raw",
        "inference_mode": "foreground_first",
        "model_path": str(selected.module.model_path),
        "model_artifact_sha256": selected.artifact_id,
        "description": selected.description,
        "session_dir": str(root),
        "tested_frames": len(cube),
        "source_frames": len(cube),
        "window_count": 1,
        "total_objects": len(objects),
        "objects_per_class": dict(Counter(o["class"] for o in objects)),
        "screen_outputs": images,
        "summary_path": str(folder / "summary.json"),
        "events_path": str(folder / "events.jsonl"),
        "profile": asdict(profile),
        "mode": classifier.mode,
        "index_provenance": provenance,
        "decision_tuning": classifier.tuning.settings.to_dict() if classifier.tuning else None,
        "corrected_objects": sum(
            o["classification"].get("decision_reason") == "guarded_flip" for o in objects
        ),
        "rejected_objects": sum(o["classification"]["status"] != "classified" for o in objects),
    }
    replay_coordinates(objects, components, numbers)
    event = {
        "inference_mode": "foreground_first",
        "objects": objects,
        "frame_range_window": [0, len(cube) - 1],
        "foreground_spectrum": profile.spectrum_method,
        "index_provenance": provenance,
        "objects_per_class": summary["objects_per_class"],
        "frame_range": [int(numbers[0]), int(numbers[-1])],
        "decision_tuning": summary["decision_tuning"],
    }
    if classifier.tuning:
        event["decision_tuning_margin_kind"] = DECISION_TUNING_MARGIN_KIND
    (folder / "events.jsonl").write_text(json.dumps(event, ensure_ascii=False) + "\n", encoding="utf-8")
    (folder / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary
