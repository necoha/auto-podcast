# Gemini 3.8 TTSの配信前検証

この変更は明示的に `TTS_MODEL=gemini-3.8-flash-tts`（または
`gemini-3.8-flash-lite-tts`）を指定した場合だけ有効になります。
既定値、GitHub Actions、配信設定、RSSは変更しません。

[Gemini APIの音声生成仕様](https://aistudio.google.com/docs/speech-generation)に
合わせ、発話本文と話者・スタイルを別々に渡します。APIから受け取ったWAVは
24 kHz・16 bit・モノラルのPCMに戻し、既存のチャンク結合、速度調整、MP3変換を使います。

## オフライン検証

```sh
uv sync --locked
uv run --no-sync python -m unittest discover -s tests -v
```

Google SDKのHTTP通信を模擬応答で置き換え、実際のリクエスト形式と両番組の
ローカルMP3変換を確認します。APIキー、外部通信、配信は不要です。ffmpegは必要です。

## 実音声の確認（別途実施）

実際のGemini APIを呼び出すため、利用枠・課金条件を確認してから実施してください。
既存の配信ジョブは起動せず、音声生成だけを使います。既存の環境変数や
`.env` で認証し、APIキーはコマンドに書きません。

```sh
TTS_MODEL=gemini-3.8-flash-tts uv run --no-sync python - <<'PY'
from pathlib import Path
from tempfile import mkdtemp

from deep_podcast_generator import _休止告知スクリプト as deep
from podcast_generator import _休止告知スクリプト as brief
from tts_generator import TTSGenerator

output = Path(mkdtemp(prefix="podcast-tts-"))
for name, fixture in (("brief", brief), ("deep", deep)):
    generator = TTSGenerator()
    generator.generate_audio(
        fixture(generator.host_name, generator.guest_name),
        str(output / f"{name}.wav"),
    )
print(f"Local audio: {output}")
PY
```

- 短い日本語の2話者台本を両方聴き、声の割り当て、話者切替、読み、速度を確認する。
- 演出指示や話者ラベルを読み上げず、発話の脱落・反復がないことを確認する。
- 本番切替前に、通常の長さの代表台本を各版1本ずつ同じローカル手順で試す。
  チャンクの境界で声やテンポが崩れないこと、発話の末尾まで生成されること、
  既存の1番組あたりのリクエスト上限に収まることを確認する。
- モデルが利用可能でも、利用中のAPIキーでの可用性や音質はオフラインテストでは確認できない。
  本番設定の切替・配信は、この検証とは別に判断する。
