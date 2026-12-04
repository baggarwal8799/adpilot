"""Make a 16 kHz mono 16-bit PCM clip of spoken text with Gemini TTS (used to build voice test clips).

Free-tier keys allow only a few TTS requests per minute per model, so we rotate across the TTS models and,
when all are rate-limited, wait the server's suggested delay. Attempts are bounded.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time

from google import genai
from google.genai import errors, types

MODELS = ["gemini-2.5-flash-preview-tts", "gemini-3.1-flash-tts-preview", "gemini-3.8-flash-tts",
          "gemini-3.8-flash-lite-tts", "gemini-2.5-pro-preview-tts"]
MAX_ATTEMPTS = 12
_client = None


def _c() -> genai.Client:
    global _client
    if _client is None:
        _client = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=types.HttpOptions(api_version="v1beta"))
    return _client


def tts_pcm16k(text: str, out_path: str, voice: str = "Kore") -> str:
    cfg = types.GenerateContentConfig(response_modalities=["AUDIO"], speech_config=types.SpeechConfig(
        voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))))
    last = None
    for attempt in range(MAX_ATTEMPTS):
        model = MODELS[attempt % len(MODELS)]
        try:
            r = _c().models.generate_content(model=model, contents=text, config=cfg)
            pcm24 = r.candidates[0].content.parts[0].inline_data.data  # 24 kHz s16le mono
            break
        except errors.APIError as e:
            last = e
            if e.code == 429 and (attempt + 1) % len(MODELS) == 0:
                m = re.search(r"retry in ([0-9.]+)s", str(e))
                time.sleep(min(float(m.group(1)) if m else 20.0, 65.0))
            elif e.code not in (429, 404, 400, 500, 503):
                raise
    else:
        raise RuntimeError(f"TTS failed after {MAX_ATTEMPTS} attempts: {last}")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "s16le", "-ar", "24000", "-ac", "1", "-i", "pipe:0",
                    "-f", "s16le", "-ar", "16000", "-ac", "1", out_path], input=pcm24, check=True)
    return out_path


if __name__ == "__main__":
    print(tts_pcm16k(sys.argv[1], sys.argv[2], *(sys.argv[3:4] or [])))
