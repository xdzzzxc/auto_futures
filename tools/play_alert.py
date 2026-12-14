import threading
import sys
from public.print_context import print_context
from public.shared_data import get_data_cache_dir
from pathlib import Path

audio_cache_dir = Path(get_data_cache_dir()).parent.parent / "audio" / "audios"
audio_cache_dir.mkdir(parents=True, exist_ok=True)

AUDIO_CFG = {
    "order": str(audio_cache_dir / "order.wav"),
    "close_profit": str(audio_cache_dir / "close_profit.wav"),
    "close_loss": str(audio_cache_dir / "close_loss.wav"),
    "warn": str(audio_cache_dir / "warn.wav")
}

playsound = None
winsound = None

try:
    from playsound import playsound
except ImportError:
    print_context("音效模块：playsound 未安装，音频文件播放不可用")

if sys.platform == "win32":
    try:
        import winsound
    except ImportError:
        winsound = None

def _play_worker(key: str, freq: int, duration: int):
    wav_path = AUDIO_CFG[key]
    if playsound is not None and Path(wav_path).is_file():
        try:
            playsound(wav_path)
            print_context(f"【音效】播放成功 {key}")
            return
        except Exception as e:
            print_context(f"【音效】音频播放失败，尝试蜂鸣：{e}")
    if winsound is not None:
        try:
            winsound.Beep(freq, duration)
            print_context(f"【音效】系统蜂鸣 {key}")
        except Exception as e:
            print_context(f"【音效】蜂鸣失败：{e}")
    else:
        print_context("【音效】无可用播放方式")

def _play_audio_async(key: str, freq: int, duration: int):
    t = threading.Thread(target=_play_worker, args=(key, freq, duration), daemon=True)
    t.start()

def sound_order():
    _play_audio_async("order", 900, 200)

def sound_close_profit():
    _play_audio_async("close_profit", 1200, 350)

def sound_close_loss():
    _play_audio_async("close_loss", 400, 400)

def sound_warn():
    _play_audio_async("warn", 600, 250)

if __name__ == "__main__":
    import time
    sound_warn()
    # sound_close_profit()
    time.sleep(1)
