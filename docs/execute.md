# `execute.py` Usage Guide

## Prerequisites

1. **Install dependencies**  
   The script runs inside the repository’s Python environment and depends on the same libraries as the API (e.g. `requests`, `torch`, `torchaudio`). Install the project requirements first:

   ```bash
   pip install -r requirements.txt
   # or: uv pip install -r requirements.txt
   ```

2. **Start the TTS API server**  
   The server must be up and accessible before you run the script. From the project root:

   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 4123
   ```

   Adjust the host/port if you configured the API differently. Docker Compose users can run `docker compose up` (see `docs/DOCKER_README.md`).

3. **Verify model initialization**  
   The first server startup loads the Chatterbox TTS model and voice sample locally. Wait for the server logs to show `✓ Model initialized successfully` before invoking the script. Ensure `MODEL_CACHE_DIR` and `VOICE_SAMPLE_PATH` point to valid files.

## Script Overview

`execute.py` orchestrates long-form TTS generation against the `/audio/speech` (JSON) or `/audio/speech/upload` (multipart) endpoints. Key features:

- Splits text on `<break time="...">` tags and sentence boundaries (respecting a max chunk length)  
- Streams each chunk, storing intermediate WAV files to disk (resume-friendly)  
- Generates silence inserts for declared breaks and stitches everything into `final.wav`  
- Logs progress and plan metadata per input file

## Basic Workflow

1. **Prepare input text**  
   Place your text under `text-samples/` (default) or supply `--text-path`.

2. **Run the script**  
   ```bash
   python execute.py \
     --server http://0.0.0.0:4123 \
     --text-path text-samples/sample.txt \
     --output-dir outputs \
     --voice-file voice-samples/sample.mp3    # optional custom voice
   ```

   Key arguments:

   | Flag | Description | Default |
   | --- | --- | --- |
   | `--server` | Base URL to the running API | `http://0.0.0.0:4123` |
   | `--endpoint` | Standard JSON endpoint | `/audio/speech` |
   | `--upload-endpoint` | Multipart upload endpoint | `/audio/speech/upload` |
   | `--text-path` | Input text file path | `text-samples/sample.txt` |
   | `--voice` | Voice id (for JSON requests) | `alloy` |
   | `--voice-file` | Custom voice sample file | *None* |
   | `--output-dir` | Directory for outputs | `outputs` |
   | `--output-file` | Final combined filename | `final.wav` |
   | `--max-chars` | Max characters per chunk | `3000` |
   | `--poll-interval` | Status poll frequency (s) | `2.0` |
   | `--no-poll-status` | Disable status polling | *off* |

3. **Inspect outputs**  
   For an input file `text-samples/sample.txt`, results land in `outputs/sample/`:
   - `plan.json`: chunk/break plan metadata  
   - `process.log`: timestamped progress updates  
   - `chunk-0001.wav`, `chunk-0002.wav`, ...: per-chunk audio  
   - `final.wav`: stitched output with silence inserted

4. **Resume after interruption**  
   Re-running the same command will skip already generated chunk files and continue from the next missing chunk. After all chunk files exist, the script assembles `final.wav`.

## Tips

- Split large inputs into smaller files if you want separate sessions. A new subfolder is created per input basename.
- `<break>` tags accept values like `1s`, `500ms`, `2.5s`; invalid values abort parsing.
- For custom voices via `--voice-file`, ensure the API has `VOICE_UPLOAD` support enabled (default).
- Review `process.log` if the run fails—errors are appended with timestamps.

For further details on API configuration and deployment, refer to `docs/API_README.md` and `docs/DOCKER_README.md`.

