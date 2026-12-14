import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
import wave
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from google import genai
from google.genai import types

from deep_podcast_generator import DeepDivePodcastGenerator
from deep_podcast_generator import _休止告知スクリプト as deep_script
from podcast_generator import PodcastGenerator
from podcast_generator import _休止告知スクリプト as brief_script
from script_generator import ScriptLine
from tts_generator import TTSGenerator, TransientTTSError


PCM = b"\x20\x00\xd0\xff" * 12000


def wav_bytes(rate=24000):
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        audio.writeframes(PCM)
    return out.getvalue()


def generator():
    tts = TTSGenerator.__new__(TTSGenerator)
    tts.model = "gemini-3.8-flash-tts"
    tts.host_name, tts.voice_a = "アオイ", "Kore"
    tts.guest_name, tts.voice_b = "タクミ", "Charon"
    tts.request_budget = 5
    tts.requests_made = 0
    return tts


class StructuredTTSTests(unittest.TestCase):
    def test_both_editions_generate_local_mp3_through_actual_sdk(self):
        for factory, edition in ((brief_script, PodcastGenerator),
                                 (deep_script, DeepDivePodcastGenerator)):
            with self.subTest(edition=edition.__name__), tempfile.TemporaryDirectory() as tmp:
                requests = []

                def respond(request):
                    requests.append(json.loads(request.content))
                    self.assertEqual(request.url.host, "generativelanguage.googleapis.com")
                    self.assertEqual(request.url.path, "/v1beta/interactions")
                    return httpx.Response(200, json={
                        "id": "fixture", "status": "completed",
                        "steps": [{"type": "model_output", "content": [{
                            "type": "audio", "mime_type": "audio/wav",
                            "data": base64.b64encode(wav_bytes()).decode("ascii"),
                        }]}],
                    })

                with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
                    tts = generator()
                    tts.client = genai.Client(
                        api_key="offline-fixture", vertexai=False,
                        http_options=types.HttpOptions(
                            httpx_client=http_client, async_client_args={"trust_env": False}
                        ),
                    )
                    script = factory(tts.host_name, tts.guest_name)
                    wav_path = str(Path(tmp) / "local.wav")
                    mp3_path = str(Path(tmp) / "local.mp3")
                    tts.generate_audio(script, wav_path)
                    with wave.open(wav_path, "rb") as audio:
                        self.assertEqual((audio.getnchannels(), audio.getsampwidth(),
                                          audio.getframerate()), (1, 2, 24000))
                        self.assertGreater(audio.getnframes(), 24000)
                    pipeline = edition.__new__(edition)
                    pipeline._convert_to_mp3(wav_path, mp3_path)
                    self.assertGreater(Path(mp3_path).stat().st_size, 0)
                    self.assertEqual([path.name for path in Path(tmp).iterdir()], ["local.mp3"])

                self.assertEqual(len(requests), 1)
                self.assertEqual(tts.requests_made, 1)
                payload = requests[0]
                self.assertIs(payload["store"], False)
                self.assertEqual(payload["generation_config"]["speech_config"]["speakers"], [
                    {"speaker": "アオイ", "voice": "Kore"},
                    {"speaker": "タクミ", "voice": "Charon"},
                ])
                turns = payload["input"][0]["content"]
                self.assertEqual([turn["annotations"][0]["speaker"] for turn in turns],
                                 ["アオイ", "タクミ", "アオイ", "タクミ", "アオイ"])
                self.assertEqual([turn["text"] for turn in turns],
                                 [tts._prepare_for_tts(line.text) for line in script])
                self.assertTrue(all(turn["annotations"][0]["style"] not in turn["text"]
                                    for turn in turns))

    def test_single_speaker_chunk_keeps_the_assigned_voice(self):
        tts = generator()
        request = tts._build_structured_tts_request([
            ScriptLine(speaker="B", text="なるほど。")
        ])
        self.assertEqual(request["generation_config"]["speech_config"], [{"voice": "Charon"}])
        turn = request["input"][0]["content"][0]
        self.assertEqual(turn["text"], "ナルホド。")
        self.assertNotIn("speaker", turn["annotations"][0])

    def test_invalid_container_format_and_truncation_do_not_become_audio(self):
        valid = wav_bytes()
        self.assertEqual(TTSGenerator._extract_validated_pcm(valid), PCM)
        for data in (b"invalid", wav_bytes(16000), valid[:-2]):
            with self.subTest(size=len(data)):
                with self.assertRaises(TransientTTSError):
                    TTSGenerator._extract_validated_pcm(data)

    def test_chunks_share_budget_and_join_pcm_without_wav_headers(self):
        tts = generator()
        tts.client = SimpleNamespace(interactions=SimpleNamespace(create=Mock(
            return_value=SimpleNamespace(output_audio={
                "data": base64.b64encode(wav_bytes()).decode("ascii"),
                "mime_type": "audio/wav",
            })
        )))
        script = [
            ScriptLine(speaker=speaker, text=f"検証{i}です。")
            for i, speaker in enumerate("ABAB")
        ]
        with tempfile.TemporaryDirectory() as tmp, patch(
            "tts_generator.MAX_LINES_PER_CHUNK", 2
        ), patch("tts_generator.config.TTS_TEMPO", 1.0):
            out = str(Path(tmp) / "local.wav")
            tts.generate_audio(script, out)
            with wave.open(out, "rb") as audio:
                frames = audio.readframes(audio.getnframes())
        self.assertEqual(tts.requests_made, 2)
        self.assertEqual(frames, PCM + bytes(24000) + PCM + bytes(96000))


if __name__ == "__main__":
    unittest.main()
