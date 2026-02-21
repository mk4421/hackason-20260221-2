import asyncio
import base64
import json
import os
import queue
import random
import sys
import threading
import time
from datetime import datetime
import cv2
from PIL import Image, ImageDraw, ImageFont

# Fix encoding for Windows terminal
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')

import numpy as np
import websockets
import sounddevice as sd
from dotenv import load_dotenv

load_dotenv()
API_KEY = os.getenv("GEMINI_API_KEY")

# ── Live API constants ──────────────────────────────────────────────────────
LIVE_MODEL  = "models/gemini-2.5-flash-native-audio-latest"
LIVE_URI    = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    f"?key={API_KEY}"
)
AUDIO_RATE  = 24000   # PCM output from Gemini

# ── Command pool (managed locally) ─────────────────────────────────────────
COMMANDS = [
    "手を振って！", "ピースして！", "両手を上げて！", "頭に手を置いて！",
    "舌を出して！", "耳を触って！",
    "鼻を触って！", "首を傾けて！", "口を大きく開けて！",
    "眉毛を上げて！", "両手で顔を囲んで！",
]

SYSTEM_PROMPT = """You are a cheerful, energetic Japanese game show host for 'Gemini Says'.
The player is shown via webcam. Look at the image and judge if the player completed the command.

Important rules:
- ALWAYS respond in Japanese only. Never use English in your spoken response.
- In your thinking, explicitly decide '達成' (achieved) or '未達成' (not achieved).
- Speak a short, exciting Japanese reaction (under 20 characters) aloud.
- Be encouraging even when the player fails.
- Even in a dark image, always make a judgment if a person is visible."""


class AudioPlayer:
    """Gemini から届く PCM16 チャンクをキューで受け取りバックグラウンドスレッドで再生する."""

    def __init__(self, samplerate: int = AUDIO_RATE):
        self._queue: queue.Queue = queue.Queue()
        self._stream = sd.OutputStream(
            samplerate=samplerate, channels=1, dtype="int16"
        )
        self._stream.start()
        self._thread = threading.Thread(target=self._worker, daemon=True)
        self._thread.start()

    def _worker(self):
        while True:
            chunk = self._queue.get()
            if chunk is None:
                break
            self._stream.write(chunk)

    def play_chunk(self, b64_data: str):
        pcm = np.frombuffer(base64.b64decode(b64_data), dtype=np.int16)
        self._queue.put(pcm)

    def close(self):
        self._queue.put(None)  # workerスレッドを終了
        self._stream.stop()
        self._stream.close()


class GeminiGame:
    def __init__(self, api_key):
        self.api_key = api_key

        print("Initializing Camera (DSHOW)...")
        self.cap = cv2.VideoCapture(0, cv2.CAP_DSHOW)
        if not self.cap.isOpened():
            self.cap = cv2.VideoCapture(0)
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH,  1280)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)

        # ── Game state ─────────────────────────────────────────────────────
        self.current_command   = "手を振って！"
        self.ai_message        = "Gemini を待っています..."
        self.score             = 0
        self.combo             = 0
        self.lives             = 3
        self.time_limit        = 10.0
        self.command_start_time = None
        self.flash_message     = ""
        self.flash_until       = 0.0
        self.game_over          = False
        self.time_over_cooldown  = False
        self.command_changed_at  = 0.0   # コマンド変更時刻（このフレーム以降のみ判定に使う）
        self.pending_frame_time  = 0.0   # pending_frameの撮影時刻
        self.force_resend        = False
        self.empty_turn_count    = 0
        self.waiting_for_ai      = False
        self.waiting_since       = 0.0
        self.max_wait_freeze     = 0.9
        self.frozen_wait_time    = 0.0
        self.min_send_interval   = 0.45

        # ── High score ─────────────────────────────────────────────────────
        self.hs_file    = "highscore.json"
        self.high_score = self._load_high_score()

        # ── Live API shared state ──────────────────────────────────────────
        self.pending_frame: np.ndarray | None = None
        self.should_stop = False

        # ── Fonts ──────────────────────────────────────────────────────────
        font_paths = [
            r"C:\Windows\Fonts\meiryo.ttc",
            r"C:\Windows\Fonts\msgothic.ttc",
            r"C:\Windows\Fonts\YuGothR.ttc",
        ]
        self.font_large = self.font_small = None
        for fp in font_paths:
            if os.path.exists(fp):
                self.font_large = ImageFont.truetype(fp, 38)
                self.font_small = ImageFont.truetype(fp, 28)
                break
        if self.font_large is None:
            self.font_large = ImageFont.load_default()
            self.font_small = ImageFont.load_default()

    # ── Persistence ────────────────────────────────────────────────────────

    def _load_high_score(self):
        if os.path.exists(self.hs_file):
            try:
                with open(self.hs_file) as f:
                    return json.load(f).get("high_score", 0)
            except Exception:
                pass
        return 0

    def _save_high_score(self):
        try:
            with open(self.hs_file, "w") as f:
                json.dump({"high_score": self.high_score}, f)
        except Exception:
            pass

    def reset_game(self):
        self.score              = 0
        self.combo              = 0
        self.lives              = 3
        self.time_limit         = 10.0
        self.current_command    = "手を振って！"
        self.ai_message         = "Gemini を待っています..."
        self.flash_message      = ""
        self.flash_until        = 0.0
        self.game_over          = False
        self.time_over_cooldown = False
        now = time.monotonic()
        self.command_start_time = now
        self.command_changed_at = now
        self.pending_frame_time = 0.0  # 古いフレームを無効化
        self.force_resend       = False
        self.empty_turn_count   = 0
        self.waiting_for_ai     = False
        self.waiting_since      = 0.0
        self.frozen_wait_time   = 0.0

    # ── Image helper ───────────────────────────────────────────────────────

    def get_image_base64(self, frame, is_wink: bool = False):
        if is_wink:
            small = cv2.resize(frame, (512, 384))
            jpeg_quality = 82
        else:
            small = cv2.resize(frame, (384, 288))
            jpeg_quality = 70
        # 明るさを確認し、暗ければ強力に補正（Gemini送信用のみ）
        mean_brightness = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).mean()
        if mean_brightness < 80:
            # CLAHEで局所的コントラスト強化
            lab = cv2.cvtColor(small, cv2.COLOR_BGR2LAB)
            clahe = cv2.createCLAHE(clipLimit=4.0, tileGridSize=(4, 4))
            lab[:, :, 0] = clahe.apply(lab[:, :, 0])
            small = cv2.cvtColor(lab, cv2.COLOR_LAB2BGR)
        # ガンマ補正で全体的に明るく
        alpha = max(1.0, min(3.0, 120.0 / max(mean_brightness, 10)))
        small = cv2.convertScaleAbs(small, alpha=alpha, beta=30)
        _, buf = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), jpeg_quality])
        return base64.b64encode(buf).decode("utf-8")

    # ── Parse Gemini text ──────────────────────────────────────────────────

    def _parse_response(self, text: str, final: bool = False):
        """thinkingテキストから達成/未達成を判定してゲーム状態を更新する"""
        t = text.lower()

        # 日本語キーワード
        has_failed_jp   = "未達成" in text
        has_achieved_jp = "達成" in text and not has_failed_jp

        # 英語キーワード（thinkingが英語の場合のフォールバック）
        fail_words    = ["not achieved", "not completed", "not performed", "not done",
                         "failed", "incomplete", "not waving", "not wink", "not clap",
                         "not raised", "not placed", "not touching", "has not", "did not",
                         "cannot", "not visible", "unable"]
        success_words = ["achieved", "completed", "successfully", "success",
                         "is waving", "is winking", "is clapping", "raised",
                         "performed", "accomplished", "done", "confirmed",
                         "completion", "executed", "execution"]
        has_failed_en   = any(w in t for w in fail_words)
        has_achieved_en = any(w in t for w in success_words) and not has_failed_en

        has_failed   = has_failed_jp   or has_failed_en
        has_achieved = has_achieved_jp or has_achieved_en

        if not has_achieved and not has_failed:
            return  # 判定キーワードなし

        judgement = "未達成" if has_failed else "達成"
        self.waiting_for_ai = False
        self.frozen_wait_time = 0.0
        jp_ok = has_achieved_jp or has_failed_jp
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(f"[{ts}] [Parse] command={self.current_command}  judgement={judgement}  score={self.score}  combo={self.combo}  (jp={jp_ok})")

        # ── ファイルに記録 ────────────────────────────────────────────────
        with open("game.log", "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {judgement:3}  cmd={self.current_command}  score={self.score}  combo={self.combo}  jp={jp_ok}\n")
            f.write(f"       thinking: {text[:120].replace(chr(10),' ')}\n")

        if judgement == "達成" and not self.game_over:
            pts = (1 + self.combo) * 10
            self.score    += pts
            self.combo    += 1
            self.time_limit = max(5.0, self.time_limit - 0.5)
            self.flash_message = f"CLEAR!  +{pts}pt  COMBO x{self.combo}"
            now = time.monotonic()
            self.flash_until        = now + 2.0
            # 次の指令をローカルリストからランダム選択（同じコマンドは避ける）
            choices = [c for c in COMMANDS if c != self.current_command]
            self.current_command    = random.choice(choices)
            self.command_start_time = now
            self.command_changed_at = now   # このタイム以降のフレームのみ判定に使う
            self.pending_frame_time = 0.0   # 古いフレームを無効化
            self.ai_message = "すごい！やったね！"
            print(f"[{ts}] [CLEAR] +{pts}pt  combo={self.combo}  total={self.score}  next→{self.current_command}")
            with open("game.log", "a", encoding="utf-8") as f:
                f.write(f"[{ts}] CLEAR      +{pts}pt  combo={self.combo}  total={self.score}  next={self.current_command}\n")
        elif judgement == "未達成":
            self.ai_message = "もう一度チャレンジ！"
            print(f"[{ts}] [MISS]  cmd={self.current_command}")

    # ── Live API loop (runs as background task) ────────────────────────────

    async def ai_loop(self):
        player = AudioPlayer()
        try:
            while not self.should_stop:
                try:
                    print("[Live API] Connecting...")
                    async with websockets.connect(LIVE_URI) as ws:
                        # ── Setup ─────────────────────────────────────────
                        await ws.send(json.dumps({
                            "setup": {
                                "model": LIVE_MODEL,
                                "system_instruction": {
                                    "parts": [{"text": SYSTEM_PROMPT}]
                                },
                                "generation_config": {
                                    "response_modalities": ["AUDIO"],
                                },
                            }
                        }))
                        r = json.loads(await asyncio.wait_for(ws.recv(), 10))
                        print("[Live API] Connected:", r)

                        # ── Run sender & receiver concurrently ────────────
                        await asyncio.gather(
                            self._sender(ws),
                            self._receiver(ws, player),
                        )

                except (websockets.ConnectionClosed, OSError, Exception) as e:
                    print(f"[Live API] Reconnecting after error: {e}")
                    await asyncio.sleep(2)
        finally:
            player.close()

    async def _sender(self, ws):
        """フレームを定期的に送信するタスク"""
        last_sent = 0.0
        while not self.should_stop:
            now        = time.monotonic()
            frame      = self.pending_frame
            frame_time = self.pending_frame_time

            # 応答待ちが長すぎる場合は再送を許可
            if self.waiting_for_ai and now - self.waiting_since > 1.6:
                self.waiting_for_ai = False
                self.force_resend = True
                self.frozen_wait_time = 0.0

            # コマンド変更後に撮影されたフレームのみ判定に使う（誤判定防止）
            frame_is_fresh = frame_time > self.command_changed_at
            ready_to_send = (not self.waiting_for_ai) and (self.force_resend or now - last_sent > self.min_send_interval)
            if frame is not None and not self.game_over and frame_is_fresh and ready_to_send:
                self.force_resend = False
                self.pending_frame = None
                last_sent = now

                is_wink_cmd = "ウインク" in self.current_command
                img_b64 = self.get_image_base64(frame, is_wink=is_wink_cmd)
                if is_wink_cmd:
                    prompt = (
                        f"現在の指令: 「{self.current_command}」\n"
                        "この映像で、片目だけをつぶる動作（ウインク）ができているか厳密に判定してください。\n"
                        "一瞬でも片目が閉じていれば達成としてよいです。\n"
                        "思考の中で必ず『達成』または『未達成』という日本語を使って判定を示し、"
                        "その後、元気な日本語で短く反応してください。"
                    )
                else:
                    prompt  = (
                        f"現在の指令: 「{self.current_command}」\n"
                        "この映像を見て、プレイヤーが指令を達成したか判定してください。\n"
                        "思考の中で必ず『達成』または『未達成』という日本語を使って判定を示し、"
                        "その後、元気な日本語で短く反応してください。"
                    )
                try:
                    await ws.send(json.dumps({
                        "client_content": {
                            "turns": [{
                                "role": "user",
                                "parts": [
                                    {"text": prompt},
                                    {"inline_data": {
                                        "mime_type": "image/jpeg",
                                        "data": img_b64
                                    }}
                                ]
                            }],
                            "turn_complete": True
                        }
                    }))
                    self.waiting_for_ai = True
                    self.waiting_since = now
                    self.frozen_wait_time = 0.0
                except Exception as e:
                    print(f"[Sender] error: {e}")
                    raise  # ai_loopの再接続ロジックに委ねる

            await asyncio.sleep(0.05)

    async def _receiver(self, ws, player: "AudioPlayer"):
        """Geminiからの応答をストリーミングで受信して即座に処理するタスク"""
        full_text = ""
        judged    = False  # 同一ターン内で二重判定しない
        while not self.should_stop:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
            except asyncio.TimeoutError:
                continue
            except websockets.ConnectionClosed:
                raise  # 外側のai_loop再接続ロジックに委ねる
            except Exception as e:
                print(f"[Receiver] error: {e}")
                raise  # 同様に再接続させる

            d  = json.loads(raw)
            sc = d.get("serverContent", {})
            for part in sc.get("modelTurn", {}).get("parts", []):
                if part.get("text"):
                    full_text += part["text"]
                    # 判定キーワードが届いた瞬間に即時判定（turnComplete待ちなし）
                    if not judged:
                        t = full_text.lower()
                        if ("達成" in full_text or "未達成" in full_text
                                or "achieved" in t or "not achiev" in t
                                or "completed" in t or "did not" in t
                                or "successfully" in t or "failed" in t
                                or "confirmed" in t or "completion" in t
                                or "executed" in t):
                            self._parse_response(full_text)
                            judged = True
                audio = part.get("inlineData", {})
                if audio.get("mimeType", "").startswith("audio"):
                    player.play_chunk(audio["data"])

            if sc.get("turnComplete"):
                if full_text and not judged:
                    # キーワードが来なかった場合のフォールバック
                    self._parse_response(full_text, final=True)
                if full_text:
                    self.empty_turn_count = 0
                    self.waiting_for_ai = False
                    self.frozen_wait_time = 0.0
                else:
                    self.empty_turn_count += 1
                    self.force_resend = True
                    self.command_start_time += 1.2
                    self.waiting_for_ai = False
                    self.frozen_wait_time = 0.0
                    if self.empty_turn_count >= 3:
                        raise RuntimeError("Too many empty turns from Live API")
                ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                print(f"[{ts}] [AI] {full_text[:80]}")
                full_text = ""
                judged    = False  # 次ターン用にリセット
    # ── Main game loop ─────────────────────────────────────────────────────

    async def run(self):
        if not self.cap.isOpened():
            print("Error: Could not open camera.")
            return

        print("--- Gemini Says (Live API) Started! ---")
        self.command_start_time = time.monotonic()
        last_tick = self.command_start_time
        with open("game.log", "a", encoding="utf-8") as f:
            f.write(f"\n{'='*60}\n")
            f.write(f"SESSION START  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"{'='*60}\n")

        cv2.namedWindow("Gemini Says", cv2.WINDOW_NORMAL)
        cv2.resizeWindow("Gemini Says", 1280, 720)

        # Start Live API background task
        loop     = asyncio.get_running_loop()
        ai_task  = asyncio.create_task(self.ai_loop())

        font_cache: dict = {}

        def get_font(size: int):
            if size not in font_cache:
                for fp in [r"C:\Windows\Fonts\meiryo.ttc", r"C:\Windows\Fonts\msgothic.ttc"]:
                    if os.path.exists(fp):
                        font_cache[size] = ImageFont.truetype(fp, size)
                        break
                else:
                    font_cache[size] = self.font_large
            return font_cache[size]

        while True:
            # cap.read()をexecutorで実行しasyncループをブロックしない
            ret, frame = await loop.run_in_executor(None, self.cap.read)
            if not ret:
                await asyncio.sleep(0.05)
                continue

            # run_in_executorは別スレッドで実行されるためバッファ上書き防止に必ずコピー
            self.pending_frame      = frame.copy()
            self.pending_frame_time = time.monotonic()
            current_time = time.monotonic()

            if self.waiting_for_ai:
                freeze = current_time - last_tick
                remaining_freeze = max(0.0, self.max_wait_freeze - self.frozen_wait_time)
                freeze = min(freeze, remaining_freeze)
                if freeze > 0:
                    self.command_start_time += freeze
                    self.frozen_wait_time += freeze

            last_tick = current_time

            # ── Time limit check ──────────────────────────────────────────
            elapsed   = current_time - self.command_start_time
            remaining = max(0.0, self.time_limit - elapsed)
            if elapsed >= self.time_limit and not self.time_over_cooldown:
                self.time_over_cooldown = True
                self.combo = 0
                self.lives -= 1
                ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
                print(f"[{ts}] [TIME OVER] cmd={self.current_command}  lives={self.lives}  score={self.score}")
                with open("game.log", "a", encoding="utf-8") as f:
                    f.write(f"[{ts}] TIME_OVER  cmd={self.current_command}  lives_left={self.lives}  score={self.score}\n")
                if self.lives <= 0:
                    self.game_over = True
                    if self.score > self.high_score:
                        self.high_score = self.score
                        self._save_high_score()
                else:
                    self.flash_message = f"TIME OVER!  ❤ x{self.lives}"
                    self.flash_until   = current_time + 1.5
                    self.command_start_time = current_time
                    loop.call_later(
                        1.6, lambda: setattr(self, "time_over_cooldown", False)
                    )

            # ── Draw UI ───────────────────────────────────────────────────
            h, w = frame.shape[:2]
            cv2.rectangle(frame, (0, 0), (w, 150), (0, 0, 0), -1)

            bar_w     = int(w * remaining / self.time_limit)
            bar_color = (
                (0, 255, 0)   if remaining > self.time_limit * 0.5  else
                (0, 200, 255) if remaining > self.time_limit * 0.25 else
                (0, 0, 255)
            )
            cv2.rectangle(frame, (0, 145), (bar_w, 152), bar_color, -1)

            pil   = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            draw  = ImageDraw.Draw(pil)

            draw.text((10, 8),   f"指令: {self.current_command}",  font=self.font_large, fill=(0, 255, 255))
            draw.text((10, 90),  self.ai_message[:65],              font=self.font_small, fill=(200, 200, 200))
            draw.text((w - 480, 8),  f"SCORE: {self.score}   COMBO: x{self.combo}", font=self.font_small, fill=(255, 220, 0))
            draw.text((w - 160, 55), "❤ " * self.lives + "♡ " * (3 - self.lives),  font=self.font_small, fill=(255, 80, 80))
            time_color = (255, 80, 80) if remaining < self.time_limit * 0.25 else (255, 255, 255)
            draw.text((w - 120, 90), f"{remaining:.1f}s", font=self.font_large, fill=time_color)

            # Live API indicator
            draw.text((10, h - 35), "● LIVE API", font=self.font_small, fill=(255, 60, 60))

            # Flash message
            if current_time < self.flash_until:
                fc = (0, 255, 100) if "CLEAR" in self.flash_message else (255, 80, 80)
                draw.text((w // 2 - 280, h // 2 - 40), self.flash_message, font=get_font(60), fill=fc)

            frame = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)

            # ── Game Over overlay ─────────────────────────────────────────
            if self.game_over:
                overlay = frame.copy()
                cv2.rectangle(overlay, (0, 0), (w, h), (0, 0, 0), -1)
                cv2.addWeighted(overlay, 0.7, frame, 0.3, 0, frame)
                go_pil  = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                go_draw = ImageDraw.Draw(go_pil)
                is_new  = self.score == self.high_score and self.score > 0
                go_draw.text((w//2 - 200, h//2 - 170), "GAME OVER",              font=get_font(80), fill=(255, 60, 60))
                go_draw.text((w//2 - 220, h//2 - 70),  f"SCORE:  {self.score}",  font=get_font(42), fill=(255, 220, 0))
                best_color = (0, 255, 180) if is_new else (0, 220, 255)
                best_label = f"BEST:   {self.high_score}" + (" 🏆 NEW!" if is_new else "")
                go_draw.text((w//2 - 220, h//2 - 10),  best_label,               font=get_font(42), fill=best_color)
                go_draw.text((w//2 - 220, h//2 + 80),  "[R]  もう一度プレイ",    font=get_font(42), fill=(100, 255, 100))
                go_draw.text((w//2 - 220, h//2 + 135), "[Q]  終了",              font=get_font(42), fill=(200, 200, 200))
                frame = cv2.cvtColor(np.array(go_pil), cv2.COLOR_RGB2BGR)

            cv2.imshow("Gemini Says", frame)

            key = cv2.waitKey(1) & 0xFF
            if self.game_over:
                if key == ord("r"):
                    self.reset_game()
                elif key == ord("q"):
                    break
                await asyncio.sleep(0)
                continue

            if key == ord("q"):
                break

            await asyncio.sleep(0)

        self.should_stop = True
        ai_task.cancel()
        try:
            await ai_task
        except (asyncio.CancelledError, Exception):
            pass
        self.cap.release()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    if not API_KEY:
        print("GEMINI_API_KEY is not set.")
    else:
        game = GeminiGame(API_KEY)
        asyncio.run(game.run())

