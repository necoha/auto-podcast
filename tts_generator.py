"""
TTS音声生成モジュール
Gemini Flash TTS Multi-Speaker APIを使い、台本テキストから音声ファイルを生成する

Multi-Speaker TTS で台本を25行単位に音声化し、番組単位のリクエスト予算内で結合する。
"""

import base64
import binascii
import io
import logging
import re
import subprocess
import sys
import time
import wave
import os
from array import array
from datetime import datetime, timezone, timedelta
from math import log1p, sqrt
from typing import List, Optional, Tuple

from google import genai
from google.genai import types

import config
from script_generator import Script, ScriptLine

logger = logging.getLogger(__name__)

SAMPLE_RATE = 24000
SAMPLE_WIDTH = 2  # 16-bit
STRUCTURED_TTS_MODELS = {"gemini-3.8-flash-tts", "gemini-3.8-flash-lite-tts"}

MAX_RETRIES = 4
RETRY_DELAY = 30.0  # 一時的なTTSエラー時のリトライ待機秒数
SILENCE_PADDING_SEC = 2.0  # 末尾に追加する無音（秒）
CHUNK_SILENCE_SEC = 0.5  # チャンク間の無音（秒）
MAX_LINES_PER_CHUNK = 25  # 1チャンクあたりの最大行数（TTS出力上限を超えないよう分割）
REPEATED_PREFIX_ANALYSIS_RATE = 8000
REPEATED_PREFIX_FRAME_SEC = 0.02
REPEATED_PREFIX_WINDOW_SEC = 12.0
REPEATED_PREFIX_SEARCH_START_SEC = 8.0
REPEATED_PREFIX_SEARCH_END_SEC = 60.0
REPEATED_PREFIX_SCORE_THRESHOLD = 0.90
REPEATED_PREFIX_WAVEFORM_THRESHOLD = 0.80
REPEATED_PREFIX_WAVEFORM_WINDOW_SEC = 5.0

TRANSIENT_TTS_ERROR_MARKERS = (
    "429",
    "resource_exhausted",
    "500",
    "502",
    "503",
    "504",
    "internal",
    "unavailable",
    "server disconnected",
    "connection reset",
    "connection aborted",
    "connection error",
    "timed out",
    "timeout",
)

JST = timezone(timedelta(hours=9))


class TransientTTSError(RuntimeError):
    """再試行で回復する可能性があるTTS応答エラー。"""


class TTSRequestBudgetExceeded(RuntimeError):
    """番組単位のTTSリクエスト上限に達したことを示す。"""


def get_daily_speakers() -> Tuple[str, str, str, str]:
    """曜日に応じたホスト・ゲスト情報を返す

    Returns:
        (host_name, host_voice, guest_name, guest_voice)
    """
    weekday = datetime.now(JST).weekday()  # 0=月, 6=日
    daily = getattr(config, 'DAILY_SPEAKERS', None)
    if daily and weekday in daily:
        return daily[weekday]
    # フォールバック
    return ("アオイ", config.TTS_VOICE_A, "タクミ", config.TTS_VOICE_B)


class TTSGenerator:
    """Gemini Flash TTS Multi-Speaker APIで台本から音声ファイルを生成する

    台本を25行単位で処理し、番組単位のリクエスト予算を超えないよう制御する。
    曜日ローテーションで7ペア×2人 = 14人の出演者を切り替える。
    """

    def __init__(self, api_key: Optional[str] = None,
                 host_name: Optional[str] = None,
                 host_voice: Optional[str] = None,
                 guest_name: Optional[str] = None,
                 guest_voice: Optional[str] = None):
        self.api_key = api_key or config.GEMINI_API_KEY
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY が設定されていません")
        self.client = genai.Client(api_key=self.api_key)
        self.model = config.TTS_MODEL
        self.request_budget = config.TTS_MAX_REQUESTS_PER_PODCAST
        self.requests_made = 0

        # 曜日ローテーションから取得（明示的に指定された場合はそちらを優先）
        daily = get_daily_speakers()
        self.host_name = host_name or daily[0]
        self.voice_a = host_voice or daily[1]
        self.guest_name = guest_name or daily[2]
        self.voice_b = guest_voice or daily[3]

    def generate_audio(self, script: Script, output_path: str) -> str:
        """台本全体から音声ファイルを生成する（Multi-Speaker TTS）

        台本が長い場合は自動的にチャンクに分割し、
        それぞれをAPIコールして結合する。

        Args:
            script: ScriptLineのリスト
            output_path: 出力ファイルパス (.wav)

        Returns:
            出力ファイルパス
        """
        if not script:
            raise ValueError("台本が空です")

        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

        # 台本をチャンクに分割
        chunks = self._split_script(script, MAX_LINES_PER_CHUNK)

        logger.info(
            "Multi-Speaker TTS生成開始 (ホスト=%s[%s], ゲスト=%s[%s], %d行, %dチャンク)",
            self.host_name, self.voice_a, self.guest_name, self.voice_b,
            len(script), len(chunks),
        )

        # 各チャンクを音声化して結合
        all_pcm = b""
        chunk_silence = self._generate_silence(CHUNK_SILENCE_SEC)

        for i, chunk in enumerate(chunks):
            logger.info("  チャンク %d/%d (%d行) を生成中...", i + 1, len(chunks), len(chunk))
            if self.model in STRUCTURED_TTS_MODELS:
                request = self._build_structured_tts_request(chunk)
            else:
                request = self._build_multi_speaker_prompt(
                    chunk, chunk_index=i, total_chunks=len(chunks)
                )
            pcm_data = self._generate_with_retry(request)
            if i > 0:
                all_pcm += chunk_silence  # チャンク間に短い無音
            all_pcm += pcm_data

        # 末尾に無音を追加（ぶつ切り防止）
        all_pcm += self._generate_silence(SILENCE_PADDING_SEC)

        # WAVファイルとして保存
        self._save_audio(all_pcm, output_path)
        logger.info("音声ファイル生成完了: %s", output_path)
        return output_path

    @staticmethod
    def _split_script(script: Script, max_lines: int) -> List[Script]:
        """台本を max_lines 行以下のチャンクに分割する

        話者Aの発話を区切りポイントとして利用し、
        会話の途中で切れないようにする。
        """
        if len(script) <= max_lines:
            return [script]

        chunks: List[Script] = []
        current: Script = []

        for line in script:
            current.append(line)
            # max_linesに達し、話者Aの発話で区切る（次のトピックの導入になりやすい）
            if len(current) >= max_lines and line.speaker == "A":
                chunks.append(current)
                current = []

        if current:
            chunks.append(current)

        return chunks

    @staticmethod
    def _generate_silence(seconds: float) -> bytes:
        """指定秒数の無音PCMデータを生成する"""
        num_samples = int(SAMPLE_RATE * seconds)
        return b'\x00' * (num_samples * SAMPLE_WIDTH)

    @staticmethod
    def _normalized_correlation(left: List[float], right: List[float]) -> float:
        """同じ長さの数列について正規化相関を返す。"""
        if not left or len(left) != len(right):
            return 0.0

        left_mean = sum(left) / len(left)
        right_mean = sum(right) / len(right)
        numerator = sum(
            (left_value - left_mean) * (right_value - right_mean)
            for left_value, right_value in zip(left, right)
        )
        denominator = sqrt(
            sum((value - left_mean) ** 2 for value in left)
            * sum((value - right_mean) ** 2 for value in right)
        )
        return numerator / denominator if denominator else 0.0

    @classmethod
    def _find_repeated_prefix(cls, pcm_data: bytes) -> Optional[Tuple[int, float]]:
        """先頭12秒が後続で再開されている場合、再開位置と相関を返す。"""
        if len(pcm_data) % SAMPLE_WIDTH:
            return None

        samples = array('h')
        samples.frombytes(pcm_data)
        if sys.byteorder != "little":
            samples.byteswap()

        sample_stride = max(1, SAMPLE_RATE // REPEATED_PREFIX_ANALYSIS_RATE)
        samples = samples[::sample_stride]
        analysis_rate = SAMPLE_RATE // sample_stride
        minimum_samples = int(
            (REPEATED_PREFIX_SEARCH_START_SEC + REPEATED_PREFIX_WINDOW_SEC)
            * analysis_rate
        )
        if len(samples) < minimum_samples:
            return None

        frame_size = max(1, int(analysis_rate * REPEATED_PREFIX_FRAME_SEC))
        analysis_limit = min(
            len(samples),
            int(
                (REPEATED_PREFIX_SEARCH_END_SEC + REPEATED_PREFIX_WINDOW_SEC)
                * analysis_rate
            ),
        )
        features: List[Tuple[float, float]] = []
        for start in range(0, analysis_limit - frame_size + 1, frame_size):
            frame = samples[start:start + frame_size]
            rms = sqrt(sum(value * value for value in frame) / frame_size)
            crossings = sum(
                (frame[index] >= 0) != (frame[index - 1] >= 0)
                for index in range(1, frame_size)
            ) / frame_size
            features.append((log1p(rms), crossings))

        window_frames = int(
            REPEATED_PREFIX_WINDOW_SEC / REPEATED_PREFIX_FRAME_SEC
        )
        reference_energy = [value[0] for value in features[:window_frames]]
        reference_crossings = [value[1] for value in features[:window_frames]]
        search_start = int(
            REPEATED_PREFIX_SEARCH_START_SEC / REPEATED_PREFIX_FRAME_SEC
        )
        search_end = min(
            int(REPEATED_PREFIX_SEARCH_END_SEC / REPEATED_PREFIX_FRAME_SEC),
            len(features) - window_frames,
        )

        best_match: Optional[Tuple[float, float, float, int]] = None
        for offset in range(search_start, search_end + 1):
            candidate = features[offset:offset + window_frames]
            energy_score = cls._normalized_correlation(
                reference_energy,
                [value[0] for value in candidate],
            )
            crossing_score = cls._normalized_correlation(
                reference_crossings,
                [value[1] for value in candidate],
            )
            score = (energy_score + crossing_score) / 2
            if best_match is None or score > best_match[0]:
                best_match = (score, energy_score, crossing_score, offset)

        if best_match is None:
            return None

        score, energy_score, crossing_score, offset = best_match
        if (
            score < REPEATED_PREFIX_SCORE_THRESHOLD
            or energy_score < 0.92
            or crossing_score < 0.85
        ):
            return None

        coarse_sample = offset * frame_size
        refine_radius = int(analysis_rate * 0.04)
        refine_step = max(1, int(analysis_rate * 0.001))
        reference_length = min(
            int(analysis_rate * REPEATED_PREFIX_WAVEFORM_WINDOW_SEC),
            len(samples) - coarse_sample,
        )
        waveform_stride = max(1, analysis_rate // 1000)
        reference_waveform = [
            float(samples[index])
            for index in range(0, reference_length, waveform_stride)
        ]
        refined_sample = coarse_sample
        refined_score = -1.0
        for candidate_start in range(
            max(0, coarse_sample - refine_radius),
            min(len(samples) - reference_length, coarse_sample + refine_radius) + 1,
            refine_step,
        ):
            candidate_waveform = [
                float(samples[index])
                for index in range(
                    candidate_start,
                    candidate_start + reference_length,
                    waveform_stride,
                )
            ]
            candidate_score = cls._normalized_correlation(
                reference_waveform,
                candidate_waveform,
            )
            if candidate_score > refined_score:
                refined_score = candidate_score
                refined_sample = candidate_start

        if refined_score < REPEATED_PREFIX_WAVEFORM_THRESHOLD:
            return None

        original_sample = refined_sample * sample_stride
        return original_sample * SAMPLE_WIDTH, score

    @classmethod
    def _trim_repeated_prefix(cls, pcm_data: bytes) -> bytes:
        """TTSが先頭から読み直した場合、未完了の先頭部分を除去する。"""
        repeated_prefix = cls._find_repeated_prefix(pcm_data)
        if repeated_prefix is None:
            return pcm_data

        byte_offset, score = repeated_prefix
        logger.warning(
            "TTS音声の先頭繰り返しを検出: %.2f秒地点 (相関 %.3f)。先頭部分を除去します",
            byte_offset / SAMPLE_WIDTH / SAMPLE_RATE,
            score,
        )
        return pcm_data[byte_offset:]

    DIRECTOR_NOTES_TEMPLATE = """### DIRECTOR'S NOTES
Language: 日本語（Japanese）
Style: 明るく親しみやすいテクノロジー系ポッドキャスト。
Pacing: 落ち着いたテンポで、聞き取りやすく話す。
Delivery: TRANSCRIPTを先頭から末尾まで一度だけ読み、途中で先頭に戻ったり、発話を繰り返したりしない。
Pronunciation:
- 括弧内のカタカナ読みに従って発音すること。
  例: GitHub（ギットハブ） → 「ギットハブ」と読む
- 括弧自体は読み上げない。
- 英語の単語が出た場合は自然な日本語アクセントで読む。

### TRANSCRIPT
"""

    def _build_multi_speaker_prompt(self, script: Script, chunk_index: int = 0, total_chunks: int = 1) -> str:
        """台本を Multi-Speaker TTS プロンプトに変換する

        台本中の speaker:"A" をホスト名、"B" をゲスト名にマッピング。
        英字固有名詞はカタカナ読みに置換して TTS の誤読を防ぐ。
        複数チャンクの場合、Voice継続指示を追加して声の一貫性を保つ。
        """
        lines: List[str] = []
        for line in script:
            name = self.host_name if line.speaker == "A" else self.guest_name
            text = self._prepare_for_tts(line.text)
            lines.append(f"{name}: {text}")
        transcript = "\n".join(lines)
        prompt = self.DIRECTOR_NOTES_TEMPLATE + transcript

        # 複数チャンクの2つ目以降: 前チャンクとの声の一貫性を保つ指示
        if total_chunks > 1 and chunk_index > 0:
            continuity_note = (
                f"\n(Note: This is part {chunk_index + 1} of {total_chunks}. "
                "Continue with the same tone, pace, and energy as the previous part. "
                "Do not add greetings or introductions.)\n\n"
            )
            prompt = continuity_note + prompt

        return prompt

    # TTS誤読パッチ: 確認済みの語句を読みへ置換
    # カタカナの方がTTSの発音精度が高い傾向がある
    TTS_KANA_PATCHES = {
        # 挨拶・定型句
        "今日も": "キョウモ",
        "よろしくお願いします": "ヨロシクオネガイシマス",
        "よろしくお願いいたします": "ヨロシクオネガイイタシマス",
        "おはようございます": "オハヨウゴザイマス",
        "ありがとうございます": "アリガトウゴザイマス",
        "ありがとうございました": "アリガトウゴザイマシタ",
        "お会いしましょう": "オアイシマショウ",
        "いきましょう": "イキマショウ",
        "来ました": "キマシタ",
        "きました": "キマシタ",
        "引けを取らない": "ヒケヲトラナイ",
        "ひけをとらない": "ヒケヲトラナイ",
        "使えるだけでなく": "ツカエルダケデナク",
        "つかえるだけでなく": "ツカエルダケデナク",
        "分野": "ブンヤ",
        "ぶんや": "ブンヤ",
        "懸念": "ケネン",
        "けねん": "ケネン",
        "よろしくお願いしますね": "ヨロシクオネガイシマスネ",
        # 相槌・会話表現
        "なるほど": "ナルホド",
        "そうですね": "ソウデスネ",
        "たしかに": "タシカニ",
        "おっしゃる通り": "オッシャルトオリ",
        "米の価格": "コメの価格",
        "米の値段": "コメの値段",
        "米価格": "コメ価格",
        "米不足": "コメ不足",
        "米価": "ベイカ",
        "傘下": "サンカ",
        "輪郭": "リンカク",
        # TTS誤読する固有名詞（PRONUNCIATION_MAPで置換後も残るケースの安全策）
        "Google": "グーグル",
    }

    def _prepare_for_tts(self, text: str) -> str:
        """テキストをTTS向けに前処理する

        1. 読みアノテーション除去: 「語句（読み）」→「読み」のみ
        2. 文脈依存語の読みを補正
        3. 誤読パッチ: 確認済みの語句を読みへ置換
        """
        # 1. 語句（読み）→ 読みのみ
        # 語句 = 漢字・英字・数字・記号・スペースの組み合わせ
        # 読み = ひらがな・カタカナ・長音・英字・スペースの組み合わせ
        text = re.sub(
            r'[\u4e00-\u9fff\u3400-\u4dbfA-Za-z0-9./_\-]+(?:\s[\u4e00-\u9fff\u3400-\u4dbfA-Za-z0-9./_\-]+)*（([ぁ-ゟァ-ヿーA-Za-z\s]+)）',
            r'\1',
            text,
        )

        # 2. 複合語内ではない「国」は「くに」と読む
        text = re.sub(
            r'(?<![\u4e00-\u9fff\u3400-\u4dbf])国(?![\u4e00-\u9fff\u3400-\u4dbf])',
            'クニ',
            text,
        )

        # 3. ひらがな誤読パッチ（長い語句から先にマッチ）
        for hiragana, katakana in sorted(
            self.TTS_KANA_PATCHES.items(), key=lambda x: len(x[0]), reverse=True
        ):
            text = text.replace(hiragana, katakana)

        return text

    def _build_structured_tts_request(self, script: Script) -> dict:
        """Build the 3.8 Interactions request without putting directions in spoken text."""
        speakers = {
            "A": {"speaker": self.host_name, "voice": self.voice_a},
            "B": {"speaker": self.guest_name, "voice": self.voice_b},
        }
        style = "自然な日本語で、落ち着いた聞き取りやすいニュース番組の話し方。"
        turns = []
        active = {}
        for line in script:
            if line.speaker not in speakers:
                raise ValueError(f"Unknown TTS speaker: {line.speaker!r}")
            text = self._prepare_for_tts(line.text).strip()
            if not text:
                continue
            speaker = speakers[line.speaker]
            active[line.speaker] = speaker
            turns.append({
                "type": "text",
                "text": text,
                "annotations": [{
                    "type": "speech_metadata",
                    "speaker": speaker["speaker"],
                    "style": style,
                }],
            })

        if not turns:
            raise ValueError("台本に読み上げる文がありません")

        if len(active) == 1:
            speech_config = [{"voice": next(iter(active.values()))["voice"]}]
            for turn in turns:
                del turn["annotations"][0]["speaker"]
        else:
            speech_config = {"speakers": list(active.values())}

        return {
            "input": [{"type": "user_input", "content": turns}],
            "response_format": {"type": "audio", "mime_type": "audio/wav",
                                "sample_rate": SAMPLE_RATE},
            "generation_config": {"speech_config": speech_config},
            "store": False,
        }

    def _generate_with_retry(self, request: str | dict) -> bytes:
        """リトライ付き Multi-Speaker TTS API 呼び出し"""
        for attempt in range(MAX_RETRIES):
            try:
                request_budget = getattr(
                    self,
                    "request_budget",
                    config.TTS_MAX_REQUESTS_PER_PODCAST,
                )
                requests_made = getattr(self, "requests_made", 0)
                if requests_made >= request_budget:
                    raise TTSRequestBudgetExceeded(
                        f"TTSリクエスト上限に到達しました "
                        f"({requests_made}/{request_budget})"
                    )

                if attempt > 0:
                    wait = RETRY_DELAY * (2 ** (attempt - 1))
                    logger.info("  リトライ待機: %.0f秒...", wait)
                    time.sleep(wait)

                self.requests_made = requests_made + 1
                return self._call_tts_api(request)

            except Exception as e:
                is_transient = isinstance(e, TransientTTSError) or any(
                    marker in str(e).lower()
                    for marker in TRANSIENT_TTS_ERROR_MARKERS
                )
                if is_transient and attempt < MAX_RETRIES - 1:
                    logger.warning(
                        "  一時的なTTSエラー (試行%d/%d): %s。リトライします",
                        attempt + 1, MAX_RETRIES, e,
                    )
                    continue
                raise
        raise RuntimeError(f"TTS生成に{MAX_RETRIES}回失敗しました")

    def _call_tts_api(self, prompt: str | dict) -> bytes:
        """Multi-Speaker TTS API 呼び出し→PCMバイナリを返す"""
        if self.model in STRUCTURED_TTS_MODELS:
            if not isinstance(prompt, dict):
                raise TypeError("Structured TTS requires a structured request")
            response = self.client.interactions.create(model=self.model, **prompt)
            return self._decode_interactions_audio(response, require_wav=True)

        if not isinstance(prompt, str):
            raise TypeError("Legacy TTS requires a text prompt")

        if self.model == "gemini-3.1-flash-tts-preview":
            return self._call_interactions_tts_api(prompt)

        response = self.client.models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(
                    multi_speaker_voice_config=types.MultiSpeakerVoiceConfig(
                        speaker_voice_configs=[
                            types.SpeakerVoiceConfig(
                                speaker=self.host_name,
                                voice_config=types.VoiceConfig(
                                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                        voice_name=self.voice_a,
                                    )
                                ),
                            ),
                            types.SpeakerVoiceConfig(
                                speaker=self.guest_name,
                                voice_config=types.VoiceConfig(
                                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                        voice_name=self.voice_b,
                                    )
                                ),
                            ),
                        ]
                    )
                ),
            ),
        )

        # レスポンスから最初の有効な音声データを取得
        candidates = response.candidates or []
        if not candidates:
            raise TransientTTSError("TTS応答に候補が含まれていません")

        candidate = candidates[0]
        content = candidate.content
        parts = content.parts if content and content.parts else []
        audio_bytes = None
        mime_type = ""
        for part in parts:
            inline_data = part.inline_data
            if inline_data is not None and inline_data.data:
                audio_bytes = inline_data.data
                mime_type = inline_data.mime_type or ""
                break

        if not audio_bytes:
            finish_reason = getattr(candidate, "finish_reason", None)
            detail = f" (finish_reason={finish_reason})" if finish_reason else ""
            raise TransientTTSError(
                f"TTS応答に音声データが含まれていません{detail}"
            )

        # WAV形式の場合はPCMデータのみ抽出
        if mime_type.startswith("audio/wav") or mime_type.startswith("audio/x-wav"):
            audio_bytes = self._extract_pcm_from_wav(audio_bytes)
        elif mime_type.startswith("audio/L16") or mime_type.startswith("audio/pcm"):
            pass  # すでにPCMデータ

        audio_bytes = self._trim_repeated_prefix(audio_bytes)
        logger.info("  音声データ取得: %d bytes, mime=%s", len(audio_bytes), mime_type)
        return audio_bytes

    def _call_interactions_tts_api(self, prompt: str) -> bytes:
        """Gemini 3.1 TTSのInteractions応答をPCMへ変換する。"""
        response = self.client.interactions.create(
            model=self.model,
            input=prompt,
            response_format={"type": "audio"},
            generation_config={
                "speech_config": [
                    {"speaker": self.host_name, "voice": self.voice_a},
                    {"speaker": self.guest_name, "voice": self.voice_b},
                ],
            },
        )
        return self._decode_interactions_audio(response)

    def _decode_interactions_audio(self, response, *, require_wav: bool = False) -> bytes:
        audio_output = getattr(response, "output_audio", None)
        if isinstance(audio_output, dict):
            encoded_audio = audio_output.get("data")
            mime_type = audio_output.get("mime_type") or audio_output.get("mimeType") or ""
        else:
            encoded_audio = getattr(audio_output, "data", None)
            mime_type = getattr(audio_output, "mime_type", None) or ""

        if not encoded_audio:
            status = getattr(response, "status", None)
            detail = f" (status={status})" if status else ""
            raise TransientTTSError(f"TTS応答に音声データが含まれていません{detail}")

        try:
            audio_bytes = base64.b64decode(encoded_audio, validate=True)
        except (binascii.Error, TypeError, ValueError) as error:
            raise TransientTTSError("TTS応答の音声データが不正なBase64です") from error
        if not audio_bytes:
            raise TransientTTSError("TTS応答の音声データが空です")

        normalized_mime_type = mime_type.lower()
        if require_wav:
            audio_bytes = self._extract_validated_pcm(audio_bytes)
        elif normalized_mime_type.startswith(("audio/wav", "audio/x-wav")):
            audio_bytes = self._extract_pcm_from_wav(audio_bytes)
        elif normalized_mime_type.startswith(("audio/l16", "audio/pcm")):
            pass
        elif not mime_type and audio_bytes.startswith(b"RIFF"):
            audio_bytes = self._extract_pcm_from_wav(audio_bytes)
        elif mime_type:
            raise TransientTTSError(f"未対応のTTS音声形式です: {mime_type}")

        audio_bytes = self._trim_repeated_prefix(audio_bytes)
        logger.info("  音声データ取得: %d bytes, mime=%s", len(audio_bytes), mime_type)
        return audio_bytes

    @staticmethod
    def _extract_validated_pcm(wav_bytes: bytes) -> bytes:
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as audio:
                if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (
                    1, SAMPLE_WIDTH, SAMPLE_RATE
                ):
                    raise TransientTTSError("TTS WAVが24 kHz・16 bit・モノラルではありません")
                frames = audio.getnframes()
                pcm = audio.readframes(frames)
        except (wave.Error, EOFError) as error:
            raise TransientTTSError("TTS応答に有効なWAVヘッダーがありません") from error
        if not pcm or len(pcm) != frames * SAMPLE_WIDTH:
            raise TransientTTSError("TTS WAVのPCMが空か途中で途切れています")
        return pcm

    def _extract_pcm_from_wav(self, wav_bytes: bytes) -> bytes:
        """WAVバイナリからPCMデータ部分のみを抽出する"""
        try:
            buf = io.BytesIO(wav_bytes)
            with wave.open(buf, 'rb') as wf:
                return wf.readframes(wf.getnframes())
        except Exception:
            logger.warning("WAVヘッダー解析失敗、生データとして扱います")
            return wav_bytes

    def _save_audio(self, pcm_data: bytes, output_path: str) -> str:
        """PCMデータをWAVファイルとして保存する"""
        if config.TTS_TEMPO != 1.0:
            result = subprocess.run(
                [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "pipe:0",
                    "-filter:a", f"atempo={config.TTS_TEMPO}",
                    "-f", "s16le", "pipe:1",
                ],
                input=pcm_data, capture_output=True, check=True,
            )
            pcm_data = result.stdout
            if not pcm_data:
                raise ValueError("音声の速度調整結果が空です")

        with wave.open(output_path, 'wb') as wf:
            wf.setnchannels(1)        # mono
            wf.setsampwidth(SAMPLE_WIDTH)  # 16-bit
            wf.setframerate(SAMPLE_RATE)   # 24kHz
            wf.writeframes(pcm_data)
        return output_path


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    # テスト: 短い台本で音声生成
    test_script = [
        ScriptLine(speaker="A", text="こんにちは、今日のAIニュースをお届けします。"),
        ScriptLine(speaker="B", text="よろしくお願いします。今日も面白いニュースがありますね。"),
        ScriptLine(speaker="A", text="それでは早速いきましょう。"),
    ]

    gen = TTSGenerator()
    output = gen.generate_audio(test_script, "./audio_files/test_tts.wav")
    print(f"テスト音声生成完了: {output}")
