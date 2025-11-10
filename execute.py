#!/usr/bin/env python3
"""
Utility script to trigger the TTS API (standard or upload variant), optionally
poll the status endpoint, and write the resulting WAV audio into the `outputs`
directory. Supports long-form text by chunking around <break> tags and
sentence boundaries, inserting custom silence between generated segments.
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import mimetypes
import re
import sys
import threading
import wave
from pathlib import Path
from typing import List, Tuple

import requests
import torch
import torchaudio as ta

from app.core.text_processing import split_text_into_chunks


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Call the /audio/speech API and save the WAV response."
    )
    parser.add_argument(
        "--server",
        default="http://0.0.0.0:4123",
        help="Base URL of the running API server.",
    )
    parser.add_argument(
        "--endpoint",
        default="/audio/speech",
        help="Relative path of the standard TTS endpoint.",
    )
    parser.add_argument(
        "--upload-endpoint",
        default="/audio/speech/upload",
        help="Relative path of the upload TTS endpoint.",
    )
    parser.add_argument(
        "--text-path",
        default=str(Path("text-samples") / "sample.txt"),
        help="Path to the text file whose contents will be synthesized.",
    )
    parser.add_argument(
        "--voice",
        default="alloy",
        help="Voice identifier to include in the request payload.",
    )
    parser.add_argument(
        "--output-dir",
        default=str(Path("outputs")),
        help="Directory where the WAV file will be written.",
    )
    parser.add_argument(
        "--output-file",
        default=None,
        help="Optional explicit output filename (inside the output directory).",
    )
    parser.add_argument(
        "--voice-file",
        default=None,
        help="Optional path to a custom voice sample; switches to the upload endpoint when provided.",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=2.0,
        help="Seconds between status polls while the request runs.",
    )
    parser.add_argument(
        "--no-poll-status",
        dest="poll_status",
        action="store_false",
        help="Disable polling the status endpoint during the request.",
    )
    parser.set_defaults(poll_status=True)
    parser.add_argument(
        "--max-chars",
        type=int,
        default=3000,
        help="Maximum characters per synthesized chunk.",
    )
    return parser.parse_args()


def load_text(text_path: Path) -> str:
    if not text_path.exists():
        raise FileNotFoundError(f"Text file not found: {text_path}")
    text = text_path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"Text file '{text_path}' is empty.")
    return text


BREAK_TAG_PATTERN = re.compile(
    r'<break\s+time\s*=\s*"([^"]+)"\s*>',
    re.IGNORECASE,
)

Chunk = Tuple[str, float | str]


def parse_break_duration(raw: str) -> float:
    """Convert a break duration string to seconds."""
    value = raw.strip().lower()
    if value.endswith("ms"):
        return float(value[:-2]) / 1000.0
    if value.endswith("s"):
        return float(value[:-1])
    return float(value)


def split_segment_text(segment: str, max_chars: int) -> List[str]:
    """Split a text segment into sub-chunks that respect sentence boundaries."""
    segment = segment.strip()
    if not segment:
        return []
    chunks = split_text_into_chunks(segment, max_length=max_chars)
    result: List[str] = []
    for chunk in chunks:
        chunk = chunk.strip()
        if chunk:
            result.append(chunk)
    return result


def parse_text_with_breaks(text: str, max_chars: int) -> List[Chunk]:
    """
    Parse the input text into a sequence of ('text', chunk) and ('break', seconds) entries.
    """
    chunks: List[Chunk] = []
    cursor = 0
    for match in BREAK_TAG_PATTERN.finditer(text):
        start, end = match.span()
        if start > cursor:
            segment = text[cursor:start]
            for part in split_segment_text(segment, max_chars):
                chunks.append(("text", part))
        duration_raw = match.group(1)
        try:
            duration = parse_break_duration(duration_raw)
        except ValueError as exc:
            raise ValueError(f"Invalid break duration '{duration_raw}': {exc}") from exc
        chunks.append(("break", duration))
        cursor = end

    if cursor < len(text):
        segment = text[cursor:]
        for part in split_segment_text(segment, max_chars):
            chunks.append(("text", part))

    return chunks


def read_wav_frames(data: bytes) -> Tuple[int, int, int, bytes]:
    """
    Extract WAV parameters and frames from raw bytes.

    Falls back to torchaudio for formats the standard wave module cannot decode
    (e.g. IEEE float32 WAV), converting them to 16-bit PCM for uniform handling.
    """
    try:
        with wave.open(io.BytesIO(data), "rb") as wav_reader:
            channels = wav_reader.getnchannels()
            sample_width = wav_reader.getsampwidth()
            sample_rate = wav_reader.getframerate()
            frames = wav_reader.readframes(wav_reader.getnframes())
        return sample_rate, sample_width, channels, frames
    except wave.Error:
        waveform, sample_rate = ta.load(io.BytesIO(data), format="wav")
        # Convert to int16 PCM
        waveform = torch.clamp(waveform, -1.0, 1.0)
        int16_waveform = (waveform * 32767).to(torch.int16)
        channels = int16_waveform.size(0)
        sample_width = 2  # bytes for int16
        pcm_bytes = (
            int16_waveform.transpose(0, 1)
            .contiguous()
            .view(-1)
            .cpu()
            .numpy()
            .tobytes()
        )
        return sample_rate, sample_width, channels, pcm_bytes


def generate_silence(duration_seconds: float, sample_rate: int, sample_width: int, channels: int) -> bytes:
    """Generate silence PCM bytes for the given duration."""
    if duration_seconds <= 0:
        return b""
    frame_count = int(round(duration_seconds * sample_rate))
    silence_frame = b"\x00" * sample_width * channels
    return silence_frame * frame_count


def log_message(log_path: Path, message: str) -> None:
    """Append a timestamped message to the process log."""
    timestamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with log_path.open("a", encoding="utf-8") as log_file:
        log_file.write(f"[{timestamp}] {message}\n")


def write_plan_metadata(metadata_path: Path, metadata: dict) -> None:
    """Persist chunk plan metadata to disk."""
    with metadata_path.open("w", encoding="utf-8") as meta_file:
        json.dump(metadata, meta_file, indent=2)


def assemble_final_audio(
    plan_entries: List[dict],
    session_dir: Path,
    final_path: Path,
    log_path: Path
) -> Tuple[bool, int]:
    """
    Combine per-chunk WAV files into a single output, inserting silence entries.

    Returns:
        Tuple[bool, int]: success flag and total bytes written (silence included).
    """
    log_message(log_path, f"Starting final assembly into {final_path.name}")

    if final_path.exists():
        final_path.unlink()

    pending_silence = 0.0
    sample_rate = sample_width = channels = None
    total_bytes = 0

    try:
        with wave.open(str(final_path), "wb") as writer:
            writer_initialized = False

            for entry in plan_entries:
                if entry["type"] == "break":
                    pending_silence += float(entry["duration"])
                    continue

                index = entry["index"]
                chunk_path = session_dir / f"chunk-{index:04d}.wav"
                if not chunk_path.exists():
                    raise FileNotFoundError(f"Missing chunk audio: {chunk_path.name}")

                data = chunk_path.read_bytes()
                sr, sw, ch, frames = read_wav_frames(data)

                if not writer_initialized:
                    writer.setnchannels(ch)
                    writer.setsampwidth(sw)
                    writer.setframerate(sr)
                    sample_rate, sample_width, channels = sr, sw, ch
                    writer_initialized = True
                else:
                    if sr != sample_rate or sw != sample_width or ch != channels:
                        raise ValueError(
                            f"Chunk {index} audio parameters mismatch "
                            f"(expected {sample_rate}Hz/{channels}ch, got {sr}Hz/{ch}ch)"
                        )

                if pending_silence > 0 and writer_initialized:
                    silence = generate_silence(pending_silence, sample_rate, sample_width, channels)
                    writer.writeframes(silence)
                    total_bytes += len(silence)
                    pending_silence = 0.0

                writer.writeframes(frames)
                total_bytes += len(frames)

    except Exception as exc:  # noqa: BLE001
        log_message(log_path, f"Final assembly failed: {exc}")
        if final_path.exists():
            final_path.unlink(missing_ok=True)
        return False, total_bytes

    log_message(log_path, f"Final assembly complete: wrote {total_bytes} bytes")
    return True, total_bytes


def poll_status_loop(server_url: str, interval: float, stop_event: threading.Event) -> None:
    """Continuously poll the lightweight status endpoint while the request runs."""
    status_url = f"{server_url.rstrip('/')}/status/progress"
    last_message: str | None = None

    with requests.Session() as session:
        while not stop_event.is_set():
            message: str
            try:
                response = session.get(status_url, timeout=5)
            except requests.RequestException as exc:  # noqa: BLE001
                message = f"status poll error: {exc}"
            else:
                if response.ok:
                    try:
                        data = response.json()
                    except ValueError:
                        message = "status poll error: invalid JSON response"
                    else:
                        if data.get("is_processing"):
                            step = data.get("current_step") or "processing"
                            current = data.get("current_chunk") or 0
                            total = data.get("total_chunks") or 0
                            percent = data.get("progress_percentage")
                            if isinstance(percent, (int, float)):
                                pct_display = f"{percent:.1f}%"
                            else:
                                pct_display = "n/a"
                            message = f"in-progress: {step} ({current}/{total}) [{pct_display}]"
                        else:
                            message = data.get("message", "idle")
                else:
                    message = f"status poll error: HTTP {response.status_code}"

            if message != last_message:
                print(f"[status] {message}")
                last_message = message

            stop_event.wait(interval)


def main() -> int:
    args = parse_args()

    text_path = Path(args.text_path).expanduser()
    output_dir = Path(args.output_dir).expanduser()
    session_dir = output_dir / text_path.stem
    session_dir.mkdir(parents=True, exist_ok=True)

    log_path = session_dir / "process.log"
    metadata_path = session_dir / "plan.json"

    final_filename = args.output_file if args.output_file else "final.wav"
    if not final_filename.lower().endswith(".wav"):
        final_filename = f"{final_filename}.wav"
    final_path = session_dir / final_filename

    voice_file_path = Path(args.voice_file).expanduser() if args.voice_file else None

    log_message(log_path, "-" * 60)
    log_message(log_path, f"Run started for text file: {text_path}")

    try:
        input_text = load_text(text_path)
    except (FileNotFoundError, ValueError) as exc:
        msg = f"Input error: {exc}"
        print(f"[error] {msg}", file=sys.stderr)
        log_message(log_path, msg)
        return 1

    if voice_file_path:
        if not voice_file_path.exists():
            msg = f"Voice file not found: {voice_file_path}"
            print(f"[error] {msg}", file=sys.stderr)
            log_message(log_path, msg)
            return 1
        if not voice_file_path.is_file():
            msg = f"Voice file path is not a file: {voice_file_path}"
            print(f"[error] {msg}", file=sys.stderr)
            log_message(log_path, msg)
            return 1

    try:
        parsed_chunks = parse_text_with_breaks(input_text, args.max_chars)
    except ValueError as exc:
        msg = f"Failed to parse text: {exc}"
        print(f"[error] {msg}", file=sys.stderr)
        log_message(log_path, msg)
        return 1

    plan_entries: List[dict] = []
    total_text_chunks = 0
    for chunk_type, value in parsed_chunks:
        if chunk_type == "text":
            total_text_chunks += 1
            plan_entries.append(
                {
                    "type": "text",
                    "index": total_text_chunks,
                    "char_length": len(value),
                }
            )
        else:
            plan_entries.append(
                {
                    "type": "break",
                    "duration": float(value),
                }
            )

    if total_text_chunks == 0:
        msg = "No text found to synthesize after processing break tags."
        print(f"[error] {msg}", file=sys.stderr)
        log_message(log_path, msg)
        return 1

    plan_metadata = {
        "text_file": str(text_path.resolve()),
        "max_chars": args.max_chars,
        "generated_at": dt.datetime.now().isoformat(),
        "total_entries": len(plan_entries),
        "total_text_chunks": total_text_chunks,
        "chunk_summary": plan_entries,
    }
    write_plan_metadata(metadata_path, plan_metadata)
    log_message(log_path, f"Plan written to {metadata_path.name}")

    print(f"[info] Session directory: {session_dir}")
    print(f"[info] Total text chunks: {total_text_chunks}")
    log_message(
        log_path,
        f"Prepared {total_text_chunks} text chunk(s) with {len(plan_entries) - total_text_chunks} break(s).",
    )

    endpoint = args.upload_endpoint if voice_file_path else args.endpoint
    url = f"{args.server.rstrip('/')}/{endpoint.lstrip('/')}"

    stop_event = threading.Event()
    poll_thread: threading.Thread | None = None
    if args.poll_status:
        poll_thread = threading.Thread(
            target=poll_status_loop,
            args=(args.server, args.poll_interval, stop_event),
            daemon=True,
        )
        poll_thread.start()

    success = True
    text_chunk_index = 0

    try:
        for chunk_type, value in parsed_chunks:
            if chunk_type == "break":
                log_message(log_path, f"Recorded break of {float(value):.3f}s")
                continue

            text_chunk_index += 1
            text_chunk = str(value)
            chunk_filename = f"chunk-{text_chunk_index:04d}.wav"
            chunk_path = session_dir / chunk_filename

            if chunk_path.exists() and chunk_path.stat().st_size > 0:
                msg = (
                    f"Chunk {text_chunk_index}/{total_text_chunks} already exists "
                    f"({chunk_path.stat().st_size} bytes); skipping."
                )
                print(f"[info] {msg}")
                log_message(log_path, msg)
                continue

            msg = (
                f"Processing chunk {text_chunk_index}/{total_text_chunks} "
                f"({len(text_chunk)} characters)"
            )
            print(f"[info] {msg}")
            log_message(log_path, msg)

            response: requests.Response | None = None
            try:
                if voice_file_path:
                    form_data = {
                        "input": text_chunk,
                        "voice": args.voice,
                        "stream_format": "audio",
                    }
                    mime_type, _ = mimetypes.guess_type(voice_file_path.name)
                    with voice_file_path.open("rb") as voice_handle:
                        files = {
                            "voice_file": (
                                voice_file_path.name,
                                voice_handle,
                                mime_type or "application/octet-stream",
                            )
                        }
                        response = requests.post(
                            url,
                            data=form_data,
                            files=files,
                            stream=True,
                        )
                else:
                    payload = {
                        "input": text_chunk,
                        "voice": args.voice,
                        "stream_format": "audio",
                    }
                    response = requests.post(url, json=payload, stream=True)
            except requests.RequestException as exc:
                msg = f"Chunk {text_chunk_index} request failed: {exc}"
                print(f"[error] {msg}", file=sys.stderr)
                log_message(log_path, msg)
                success = False
                break

            if response is None:
                success = False
                break

            if response.status_code != 200:
                error_preview = response.text[:500].replace("\n", " ")
                msg = (
                    f"Chunk {text_chunk_index} API error {response.status_code}: "
                    f"{error_preview}"
                )
                print(f"[error] {msg}", file=sys.stderr)
                log_message(log_path, msg)
                response.close()
                success = False
                break

            try:
                with chunk_path.open("wb") as fout:
                    for piece in response.iter_content(chunk_size=8192):
                        if piece:
                            fout.write(piece)
            except Exception as exc:  # noqa: BLE001
                if chunk_path.exists():
                    chunk_path.unlink(missing_ok=True)
                msg = f"Chunk {text_chunk_index} failed during write: {exc}"
                print(f"[error] {msg}", file=sys.stderr)
                log_message(log_path, msg)
                success = False
                break
            finally:
                response.close()

            if chunk_path.stat().st_size == 0:
                chunk_path.unlink(missing_ok=True)
                msg = f"Chunk {text_chunk_index} produced empty audio."
                print(f"[error] {msg}", file=sys.stderr)
                log_message(log_path, msg)
                success = False
                break

            msg = (
                f"Chunk {text_chunk_index} stored at {chunk_path.name} "
                f"({chunk_path.stat().st_size} bytes)."
            )
            log_message(log_path, msg)

    finally:
        stop_event.set()
        if poll_thread and poll_thread.is_alive():
            poll_thread.join(timeout=5)

    if not success:
        log_message(log_path, "Run ended with errors; partial results kept for resume.")
        return 1

    missing_chunks = [
        entry["index"]
        for entry in plan_entries
        if entry["type"] == "text"
        and not (session_dir / f"chunk-{entry['index']:04d}.wav").exists()
    ]
    if missing_chunks:
        msg = f"Cannot assemble final audio; missing chunk files: {missing_chunks}"
        print(f"[error] {msg}", file=sys.stderr)
        log_message(log_path, msg)
        return 1

    print(f"[info] Assembling final audio at {final_path}")
    success, total_bytes = assemble_final_audio(plan_entries, session_dir, final_path, log_path)

    if not success:
        print("[error] Failed to create final audio. See process.log for details.", file=sys.stderr)
        return 1

    print(f"[success] Final audio written to {final_path} ({total_bytes} bytes)")
    log_message(log_path, "Run completed successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

