# Gemini Says (ジェスチャーゲーム)

Gemini Multimodal Live API を活用した、リアルタイム映像・音声インタラクションゲームです。
AIがカメラを通じてあなたの動きを見て、ゲームマスターとして指令を出します。

## 遊び方

1. **準備**: 必要なライブラリをインストールします。
   ```bash
   pip install -r requirements.txt
   ```
   ※ Windowsで `pyaudio` のインストールに失敗する場合は、[ここ](https://www.lfd.uci.edu/~gohlke/pythonlibs/#pyaudio)から適切なwhlファイルをダウンロードしてインストールするか、`pipwin install pyaudio` を試してください。

2. **環境変数設定**:
   `.env` ファイルを作成し、Gemini APIキーを設定してください。
   ```
   GEMINI_API_KEY=your_api_key_here
   ```
   または環境変数 `GEMINI_API_KEY` を設定してください。

3. **起動**:
   ```bash
   python agent_bridge.py
   ```

4. **プレイ**:
   - カメラウィンドウが起動します。
   - AIが音声で「手を振って！」「赤いものを見せて！」などの指示を出します。
   - カメラに向かってアクションしてください。
   - 「q」キーを押すと終了します。

## トラブルシューティング
- 音声が聞こえない/認識されない場合: マイクとスピーカーの設定を確認してください。
- 映像がカクつく場合: PCのスペックやネットワーク速度に依存します。
# hackason-20260221-2
