"""Strictly local offline speech transcription for voice notes and video notes."""
import importlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import Config, private_directory
from .errors import TelegramError

_WHISPER_MODELS: dict[tuple[str, str], object] = {}


def _ffmpeg_to_wav(source: Path, destination: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TelegramError("TRANSCRIBE_UNAVAILABLE", "ffmpeg is required to decode Telegram audio locally.")
    proc = subprocess.run(
        [ffmpeg, "-nostdin", "-y", "-i", str(source), "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(destination)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0 or not destination.exists():
        raise TelegramError("TRANSCRIBE_FAILED", "Local audio decoding failed.")


def _faster_whisper_transcribe(wav_path: Path, config: Config, language: str | None) -> dict:
    try:
        fw = importlib.import_module("faster_whisper")
    except ImportError as exc:
        raise TelegramError("TRANSCRIBE_UNAVAILABLE", "faster-whisper is not installed.") from exc
    key = (config.transcribe_model, config.transcribe_device)
    model = _WHISPER_MODELS.get(key)
    if model is None:
        compute_type = "int8" if config.transcribe_device != "cuda" else "float16"
        model = fw.WhisperModel(config.transcribe_model, device=config.transcribe_device, compute_type=compute_type)
        _WHISPER_MODELS[key] = model
    kwargs = {"beam_size": 5, "vad_filter": True}
    if language:
        kwargs["language"] = language
    segments, info = model.transcribe(str(wav_path), **kwargs)
    items = [{"start": round(seg.start, 2), "end": round(seg.end, 2), "text": seg.text.strip()} for seg in segments]
    text = " ".join(item["text"] for item in items if item["text"]).strip()
    return {
        "engine": "faster_whisper",
        "model": config.transcribe_model,
        "language": getattr(info, "language", language) or language or "unknown",
        "duration_seconds": round(float(getattr(info, "duration", 0.0) or 0.0), 2),
        "text": text,
        "segments": items,
    }


def _whisper_cli_binary(config: Config) -> str | None:
    if config.transcribe_command:
        return config.transcribe_command if shutil.which(config.transcribe_command) or Path(config.transcribe_command).is_file() else None
    for candidate in ("whisper-cli", "whisper-cpp"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _whisper_cli_transcribe(wav_path: Path, config: Config, language: str | None) -> dict:
    binary = _whisper_cli_binary(config)
    if not binary:
        raise TelegramError("TRANSCRIBE_UNAVAILABLE", "No local whisper-cli binary was found.")
    args = [binary, "-m", config.transcribe_model, "-f", str(wav_path), "-nt", "-np"]
    if language:
        args.extend(["-l", language])
    proc = subprocess.run(args, capture_output=True, text=True, timeout=180, check=False)
    if proc.returncode != 0:
        raise TelegramError("TRANSCRIBE_FAILED", "Local whisper-cli transcription failed.")
    text = " ".join(line.strip() for line in proc.stdout.splitlines() if line.strip()).strip()
    return {
        "engine": "whisper_cli",
        "model": config.transcribe_model,
        "language": language or "auto",
        "duration_seconds": None,
        "text": text,
        "segments": [],
    }


def transcribe_local_file(source: Path, config: Config, language: str | None = None) -> dict:
    if config.transcribe_engine == "disabled":
        raise TelegramError("TRANSCRIBE_UNAVAILABLE", "Local transcription is disabled in configuration.")
    lang = language if language is not None else config.transcribe_language
    tmp_root = private_directory(config.state_dir / "tmp")
    with tempfile.TemporaryDirectory(dir=tmp_root) as workdir:
        os.chmod(workdir, 0o700)
        wav_path = Path(workdir) / "audio.wav"
        _ffmpeg_to_wav(source, wav_path)
        engine = config.transcribe_engine
        if engine == "faster_whisper":
            return _faster_whisper_transcribe(wav_path, config, lang)
        if engine == "whisper_cli":
            return _whisper_cli_transcribe(wav_path, config, lang)
        # Auto mode: prefer installed faster_whisper, then whisper-cli binary.
        try:
            return _faster_whisper_transcribe(wav_path, config, lang)
        except TelegramError as first_err:
            if first_err.code != "TRANSCRIBE_UNAVAILABLE":
                raise
        return _whisper_cli_transcribe(wav_path, config, lang)
