"""素材驱动桌宠 —— 把视频/动图丢进情绪文件夹就能用，不依赖 WebEngine。

这是陪伴型桌宠：动作跟着 AI 的**情绪**走，不是工作进度。
情绪目录（目录名就是情绪名，和 emotion_bridge 的表情名一致）：
    idle       平静 / 默认（必须有，其它情绪缺素材时都用它兜底）
    happy      开心（joy / excited / love / gratitude / pride）
    sad        难过（sadness / fear / anxious / shame / lonely / nostalgic）
    angry      生气（anger / disgust / annoyed / frustrated）
    surprised  惊讶（surprise / confused / shocked）
    thinking   好奇思考（curious / thinking）
    speaking   朗读回复时（可选，缺素材则保持当前表情）
    sleepy     长时间没互动（tired / bored，也会自动进入）

情绪动作是"一次性反应"：播一遍就回 idle；idle/thinking/speaking/sleepy 循环播放。

支持格式：mp4 / webm / mov / mkv / avi / m4v / gif / png / apng / webp / jpg。
想要"只看到角色本身"就用带透明通道的 webm（VP9+alpha）或 apng/png；
mp4 没有透明通道，会是一块实心矩形背景。

自动抠像：把绿幕/白底/蓝底的视频丢进情绪文件夹，右键桌宠 →
"自动抠像"，程序按背景色自动分割，生成 <情绪>_01.apng（带透明通道），
原视频改名成 xxx.mp4.source（不再播放，也不会重复处理）。
依赖 opencv-python + numpy，缺依赖时这个菜单项会藏起来。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from PyQt6.QtCore import QPoint, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QImage,
    QPainter,
    QPen,
    QPixmap,
    QPolygon,
)
from PyQt6.QtWidgets import QApplication, QMenu, QWidget

try:
    import imageio_ffmpeg
except Exception:  # 没装依赖时降级成占位图，不影响主程序
    imageio_ffmpeg = None


ACTIONS = ("idle", "happy", "sad", "angry", "surprised", "thinking", "speaking", "sleepy")
ACTION_LABELS = {
    "idle": "平静",
    "happy": "开心",
    "sad": "难过",
    "angry": "生气",
    "surprised": "惊讶",
    "thinking": "好奇思考",
    "speaking": "说话中",
    "sleepy": "困了",
}
# 循环播放的动作；其它（情绪）动作播一遍就回 idle
LOOP_ACTIONS = {"idle", "thinking", "speaking", "sleepy"}
# 一次性情绪反应：播完自动回 idle 的兜底时长
REACTION_MS = 30_000
# 情绪强度低于这个值就不切动作（避免轻微情绪也乱跳）
MIN_INTENSITY = 0.25

MEDIA_EXTS = {
    ".mp4", ".webm", ".mov", ".mkv", ".avi", ".m4v",
    ".gif", ".png", ".apng", ".webp", ".jpg", ".jpeg",
}
# 通常带透明通道的格式，同一动作里优先播它们
ALPHA_EXTS = {".apng", ".webm", ".mov", ".gif", ".png", ".webp"}
# 能用自动抠像处理的"实心背景"素材。
# 故意不含 webm / mov / gif：它们本来就常带透明通道，抠像只会把好素材搞坏。
VIDEO_EXTS = {".mp4", ".avi", ".m4v", ".mkv"}

MAX_SIDE = 400        # 解码输出的最大高度（保护 CPU / 内存）
MAX_FPS = 24          # 播放帧率上限
MAX_ASSET_MB = 60     # 单个素材超过这个体积直接跳过
SEED_MARK = ".builtin_copied"

# 旧版工作状态目录 → 新版情绪目录（首次启动自动迁移）
LEGACY_DIRS = {
    "working": "thinking",
    "error": "sad",
    "success": "happy",
    "sleep": "sleepy",
}

# 情绪 → 动作（key 与 vrm_module/emotion_bridge.py 的表情名保持一致）
EMOTION_TO_ACTION = {
    # ── 开心 ──
    "happy": "happy", "joy": "happy", "excited": "happy", "love": "happy",
    "gratitude": "happy", "grateful": "happy", "pride": "happy",
    "proud": "happy", "amused": "happy", "anticipation": "happy",
    # ── 难过 ──
    "sad": "sad", "sadness": "sad", "fear": "sad", "anxious": "sad",
    "scared": "sad", "worried": "sad", "shame": "sad", "guilty": "sad",
    "lonely": "sad", "nostalgic": "sad",
    # ── 生气 ──
    "angry": "angry", "anger": "angry", "disgust": "angry",
    "disgusted": "angry", "annoyed": "angry", "frustrated": "angry",
    # ── 惊讶 ──
    "surprised": "surprised", "surprise": "surprised",
    "shocked": "surprised", "confused": "surprised",
    # ── 好奇思考 ──
    "curious": "thinking", "thinking": "thinking", "focused": "thinking",
    # ── 困倦 ──
    "tired": "sleepy", "sleepy": "sleepy", "bored": "sleepy",
    # ── 平静 ──
    "neutral": "idle", "calm": "idle", "trust": "idle",
}

_README = """桌宠素材说明（陪伴型 · 情绪驱动）
====================================

每个情绪一个文件夹，把视频/动图丢进去就能用（mp4 / webm / mov / gif / png）。
AI 说话时是什么情绪，桌宠就播哪个文件夹里的素材。
程序自带 idle / thinking / sad 三套内置素材：第一次启动时，某个动作还是空的，
就会把内置素材复制进这个目录（所以你在这里看到的就是它在播的东西）。

不想看内置素材？直接删掉这里的文件即可，删掉之后不会再自动塞回来。
删错了：右键桌宠 → "恢复内置素材"，只补缺失的文件。

  idle/       平静 —— 必须有，其它情绪没有素材时都用它
  happy/      开心（joy / excited / love / 感激 / 得意）
  sad/        难过（伤心 / 害怕 / 焦虑 / 羞耻 / 孤独 / 怀念）
  angry/      生气（愤怒 / 厌恶 / 烦躁）
  surprised/  惊讶（震惊 / 困惑）
  thinking/   好奇思考（发消息后等回复、思考中）
  speaking/   朗读回复时（可选，没有就用当前情绪）
  sleepy/     长时间没互动（困了 / 无聊，也会自动进入）

播放规则：
  * 情绪动作播一遍就回到 idle（一次性反应，像真人做个表情）
  * idle / thinking / speaking / sleepy 是循环播放的
  * 情绪强度低于 0.25 时不会切动作，避免轻微情绪乱跳

格式与透明：
  * 想要"只看到角色本身"→ 用带透明通道的 webm（VP9 + alpha）或 apng/png
  * mp4 没有透明通道，会是一块实心矩形背景（也能用，只是挡视线）
  * gif 只有 1 位透明，边缘会比较硬

自动抠像（不用自己剪）：
  * 把绿幕 / 白底 / 蓝底的 mp4 直接丢进情绪文件夹，右键桌宠 → ✂️ 自动抠像
  * 程序按画面边缘估背景色，逐帧分割、去绿边、自动裁掉多余边距，
    生成 <情绪>_01.apng（透明），原视频改名成 xxx.mp4.source 留档
  * 只处理 mp4 / avi / m4v / mkv；webm / mov / gif 默认已经带透明，不碰
  * 想重新处理某个视频：把 .source 后缀改回来即可
  * 需要 opencv-python + numpy；没装时菜单项不显示
  * 背景不是纯色的实拍画面效果会很差，不适合走这条路

建议：高度 256~512px、单个文件 2~6 秒；同一情绪放多个文件会轮流播放。
"""


# ── 素材目录 ──────────────────────────────────────────────

def _data_root() -> Path:
    try:
        from desktop.config import DATA_ROOT
        return Path(DATA_ROOT)
    except Exception:
        return Path.home() / ".agi-desktop"


def default_asset_root() -> Path:
    root = _data_root() / "pet"
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".write_test"
        probe.touch()
        probe.unlink()
        return root
    except OSError:
        home = Path.home() / ".agi-desktop" / "pet"
        home.mkdir(parents=True, exist_ok=True)
        return home


def bundled_asset_root() -> Path:
    return Path(__file__).resolve().parent / "static" / "pet_assets"


class PetAssets:
    """扫描素材目录，按动作归类；首次运行把仓库内置素材铺进用户目录。"""

    def __init__(self, root: Path | None = None):
        self.root = root or default_asset_root()
        self.bundled = bundled_asset_root()
        self.ensure()
        self.migrate()
        self.seed()

    def migrate(self) -> int:
        """旧版工作状态目录 → 新版情绪目录，避免升级后素材"消失"。"""
        moved = 0
        for old, new in LEGACY_DIRS.items():
            src = self.root / old
            if not src.is_dir():
                continue
            try:
                dst = self.root / new
                dst.mkdir(parents=True, exist_ok=True)
                for item in list(src.iterdir()):
                    if not (item.is_file() and item.suffix.lower() in MEDIA_EXTS):
                        continue
                    target = dst / item.name
                    if target.exists():
                        continue
                    try:
                        shutil.move(str(item), str(target))
                        moved += 1
                    except OSError:
                        pass
                src.rmdir()          # 只在已经空了的时候才删掉
            except OSError:
                pass
        return moved

    def ensure(self) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            for action in ACTIONS:
                (self.root / action).mkdir(exist_ok=True)
            readme = self.root / "README.txt"
            if not readme.exists():
                readme.write_text(_README, encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def _scan(folder: Path) -> list[Path]:
        if not folder.is_dir():
            return []
        try:
            items = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in MEDIA_EXTS]
        except OSError:
            return []
        result = []
        for p in items:
            try:
                if p.stat().st_size > MAX_ASSET_MB * 1024 * 1024:
                    continue
            except OSError:
                continue
            result.append(p)
        return sorted(result, key=lambda p: (0 if p.suffix.lower() in ALPHA_EXTS else 1, p.name.lower()))

    def seed(self, force: bool = False) -> int:
        """把内置素材复制进用户素材目录；force=True 时只补缺失文件。"""
        if self.bundled == self.root or not self.bundled.is_dir():
            return 0
        marker = self.root / SEED_MARK
        if marker.exists() and not force:
            return 0

        copied = 0
        for action in ACTIONS:
            src_dir = self.bundled / action
            if not src_dir.is_dir():
                continue
            if not force and self._scan(self.root / action):
                continue                    # 用户已经放了自己的素材，不打扰
            for src in self._scan(src_dir):
                dst = self.root / action / src.name
                if dst.exists():
                    continue
                try:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
                    copied += 1
                except OSError:
                    pass
        try:
            marker.write_text("内置素材已铺到本目录，删掉其中文件即可不再显示。\n", encoding="utf-8")
        except OSError:
            pass
        return copied

    def files(self, action: str) -> list[Path]:
        return self._scan(self.root / action)

    def count(self, action: str) -> int:
        return len(self.files(action))


# ── 视频解码 ──────────────────────────────────────────────

def _ffmpeg_exe() -> str:
    if imageio_ffmpeg is not None:
        try:
            return imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            pass
    return "ffmpeg"


def _popen_flags() -> dict:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def probe_video(path: str | Path) -> tuple[int, int, float]:
    """用 ffmpeg 的流信息读分辨率与帧率。"""
    try:
        proc = subprocess.run(
            [_ffmpeg_exe(), "-hide_banner", "-i", str(path)],
            capture_output=True, text=True, errors="replace", timeout=20,
            **_popen_flags(),
        )
        text = proc.stderr or ""
    except Exception as e:
        raise RuntimeError(f"无法启动 ffmpeg：{e}") from e

    size = None
    for m in re.finditer(r"(\d{2,5})x(\d{2,5})", text):
        w, h = int(m.group(1)), int(m.group(2))
        if 16 <= w <= 8192 and 16 <= h <= 8192:
            size = (w, h)
            break
    if size is None:
        raise RuntimeError("无法读取视频尺寸（可能是坏文件）")

    fps = 15.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*fps", text)
    if m:
        try:
            fps = float(m.group(1))
        except ValueError:
            pass
    if not (1.0 <= fps <= 120.0):
        fps = 15.0
    return size[0], size[1], fps


def _decoder_candidates(path: str | Path) -> list[list[str]]:
    """带 alpha 的 webm 必须用 libvpx 解码器，内置解码器会丢掉透明通道。"""
    if Path(path).suffix.lower() == ".webm":
        return [["-c:v", "libvpx-vp9"], ["-c:v", "libvpx"], []]
    return [[]]


class FrameThread(QThread):
    """后台解码：自己起 ffmpeg 输出 RGBA rawvideo，逐帧推给 UI。"""

    frame = pyqtSignal(QImage)
    failed = pyqtSignal(str)
    looped = pyqtSignal()

    def __init__(self, path: Path, loop: bool = True, parent=None):
        super().__init__(parent)
        self._path = str(path)
        self._loop = loop
        self._stop = False
        self._ack = threading.Event()

    def stop(self):
        self._stop = True
        self._ack.set()

    def ack(self):
        self._ack.set()

    def run(self):
        try:
            src_w, src_h, src_fps = probe_video(self._path)
        except Exception as e:
            self.failed.emit(str(e))
            return

        out_h = min(MAX_SIDE, src_h)
        out_w = max(2, int(round(src_w * out_h / src_h / 2)) * 2)
        stride = out_w * 4
        frame_bytes = stride * out_h
        target_fps = max(1.0, min(float(MAX_FPS), src_fps))
        frame_interval = 1.0 / target_fps

        candidates = _decoder_candidates(self._path)
        cand = 0
        while not self._stop:
            cmd = [
                _ffmpeg_exe(), "-hide_banner", "-v", "error",
                *candidates[cand],
                "-i", self._path,
                "-an",
                "-vf", f"scale=-2:min({MAX_SIDE}\\,ih)",
                "-r", str(int(round(target_fps))),
                "-f", "rawvideo", "-pix_fmt", "rgba", "-",
            ]
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    **_popen_flags(),
                )
            except Exception as e:
                self.failed.emit(str(e))
                return

            frames = 0
            next_at = time.perf_counter()
            try:
                while not self._stop:
                    buf = proc.stdout.read(frame_bytes)
                    if not buf or len(buf) < frame_bytes:
                        break
                    img = QImage(buf, out_w, out_h, stride, QImage.Format.Format_RGBA8888).copy()
                    self._ack.clear()
                    self.frame.emit(img)
                    self._ack.wait(0.25)      # 等 UI 画完再取下一帧，避免事件队列堆积
                    frames += 1
                    next_at += frame_interval
                    wait = next_at - time.perf_counter()
                    if wait > 0:
                        self.msleep(int(wait * 1000))
                    else:
                        next_at = time.perf_counter()
            except Exception as e:
                if not self._stop:
                    self.failed.emit(str(e))
                return
            finally:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass

            if frames == 0 and cand + 1 < len(candidates):
                cand += 1
                continue
            if self._stop or not self._loop or frames <= 1:
                return
            self.looped.emit()
            self.msleep(40)


# ── 自动抠像 ──────────────────────────────────────────────

def load_matte():
    """找 pet_matte 模块；没装 opencv/numpy 时返回 None。"""
    try:
        from . import pet_matte
        return pet_matte
    except Exception:  # noqa: BLE001
        pass
    try:
        import pet_matte  # type: ignore[import-not-found]
        return pet_matte
    except Exception:  # noqa: BLE001
        return None


def matte_available() -> bool:
    """自动抠像依赖 cv2 / numpy，缺了就把菜单项藏起来。"""
    return load_matte() is not None


class MatteThread(QThread):
    """后台批量抠像：把各情绪文件夹里的实心背景视频转成透明 APNG。

    成功后把原视频改名为 xxx.mp4.source —— 后缀不在 MEDIA_EXTS 里，
    桌宠不会再去播放那块不透明矩形，但用户随时可以改回来。
    """

    progress = pyqtSignal(int, str)
    done = pyqtSignal(int, int)

    def __init__(self, root: Path, parent=None):
        super().__init__(parent)
        self._root = Path(root)
        self._stop = False

    def stop(self):
        self._stop = True

    def _jobs(self) -> list[tuple[str, Path]]:
        jobs: list[tuple[str, Path]] = []
        for action in ACTIONS:
            folder = self._root / action
            if not folder.is_dir():
                continue
            try:
                items = sorted(folder.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for p in items:
                if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
                    jobs.append((action, p))
        return jobs

    @staticmethod
    def _target(action: str, src: Path) -> Path:
        """输出名沿用 idle_01.apng 这种格式，已存在就往后顺延。"""
        used = set()
        try:
            used = {p.name.lower() for p in src.parent.iterdir()}
        except OSError:
            pass
        n = 1
        while f"{action}_{n:02d}.apng" in used:
            n += 1
        return src.parent / f"{action}_{n:02d}.apng"

    def run(self):
        jobs = self._jobs()
        if not jobs:
            self.done.emit(0, 0)
            return

        matte = load_matte()
        if matte is None:
            self.progress.emit(0, "缺少抠像依赖（需要 opencv-python 和 numpy）")
            self.done.emit(0, 0)
            return

        ok = 0
        for idx, (action, src) in enumerate(jobs):
            if self._stop:
                break
            base = int(idx * 100 / len(jobs))
            span = max(1, int(100 / len(jobs)))

            def report(pct: int, msg: str, _b=base, _s=span, _n=src.name):
                self.progress.emit(min(99, _b + int(pct * _s / 100)), f"{_n} · {msg}")

            result = matte.auto_matte(
                src, self._target(action, src),
                progress=report, should_stop=lambda: self._stop,
            )
            if not result.ok:
                if self._stop:
                    break
                self.progress.emit(min(99, base + span), f"{src.name} 抠像失败：{result.message}")
                continue

            ok += 1
            try:
                src.rename(src.with_name(src.name + ".source"))
            except OSError:
                pass
            self.progress.emit(min(99, base + span), f"完成 {src.name} → {Path(result.output).name}")
        self.done.emit(ok, len(jobs))


# ── 桌宠窗口 ──────────────────────────────────────────────

class MediaPet(QWidget):
    """透明、无边框、置顶的小窗口：左键拖动、右键菜单、滚轮+Ctrl 调大小。"""

    SIZES = (120, 160, 220, 300)

    def __init__(self, parent=None, width=None, height=None):
        super().__init__(None)
        self.setWindowTitle("桌宠")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)

        self._assets = PetAssets()
        self._thread: FrameThread | None = None
        self._pixmap: QPixmap | None = None
        self._aspect = 1.0
        self._state = ""
        self._file_idx = 0
        self._drag_offset: QPoint | None = None
        self._press_pos: QPoint | None = None
        self._notice = ""
        self._matte_thread: MatteThread | None = None
        self._matte_note = ""       # 抠像进度提示，画在画面底部

        cfg = self._load_cfg()
        self._size = int(cfg.get("pet_size", 220) or 220)
        self.resize(self._size, self._size)

        self._revert_timer = QTimer(self)
        self._revert_timer.setSingleShot(True)
        self._revert_timer.timeout.connect(lambda: self.set_state("idle", force=True))

        self._sleep_timer = QTimer(self)
        self._sleep_timer.setSingleShot(True)
        self._sleep_timer.timeout.connect(self._maybe_sleep)

        self._restore_position()
        self.set_state("idle", force=True)
        print("[MediaPet] 素材桌宠已创建", flush=True)

    # ── 配置 ──
    @staticmethod
    def _load_cfg() -> dict:
        try:
            from desktop.config import load_config
            return load_config()
        except Exception:
            return {}

    def _save_cfg(self, patch: dict):
        try:
            from desktop.config import load_config, save_config
            cfg = load_config()
            cfg.update(patch)
            save_config(cfg)
        except Exception:
            pass

    # ── 位置 ──
    def _restore_position(self):
        cfg = self._load_cfg()
        x, y = cfg.get("pet_pos_x"), cfg.get("pet_pos_y")
        if x is not None and y is not None:
            self.move(int(x), int(y))
            return
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.move(geo.right() - self.width() - 60, geo.bottom() - self.height() - 80)

    def _save_position(self):
        self._save_cfg({"pet_pos_x": self.pos().x(), "pet_pos_y": self.pos().y()})

    # ── 状态机 ──
    def set_state(self, state: str, force: bool = False):
        state = state if state in ACTIONS else "idle"
        if not force and state == self._state:
            return
        self._state = state
        self._file_idx = 0
        self._revert_timer.stop()
        self._sleep_timer.stop()
        self._start_current()

        if state not in LOOP_ACTIONS:
            self._revert_timer.start(REACTION_MS)   # 情绪是一次性反应，兜底回空闲
        elif state in ("thinking", "speaking"):
            self._sleep_timer.start(300_000)
        elif state == "idle":
            self._sleep_timer.start(180_000)

    def _maybe_sleep(self):
        if self._state in ("idle", "thinking", "speaking"):
            self.set_state("sleepy", force=True)

    def _pick_file(self, state: str) -> Path | None:
        files = self._assets.files(state)
        if not files and state != "idle":
            files = self._assets.files("idle")
        if not files:
            return None
        return files[self._file_idx % len(files)]

    def _start_current(self):
        self._stop_thread()
        if not self.isVisible():
            self._pixmap = None
            return
        path = self._pick_file(self._state)
        if path is None:
            self._pixmap = None
            self._notice = "把视频放进素材文件夹\n右键 → 打开素材文件夹"
            self.update()
            return

        self._notice = ""
        loop = self._state in LOOP_ACTIONS
        thread = FrameThread(path, loop=loop, parent=self)
        self._thread = thread
        thread.frame.connect(self._on_frame)
        thread.failed.connect(self._on_decode_error)
        thread.finished.connect(lambda t=thread: self._on_playback_finished(t))
        if loop:
            thread.looped.connect(lambda t=thread: self._advance_asset(t))
        thread.start()

    def _on_playback_finished(self, thread: FrameThread):
        if thread is not self._thread:
            return
        if self._state not in LOOP_ACTIONS:
            self.set_state("idle", force=True)   # 情绪反应播完 → 回到平静

    def _advance_asset(self, thread: FrameThread):
        if thread is not self._thread:
            return
        if self._assets.count(self._state) > 1:
            self._file_idx += 1
            self._start_current()

    def _stop_thread(self):
        if self._thread is None:
            return
        thread, self._thread = self._thread, None
        try:
            thread.stop()
            thread.ack()
            thread.wait(1200)
        except Exception:
            pass

    def _on_frame(self, img: QImage):
        self._pixmap = QPixmap.fromImage(img)
        if self._thread is not None:
            self._thread.ack()
        if img.height() > 0:
            aspect = img.width() / img.height()
            if abs(aspect - self._aspect) > 0.01:
                self._aspect = aspect
                self._fit_window()
        self.update()

    def _on_decode_error(self, message: str):
        self._notice = f"素材读取失败\n{message[:60]}"
        if self._thread is not None:
            self._thread.ack()
        self.update()

    # ── 绘制 ──
    def paintEvent(self, event):  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if self._pixmap is not None and not self._pixmap.isNull():
            scaled = self._pixmap.scaled(
                self.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = (self.width() - scaled.width()) // 2
            y = (self.height() - scaled.height()) // 2
            painter.drawPixmap(x, y, scaled)
            self._paint_matte_note(painter)
            return

        # 没素材时的占位（简笔鱼 + 提示）
        w, h = self.width(), self.height()
        body = (int(w * 0.18), int(h * 0.34), int(w * 0.5), int(h * 0.3))
        painter.setPen(QPen(QColor("#58a6ff"), 2))
        painter.setBrush(QColor(88, 166, 255, 40))
        painter.drawEllipse(*body)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(88, 166, 255, 60))
        tail_x = body[0] + body[2] - 4
        tail_y = body[1] + body[3] // 2
        painter.drawPolygon(QPolygon([
            QPoint(tail_x, tail_y),
            QPoint(tail_x + int(w * 0.12), tail_y - int(h * 0.07)),
            QPoint(tail_x + int(w * 0.12), tail_y + int(h * 0.07)),
        ]))
        painter.setBrush(QColor("#f0f6fc"))
        eye = max(3, int(w * 0.02))
        painter.drawEllipse(QPoint(body[0] + int(w * 0.1), tail_y - int(h * 0.04)), eye, eye)

        painter.setPen(QColor("#8b949e"))
        font = QFont()
        font.setPointSize(8)
        painter.setFont(font)
        if self._notice:
            painter.drawText(
                int(w * 0.06), int(h * 0.70), int(w * 0.88), int(h * 0.26),
                int(Qt.AlignmentFlag.AlignHCenter) | int(Qt.AlignmentFlag.AlignTop)
                | int(Qt.TextFlag.TextWordWrap),
                self._notice,
            )
        self._paint_matte_note(painter)

    def _paint_matte_note(self, painter: QPainter):
        """抠像进度：半透明黑底 + 一行小字，压在画面底部。"""
        if not self._matte_note:
            return
        w, h = self.width(), self.height()
        box_h = min(54, max(30, h // 4))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 150))
        painter.drawRoundedRect(0, h - box_h, w, box_h, 6, 6)
        painter.setPen(QColor("#e6edf3"))
        font = QFont()
        font.setPointSize(7)
        painter.setFont(font)
        painter.drawText(
            4, h - box_h, w - 8, box_h,
            int(Qt.AlignmentFlag.AlignCenter) | int(Qt.TextFlag.TextWordWrap),
            self._matte_note,
        )

    # ── 交互 ──
    def mousePressEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = event.globalPosition().toPoint()
            self._drag_offset = self._press_pos - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):  # noqa: N802
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event):  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            release = event.globalPosition().toPoint()
            moved = self._press_pos is not None and (release - self._press_pos).manhattanLength() > 4
            self._drag_offset = None
            self._press_pos = None
            self._save_position()
            if not moved:
                self._poke()
            event.accept()

    def wheelEvent(self, event):  # noqa: N802
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            sizes = self.SIZES
            idx = min(range(len(sizes)), key=lambda i: abs(sizes[i] - self._size))
            idx = max(0, min(len(sizes) - 1, idx + (-1 if event.angleDelta().y() > 0 else 1)))
            self._resize_to(sizes[idx])
            event.accept()

    def _poke(self):
        """点一下：先在同一情绪里轮换素材，没有别的就换一个有素材的情绪。"""
        if self._thread is not None and self._assets.count(self._state) > 1:
            self._file_idx += 1
            self._start_current()
            return
        order = ("happy", "surprised", "thinking", "angry", "sad", "idle")
        for candidate in order:
            if candidate != self._state and self._assets.files(candidate):
                self.set_state(candidate, force=True)
                return
        self.set_state(self._state or "idle", force=True)

    def _resize_to(self, size: int):
        self._size = size
        self._save_cfg({"pet_size": size})
        self._fit_window()
        self.update()

    def _fit_window(self):
        """窗口收敛到 size×size 内：宽幅按宽度算，竖幅按高度算，以脚底中点为锚点。"""
        size = max(48, int(self._size))
        aspect = self._aspect if self._aspect > 0 else 1.0
        if aspect >= 1.0:
            w, h = size, max(24, int(round(size / aspect)))
        else:
            w, h = max(24, int(round(size * aspect))), size
        if (w, h) == (self.width(), self.height()):
            return
        foot = QPoint(self.geometry().center().x(), self.geometry().bottom())
        self.resize(w, h)
        self.move(foot.x() - w // 2, foot.y() - h + 1)

    def contextMenuEvent(self, event):  # noqa: N802
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu{background:#161b22;color:#c9d1d9;border:1px solid #30363d;padding:4px;}"
            "QMenu::item{padding:5px 18px;border-radius:3px;}"
            "QMenu::item:selected{background:#1f6feb;color:#fff;}"
        )
        for action in ACTIONS:
            act = menu.addAction(f"{ACTION_LABELS[action]}（{self._assets.count(action)} 个素材）")
            act.setCheckable(True)
            act.setChecked(self._state == action)
            act.triggered.connect(lambda _c=False, a=action: self.set_state(a, force=True))
        menu.addSeparator()
        menu.addAction("📂 打开素材文件夹（删表情就在这里删）", self._open_assets)
        menu.addAction("♻️ 恢复内置素材", self._restore_bundled)
        if matte_available():
            if self._matte_thread is None:
                act = menu.addAction("✂️ 自动抠像（去掉纯色背景）", self._start_matte)
                act.setEnabled(self._has_pending_video())
            else:
                menu.addAction("⏹ 停止抠像", self._stop_matte)
        size_menu = menu.addMenu("大小")
        for size in self.SIZES:
            act = size_menu.addAction(f"{size} px")
            act.setCheckable(True)
            act.setChecked(self._size == size)
            act.triggered.connect(lambda _c=False, s=size: self._resize_to(s))
        menu.addSeparator()
        menu.addAction("❌ 关闭桌宠", self.hide)
        menu.exec(event.globalPos())

    def _open_assets(self):
        try:
            self._assets.ensure()
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._assets.root)))
        except Exception:
            pass

    def _restore_bundled(self):
        self._assets.seed(force=True)
        self._file_idx = 0
        self._start_current()

    # ── 自动抠像 ──────────────────────────────────────────────
    def _has_pending_video(self) -> bool:
        for action in ACTIONS:
            for p in self._assets.files(action):
                if p.suffix.lower() in VIDEO_EXTS:
                    return True
        return False

    def _start_matte(self):
        if self._matte_thread is not None:
            return
        self._stop_thread()          # 解码线程别再抢同一个文件
        self._matte_note = "准备抠像…"
        self.update()
        self._matte_thread = MatteThread(self._assets.root, parent=self)
        self._matte_thread.progress.connect(self._on_matte_progress)
        self._matte_thread.done.connect(self._on_matte_finished)
        self._matte_thread.start()

    def _stop_matte(self):
        if self._matte_thread is not None:
            self._matte_thread.stop()
            self._matte_note = "正在停止…"
            self.update()

    def _on_matte_progress(self, pct: int, message: str):
        self._matte_note = f"抠像 {pct}%\n{message}"
        self.update()

    def _on_matte_finished(self, ok: int, total: int):
        thread = self._matte_thread
        self._matte_thread = None
        if thread is not None:
            thread.wait(2000)
            thread.deleteLater()
        if total == 0:
            self._matte_note = "没有需要抠像的视频"
        else:
            self._matte_note = f"抠像结束：{ok}/{total} 个成功"
        self._pixmap = None
        self._start_current()
        QTimer.singleShot(6000, self._clear_matte_note)

    def _clear_matte_note(self):
        if self._matte_thread is None:
            self._matte_note = ""
            self.update()

    # ── 显隐 ──
    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self.set_state(self._state or "idle", force=True)

    def hideEvent(self, event):  # noqa: N802
        self._stop_thread()
        super().hideEvent(event)

    def closeEvent(self, event):  # noqa: N802
        self._save_position()
        self._stop_thread()
        if self._matte_thread is not None:
            self._matte_thread.stop()
            self._matte_thread.wait(3000)
            self._matte_thread = None
        super().closeEvent(event)

    # ── 兼容 Live2D / VRM 的接口 ──
    def set_emotion(self, emotion: str, intensity: float = 1.0,
                    secondary: str = None, valence: float = 0.0):
        """按 AI 的情绪切整套表情素材（素材桌宠没有逐帧表情）。

        情绪强度低于 MIN_INTENSITY 时保持平静，避免轻微情绪也乱跳；
        开心/难过/生气/惊讶属于一次性反应，播一遍就回 idle。
        """
        action = self._emotion_action(emotion)
        if action == "idle" and secondary:
            action = self._emotion_action(secondary)
        try:
            strong_enough = float(intensity) >= MIN_INTENSITY
        except (TypeError, ValueError):
            strong_enough = True
        if not strong_enough:
            action = "idle"

        if action in ("happy", "sad", "angry", "surprised"):
            self._play_reaction(action)
        else:
            self.set_state(action)

    @staticmethod
    def _emotion_action(emotion: str) -> str:
        return EMOTION_TO_ACTION.get((emotion or "").strip().lower(), "idle")

    def _play_reaction(self, action: str):
        """一次性情绪反应：即使还停在同一情绪也要重播，然后回 idle。"""
        if not self._assets.files(action):
            self.set_state("idle")
            return
        self._revert_timer.stop()
        self._sleep_timer.stop()
        self._state = action
        self._file_idx = 0
        self._start_current()
        self._revert_timer.start(REACTION_MS)

    def set_speaking(self, is_speaking: bool):
        # 说话状态由 start_lip_sync / stop_lip_sync 驱动，这里不抢占
        pass

    def start_lip_sync(self, text: str, duration_sec: float = 5.0):
        if self._assets.files("speaking"):
            self.set_state("speaking", force=True)

    def stop_lip_sync(self):
        if self._state == "speaking":
            self.set_state("idle", force=True)
