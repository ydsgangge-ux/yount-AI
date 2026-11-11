"""
VRM 虚拟形象模块 — 安全加载入口

遵循零侵入原则：加载失败不影响主程序运行。
"""

VRM_AVAILABLE = False
vrm_widget_class = None
desktop_pet_class = None

try:
    from .vrm_widget import VRMWidget
    VRM_AVAILABLE = True
    vrm_widget_class = VRMWidget
except Exception as e:
    print(f"[VRM] 模块加载失败，已跳过: {e}")

try:
    from .desktop_pet import DesktopPet
    desktop_pet_class = DesktopPet
except Exception as e:
    print(f"[VRM] 桌面宠物加载失败，已跳过: {e}")

# 素材驱动桌宠（视频/动图），与 Live2D 二选一，在设置里切换
media_pet_class = None
try:
    from .media_pet import MediaPet
    media_pet_class = MediaPet
except Exception as e:
    print(f"[VRM] 素材桌宠加载失败，已跳过: {e}")
