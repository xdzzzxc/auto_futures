
# audio/play_alert.py
"""
音频告警模块
对外暴露函数：sound_order / sound_profit_close / sound_loss_close / sound_warning
可在任意地方 import 调用，不会污染外部变量
"""
from public.shared_data import get_data_cache_dir
import logging
import sys
from pathlib import Path

logger = logging.getLogger("sound_alert")

# 音频缓存目录，沿用你这一段
audio_cache_dir = Path(get_data_cache_dir()).parent.parent / "audio" / "audios"
audio_cache_dir.mkdir(parents=True, exist_ok=True)
print(audio_cache_dir, type(audio_cache_dir))

# ===================== 配置区：自定义音频文件路径，按需修改 =====================
AUDIO_CFG = {
    "order": str(audio_cache_dir / "order.wav"),
    "close_profit": str(audio_cache_dir / "close_profit.wav"),
    "close_loss": str(audio_cache_dir / "close_loss.wav"),
    "warn": str(audio_cache_dir / "warn.wav")
}

# 预先初始化 winsound
winsound = None
if sys.platform == "win32":
    try:
        import winsound
    except ImportError:
        win_sound = None

# 优先加载playsound，失败回退空函数
try:
    from playsound import playsound
except ImportError:
    def playsound(*args, **kwargs):
        pass


def play_alert_sound(sound_file: str, freq: int = 800, duration: int = 300):
    """
    播放告警音效
    :param sound_file: wav音频文件路径
    :param freq: winsound蜂鸣频率(Hz)
    :param duration: winsound蜂鸣时长(ms)
    """
    # 优先播放音频文件
    try:
        playsound(sound_file)
        logger.debug(f"播放音频成功: {sound_file}")
        return
    except Exception as e:
        logger.warning(f"playsound播放音频失败，切换蜂鸣: {e}")

    # 备选：系统蜂鸣兜底
    if winsound is not None:
        try:
            winsound.Beep(freq, duration)
            logger.debug(f"系统蜂鸣: freq={freq}, duration={duration}")
        except Exception as e:
            logger.error(f"winsound蜂鸣失败: {e}")
    else:
        logger.info("无可用音频播放组件，跳过告警音")


# 场景封装：直接读取AUDIO_CFG配置
def sound_order():
    play_alert_sound(sound_file=AUDIO_CFG["order"], freq=900, duration=200)

def sound_profit_close():
    play_alert_sound(sound_file=AUDIO_CFG["close_profit"], freq=1200, duration=350)

def sound_loss_close():
    play_alert_sound(sound_file=AUDIO_CFG["close_loss"], freq=400, duration=400)

def sound_warning():
    play_alert_sound(sound_file=AUDIO_CFG["warn"], freq=600, duration=250)


if __name__ == "__main__":
    # 自测
    sound_order()
    sound_profit_close()
    sound_loss_close()
    sound_warning()
