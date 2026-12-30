"""Isolated local STT worker for Skydyve (runs inside ~/.local/share/skydyve/voice-venv).

Keeps Skydyve's core package 100% zero external pip dependencies while providing
fast warm CPU speech-to-text via faster-whisper.

Modes:
  --probe           Exit 0 iff faster_whisper is importable.
  --once <wavPath>  Transcribe a single WAV file and print JSON to stdout.
  (default)         Read newline-delimited JSON {"wavPath": "..."} on stdin and
                    respond with {"ok": true, "transcript": "...", "durationMs": N}.
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any


def _load_model(model_size: str | None = None) -> Any:
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]

    chosen = str(model_size or os.environ.get("SKYDYVE_WHISPER_MODEL", "base.en")).strip() or "base.en"
    threads = max(1, min(8, (os.cpu_count() or 2)))
    return WhisperModel(chosen, device="cpu", compute_type="int8", cpu_threads=threads)


def _transcribe(model: Any, wav_path: str) -> dict[str, Any]:
    t0 = time.monotonic()
    if not wav_path or not os.path.isfile(wav_path):
        return {"ok": False, "error": f"Audio file not found: {wav_path}", "transcript": ""}
    try:
        segments, _info = model.transcribe(
            wav_path,
            beam_size=1,
            best_of=1,
            language=os.environ.get("SKYDYVE_WHISPER_LANG", "en").strip() or None,
            vad_filter=True,
            without_timestamps=True,
            condition_on_previous_text=False,
        )
        text = " ".join(str(seg.text or "").strip() for seg in segments).strip()
        if not text:
            # Retry without Silero VAD in case the clip is short or quiet.
            segments2, _info2 = model.transcribe(
                wav_path,
                beam_size=1,
                best_of=1,
                language=os.environ.get("SKYDYVE_WHISPER_LANG", "en").strip() or None,
                vad_filter=False,
                without_timestamps=True,
                condition_on_previous_text=False,
            )
            text = " ".join(str(seg.text or "").strip() for seg in segments2).strip()
        duration_ms = int(round((time.monotonic() - t0) * 1000.0))
        return {"ok": True, "transcript": text, "durationMs": duration_ms}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "transcript": ""}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "--probe":
        try:
            import faster_whisper  # noqa: F401, type: ignore[import-not-found]

            return 0
        except Exception:
            return 1

    if len(args) >= 2 and args[0] == "--once":
        try:
            model = _load_model()
        except Exception as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc), "transcript": ""}) + "\n")
            sys.stdout.flush()
            return 1
        res = _transcribe(model, args[1])
        sys.stdout.write(json.dumps(res) + "\n")
        sys.stdout.flush()
        return 0 if res.get("ok") else 1

    model: Any = None
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": f"Invalid JSON: {exc}", "transcript": ""}) + "\n")
            sys.stdout.flush()
            continue
        if req.get("cmd") == "quit":
            sys.stdout.write(json.dumps({"ok": True, "bye": True}) + "\n")
            sys.stdout.flush()
            return 0
        wav_path = str(req.get("wavPath") or "").strip()
        requested_model = str(req.get("model") or "").strip()
        if model is None or (requested_model and requested_model != getattr(model, "_skydyve_model", None)):
            try:
                model = _load_model(requested_model or None)
                try:
                    model._skydyve_model = requested_model or os.environ.get("SKYDYVE_WHISPER_MODEL", "base.en")
                except Exception:
                    pass
            except Exception as exc:
                sys.stdout.write(json.dumps({"ok": False, "error": str(exc), "transcript": ""}) + "\n")
                sys.stdout.flush()
                continue
        res = _transcribe(model, wav_path)
        sys.stdout.write(json.dumps(res) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
