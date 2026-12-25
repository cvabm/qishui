# -*- coding: utf-8 -*-
"""
汽水音乐自动看广告（纯 UI 自动化）

通道：
  主通道 —— adb exec-out screencap + RapidOCR（视频广告是持续渲染的 SurfaceView，
            uiautomator 等不到 idle，实测必然失败，所以 OCR 才是主通道）
  可选   —— adb shell uiautomator dump（部分设备/静态页可用，启动时自动探测，
            连续失败会自动关闭）
  附加   —— input keyevent 164 静音（退出恢复）

声明：只点击界面上真实存在的按钮，不修改 App、不伪造广告观看进度、不加速播放。
      广告该播多久还是多久，本脚本只负责替你点“领取奖励 / 继续观看 / 跳过”。
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime

# Windows 控制台默认 GBK，强制 UTF-8 避免中文 print 报错
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ================== 配置区 ==================
# 领奖目标（按优先级，先点靠前的）
REWARD_TARGETS = ["领取奖励", "继续观看"]
# 关闭类目标：广告结束页右上角的「领取成功 ×」胶囊，点它才会关掉广告、弹出奖励弹窗
CLOSE_TARGETS = ["领取成功", "退出不看了"]
# 「xx秒后 / xx s 后进入直播间 [取消]」：文字需同时含倒计时和「进入直播间」，
# 避免把普通横幅「点击进入直播间」也当成自动跳转

# 跳过目标（仅当广告本身允许跳过时才会出现）
SKIP_TARGETS = ["跳过广告", "跳过", "关闭广告"]
ENABLE_SKIP = True          # 提前点“跳过”有可能拿不到奖励，视情况关掉

USE_UIAUTOMATOR = False     # True / False / "auto"。默认关：它看不到弹窗等覆盖层，会抢占 OCR
OCR_SCORE = 0.5             # OCR 置信度下限
FUZZY = True                # 允许轻微识别误差
POLL_INTERVAL = 0.1         # 每轮间隔（截图+OCR 本身约 0.8~1.5s）
CLICK_COOLDOWN = 1.0        # 点击后冷却；过短易重复点击
CLICK_DEDUP_WINDOW = 5.0    # 同目标同坐标去重窗口；须大于“冷却+一轮OCR”(~3.4s)，否则一轮后又会点同一下
NO_COOLDOWN_TARGETS = {"领取成功"}  # 点完不等冷却立刻下一轮（领奖弹窗能早点出来）
LIVE_ROOM_MARKERS = ("关注", "更多直播")  # 已在直播间的顶栏特征文字（OCR）→ 按返回键秒退
LIVE_ROOM_TOP = 0.25        # 顶栏区域：屏幕上方 25%
STUCK_BACK_ROUNDS = 20      # 未知页面防卡死：连续 N 轮无目标且画面文字不变→按一次返回键（0=关闭）
MUTE_ON_START = True        # 启动即静音，退出时恢复原音量
OCR_MAX_WIDTH = 720         # OCR 缩放宽度（太小会漏「取消」等小字，别低于 600）
SAVE_CLICK_DEBUG = True     # 命中时保存标注截图
DUMP_PATH = "/sdcard/qishui_dump.xml"
UIA_TIMEOUT = 4             # uiautomator 单次超时；失败会浪费这么久，所以探测后就别频繁试
UIA_MAX_FAIL = 3            # 连续失败几次后自动关闭 uiautomator

# 各目标允许点击的区域（相对屏幕宽高 0~1）
TARGET_ROI = {
    "领取奖励": {"x": (0.20, 0.80), "y": (0.30, 0.78)},
    "继续观看": {"x": (0.20, 0.80), "y": (0.30, 0.78)},
    "领取成功": {"x": (0.55, 1.00), "y": (0.00, 0.20)},
    "退出不看了": {"x": (0.00, 1.00), "y": (0.80, 1.00)},
    "跳过广告": {"x": (0.55, 1.00), "y": (0.00, 0.20)},
    "跳过":     {"x": (0.55, 1.00), "y": (0.00, 0.20)},
    "关闭广告": {"x": (0.55, 1.00), "y": (0.00, 0.20)},
}
CENTER_TARGETS = {"领取奖励", "继续观看"}
# ===========================================

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEBUG_DIR = os.path.join(SCRIPT_DIR, "debug_clicks")

click_seq = 0
ocr_engine = None
screen_cache = None
muted = False
saved_volume = None
uia_ok = None
uia_fails = 0
last_click = {"target": None, "x": -1, "y": -1, "ts": 0.0}


# ------------------------- adb 基础 -------------------------
def adb(args, binary=False, timeout=20):
    """执行 adb 命令，失败/超时返回 None"""
    try:
        r = subprocess.run(["adb"] + args, capture_output=True, timeout=timeout)
        if r.returncode != 0:
            return None
        return r.stdout if binary else r.stdout.decode("utf-8", "ignore")
    except Exception:
        return None


def screen_size():
    """返回逻辑分辨率 (宽, 高)。
    注意：wm size 可能同时有 Physical 和 Override，screencap / input tap 用的是
    Override（逻辑分辨率），所以取最后一个匹配值。"""
    global screen_cache
    if screen_cache:
        return screen_cache
    out = adb(["shell", "wm", "size"]) or ""
    ms = re.findall(r"(\d+)x(\d+)", out)
    screen_cache = (int(ms[-1][0]), int(ms[-1][1])) if ms else (1080, 2400)
    return screen_cache


def set_screen_size(w, h):
    global screen_cache
    if w and h:
        screen_cache = (int(w), int(h))


# ------------------------- 文字匹配 -------------------------
def normalize_text(s):
    if not s:
        return ""
    s = s.strip().replace(" ", "").replace("\u3000", "")
    s = re.sub(r"[×xX✕✖·•\|丨\[\]【】()（）\d:：，,。.]+$", "", s)
    s = re.sub(r"^[×xX✕✖·•\|丨]+", "", s)
    s = s.replace("领収", "领取").replace("领职", "领取").replace("领敢", "领取")
    s = s.replace("奨", "奖").replace("奬", "奖").replace("勵", "励")
    return s


TITLE_KEYWORDS = ("秒", "解锁", "后可领取", "第")  # 标题/倒计时文字，绝不当按钮点


def text_match(recognized, target):
    a = normalize_text(recognized)
    b = normalize_text(target)
    if not a:
        return False
    # 过滤标题/倒计时（如「14秒后可领取奖励」「再看5秒继续解锁」「第7日免费听」），
    # 否则「14秒后可领取奖励」会被「领取奖励」子串匹配，卡死循环
    if any(k in a for k in TITLE_KEYWORDS):
        return False
    if a == b or b in a:
        return True
    # 识别结果比目标短时，只允许 3 字以上的子串（避免“广告”误配“关闭广告”）
    if len(a) >= 3 and a in b:
        return True
    if not FUZZY:
        return False
    hit = sum(1 for ch in b if ch in a)
    return hit >= max(2, len(b) - 1)


def in_roi(cx, cy, sw, sh, target):
    roi = TARGET_ROI.get(target, {"x": (0.0, 1.0), "y": (0.0, 1.0)})
    (x0, x1), (y0, y1) = roi["x"], roi["y"]
    return x0 * sw <= cx <= x1 * sw and y0 * sh <= cy <= y1 * sh


# ------------------------- 通道一：OCR（主） -------------------------
def ocr_available():
    try:
        import cv2  # noqa: F401
        import numpy  # noqa: F401
        from rapidocr_onnxruntime import RapidOCR  # noqa: F401
        return True
    except Exception:
        return False


def get_ocr():
    global ocr_engine
    if ocr_engine is None:
        from rapidocr_onnxruntime import RapidOCR
        ocr_engine = RapidOCR()
    return ocr_engine


def screenshot():
    import cv2
    import numpy as np
    data = adb(["exec-out", "screencap", "-p"], binary=True, timeout=10)
    if not data:
        return None
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is not None:
        h, w = img.shape[:2]
        set_screen_size(w, h)  # 以真实截图为准，避免 wm size 分辨率不一致
    return img


def ocr_nodes(screen):
    """返回 [(label, cx, cy), ...]，坐标为原图像素"""
    import cv2
    import numpy as np
    h, w = screen.shape[:2]
    scale = 1.0
    img = screen
    if w > OCR_MAX_WIDTH:
        scale = OCR_MAX_WIDTH / float(w)
        img = cv2.resize(screen, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    result, _ = get_ocr()(img, use_cls=False)
    if not result:
        return []
    inv = 1.0 / scale
    items = []
    for row in result:
        if not row or len(row) < 3:
            continue
        box, text, score = row[0], row[1], float(row[2])
        if score < OCR_SCORE:
            continue
        pts = np.array(box, dtype=np.float32)
        cx = float(pts[:, 0].mean()) * inv
        cy = float(pts[:, 1].mean()) * inv
        x1 = int(round(float(pts[:, 0].min()) * inv))
        x2 = int(round(float(pts[:, 0].max()) * inv))
        y1 = int(round(float(pts[:, 1].min()) * inv))
        y2 = int(round(float(pts[:, 1].max()) * inv))
        items.append((str(text), int(round(cx)), int(round(cy)), x1, y1, x2, y2))
    return items


# ------------------------- 通道二：uiautomator（可选） -------------------------
def dump_nodes(timeout=20):
    """返回 [(label, cx, cy), ...]；失败返回 None"""
    adb(["shell", "rm", "-f", DUMP_PATH], timeout=timeout)
    adb(["shell", "uiautomator", "dump", "--compressed", DUMP_PATH], timeout=timeout)
    xml = adb(["shell", "cat", DUMP_PATH], timeout=timeout)
    if not xml or "<hierarchy" not in xml:
        return None
    xml = xml[xml.find("<hierarchy"):]
    end = xml.rfind(">")
    if end > 0:
        xml = xml[: end + 1]
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return None

    nodes = []
    for n in root.iter("node"):
        label = (n.get("text") or "").strip() or (n.get("content-desc") or "").strip()
        if not label:
            continue
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", n.get("bounds") or "")
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        nodes.append((label, (x1 + x2) // 2, (y1 + y2) // 2, x1, y1, x2, y2))
    return nodes


def uia_available():
    """启动探测一次；失败则本次会话关闭。"""
    global uia_ok
    if uia_ok is not None:
        return uia_ok
    if USE_UIAUTOMATOR is False:
        uia_ok = False
    elif USE_UIAUTOMATOR is True:
        uia_ok = True
    else:
        print("· 探测 uiautomator …")
        t = time.time()
        uia_ok = dump_nodes(timeout=UIA_TIMEOUT) is not None
        print(f"  {'✅ 可用' if uia_ok else '❌ 不可用（等不到 idle），改用 OCR'}"
              f"（{time.time() - t:.1f}s）")
    return uia_ok


# ------------------------- 点击 -------------------------
def save_debug(screen, x, y, target, label):
    if not SAVE_CLICK_DEBUG or screen is None:
        return
    try:
        import cv2
        os.makedirs(DEBUG_DIR, exist_ok=True)
        vis = screen.copy()
        cv2.drawMarker(vis, (x, y), (0, 0, 255), cv2.MARKER_CROSS, 60, 3)
        cv2.circle(vis, (x, y), 28, (0, 0, 255), 3)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe = re.sub(r"[^\w\u4e00-\u9fff]+", "_", target)
        cv2.imwrite(os.path.join(DEBUG_DIR, f"{ts}_{click_seq:04d}_{safe}_{x}_{y}.png"), vis)
    except Exception:
        pass


def do_click(x, y, target, label, source, screen=None):
    """点击并抑制去重窗口内同目标同坐标的重复点击"""
    global click_seq
    now = time.time()
    if (target == last_click["target"]
            and abs(x - last_click["x"]) < 20
            and abs(y - last_click["y"]) < 20
            and now - last_click["ts"] < CLICK_DEDUP_WINDOW):
        return False

    click_seq += 1
    last_click.update(target=target, x=x, y=y, ts=now)
    print(f"  >>> 点击 #{click_seq} [{datetime.now():%H:%M:%S}] "
          f"{target} <- 「{label}」 @({x},{y}) via {source}")
    adb(["shell", "input", "tap", str(x), str(y)])
    save_debug(screen, x, y, target, label)
    return True


# 「xx秒后 / xx s 后进入直播间 [取消]」：数字 + 秒/s/S + 后，且同一行有「进入直播间」
LIVE_ENTER_RE = re.compile(r"\d+\s*[秒sSｓＳ]\s*后")
ENTER_ROOM_TEXT = "进入直播间"


def _same_row(a, b):
    """两个节点是否在同一行（纵向区间有交集，或中心距 <= 60px）"""
    if len(a) >= 7 and len(b) >= 7:
        if a[4] <= b[5] and b[4] <= a[5]:
            return True
    return abs(a[2] - b[2]) <= 60


def try_cancel_live_enter(nodes, source):
    """检测到「4s后进入直播间」这类倒计时时，点「取消」拦下来，避免被自动带进直播间。
    兼容 OCR 把倒计时和「进入直播间」拆成两段（同一行）的情况；
    顶部「14秒后可领取奖励」和底部普通横幅不在同一行，不会误触。"""
    if not nodes:
        return False

    countdowns = [n for n in nodes if LIVE_ENTER_RE.search(n[0])]
    enters = [n for n in nodes if ENTER_ROOM_TEXT in n[0]]
    if not countdowns or not enters:
        return False

    # 同一节点内同时含倒计时+进入直播间，或倒计时节点与「进入直播间」节点同一行
    if not (any(ENTER_ROOM_TEXT in n[0] for n in countdowns)
            or any(_same_row(c, e) for c in countdowns for e in enters)):
        return False

    # 优先找独立的「取消」节点
    for n in nodes:
        if normalize_text(n[0]) == "取消":
            print(f"  >>> 拦截「进入直播间」，点取消 <- 「{n[0]}」 @({n[1]},{n[2]})")
            do_click(n[1], n[2], "取消", n[0], source)
            return True

    # 兜底：OCR 把「倒计时 + 取消」并成一段时，点该段右侧（取消在右边）
    for n in nodes:
        lbl = normalize_text(n[0])
        if "取消" in lbl and len(lbl) <= 12:
            x1, x2 = n[3], n[5]
            tx = int(x2 - (x2 - x1) * 0.12)
            print(f"  >>> 拦截「进入直播间」，点取消(合并段右侧) <- 「{n[0]}」 @({tx},{n[2]})")
            do_click(tx, n[2], "取消", n[0], source)
            return True

    return False


# 返回键：优惠券弹窗 / 直播间 / 防卡死兜底共用
_LAST_BACK_TS = 0.0


def _send_back(reason, label, source):
    """按一次返回键(4)；2s 内不重复按，避免连按把页面也退掉。返回是否真的按了。"""
    global _LAST_BACK_TS
    now = time.time()
    if now - _LAST_BACK_TS < 2.0:
        return False
    _LAST_BACK_TS = now
    print(f"  >>> {reason}，按返回键 <- 「{label}」 via {source}")
    adb(["shell", "input", "keyevent", "4"])
    return True


def try_dismiss_coupon(nodes, source):
    """优惠券弹窗：不点「开心收下」，按返回键关掉。
    判定收紧：必须出现专属按钮「开心收下」，或「恭喜」+「惊喜券」同时出现。"""
    if not nodes:
        return False
    texts = [n[0] for n in nodes]
    has_btn = any("开心收下" in t for t in texts)
    has_coupon = any("惊喜券" in t for t in texts) and any("恭喜" in t for t in texts)
    if not (has_btn or has_coupon):
        return False
    shown = next(t for t in texts if ("开心收下" in t or "惊喜券" in t or "恭喜" in t))
    _send_back("优惠券弹窗", shown, source)
    return True


def try_exit_live_room(nodes, source):
    """已经在直播间（顶栏出现「关注」「更多直播」）→ 按返回键秒退，不依赖纯图标 ×。"""
    if not nodes:
        return False
    sw, sh = screen_size()
    for n in nodes:
        lbl = normalize_text(n[0])
        if lbl in LIVE_ROOM_MARKERS and n[2] <= sh * LIVE_ROOM_TOP:
            _send_back("直播间顶栏", n[0], source)
            return True
    return False


# 防卡死兜底：连续多轮无目标且画面 OCR 文字完全不变、又不像广告/直播/领奖页 → 按一次返回键
_STUCK_AD_WORDS = ("广告", "直播", "领取", "观看", "奖励", "秒")
_stuck_sig = None
_stuck_rounds = 0
_last_stuck_back_ts = 0.0


def _reset_stuck():
    global _stuck_sig, _stuck_rounds
    _stuck_sig = None
    _stuck_rounds = 0


def check_stuck_back(nodes, source):
    """未知页面（如只有纯图标 × 的弹窗）长时间一动不动时按返回键脱身。
    倒计时在跳（文字会变）或页面含广告/直播/领奖字样时不会触发，避免把正在播的广告退掉。"""
    global _stuck_sig, _stuck_rounds, _last_stuck_back_ts
    if not STUCK_BACK_ROUNDS or not nodes:
        _reset_stuck()
        return False
    texts = tuple(n[0] for n in nodes)
    if any(w in t for t in texts for w in _STUCK_AD_WORDS):
        _reset_stuck()
        return False
    if texts == _stuck_sig:
        _stuck_rounds += 1
    else:
        _stuck_sig = texts
        _stuck_rounds = 1
    now = time.time()
    if _stuck_rounds >= STUCK_BACK_ROUNDS and now - _last_stuck_back_ts >= 15.0:
        if _send_back(f"连续 {_stuck_rounds} 轮无目标且画面文字不变（防卡死）", texts[0], source):
            _last_stuck_back_ts = now
            _reset_stuck()
            return True
    return False


def match_and_click(nodes, source, screen=None):
    """在节点里找目标并点击。命中返回目标字符串，否则 None"""
    if not nodes:
        return None
    # 「xx秒后进入直播间 [取消]」优先拦下，别被带进直播间
    if try_cancel_live_enter(nodes, source):
        return "取消"
    # 优惠券弹窗挡界面：按返回键关掉，不点「开心收下」
    if try_dismiss_coupon(nodes, source):
        return "关闭优惠券"
    sw, sh = screen_size()
    # 领奖优先，其次“领取成功 / 退出不看了”（关广告），最后才跳过
    targets = REWARD_TARGETS + CLOSE_TARGETS + (SKIP_TARGETS if ENABLE_SKIP else [])

    for target in targets:
        cands = []
        for node in nodes:
            label, cx, cy = node[0], node[1], node[2]
            if not text_match(label, target):
                continue
            if not in_roi(cx, cy, sw, sh, target):
                continue
            cands.append(node)
        if not cands:
            continue

        if target in CENTER_TARGETS:
            midx, midy = sw * 0.5, sh * 0.5
            cands.sort(key=lambda c: (c[1] - midx) ** 2 + (c[2] - midy) ** 2)
        else:
            cands.sort(key=lambda c: (-c[1], c[2]))  # 偏右上

        label, cx, cy = cands[0][0], cands[0][1], cands[0][2]
        # 「领取成功 ×」是同一个胶囊按钮，整个都能点，直接点中心最稳
        if do_click(cx, cy, target, label, source, screen):
            return target
        return None  # 去重窗口内：这轮不算点击，不触发冷却

    # 已经在直播间（顶栏「关注/更多直播」）且没有文字按钮可点 → 返回键秒退
    if try_exit_live_room(nodes, source):
        return "退出直播间"
    return None


# ------------------------- 静音 -------------------------
MUTE_STATE_FILE = os.path.join(SCRIPT_DIR, "mute_state.json")
_exit_hook_ref = None
_unmute_lock = threading.Lock()


def get_music_volume():
    """返回媒体音量索引；失败 None"""
    out = adb(["shell", "cmd", "media_session", "volume", "--stream", "3", "--get"]) or ""
    m = re.search(r"volume is (\d+)", out)
    return int(m.group(1)) if m else None


def toggle_mute():
    # KEYCODE_VOLUME_MUTE：在“原音量”和 0 之间切换
    adb(["shell", "input", "keyevent", "164"])


def _write_mute_state(v):
    try:
        with open(MUTE_STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"volume": int(v), "pid": os.getpid(), "ts": time.time()}, f)
    except Exception:
        pass


def _read_mute_state():
    try:
        with open(MUTE_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _clear_mute_state():
    try:
        os.remove(MUTE_STATE_FILE)
    except Exception:
        pass


def restore_volume_to(target):
    """把媒体音量恢复到 target：先试 164 切回，不行再用 VOLUME_UP/DOWN 逐步逼近。"""
    if not target:
        return False
    cur = get_music_volume()
    if cur is None:
        return False
    if cur == 0:
        toggle_mute()
        time.sleep(0.2)
        cur = get_music_volume()
    # 164 没生效（仍为 0）或低于目标 → 用 VOLUME_UP(24) 抬，接近目标即停（避免超调）
    step = None
    for _ in range(40):
        if cur is None or cur >= target:
            break
        prev = cur
        adb(["shell", "input", "keyevent", "24"])
        time.sleep(0.05)
        cur = get_music_volume()
        if cur is not None and cur > prev:
            step = cur - prev
            if cur + step > target:
                break
    # 超过目标 → 用 VOLUME_DOWN(25) 降
    for _ in range(40):
        if cur is None or cur <= target:
            break
        adb(["shell", "input", "keyevent", "25"])
        time.sleep(0.05)
        cur = get_music_volume()
    return cur is not None and abs(cur - target) <= (step or 0)


def _pid_alive(pid):
    """判断 pid 是否还在运行（用于识别“另一个实例正开着”）"""
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return False
                return code.value == 259  # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def recover_stale_mute():
    """上次脚本被强杀/直接关窗口导致没恢复音量时，启动先兜底恢复。
    只在当前仍是静音（0）时恢复；当前音量非 0 说明用户自己调过，不覆盖。"""
    st = _read_mute_state()
    if not st:
        return
    if _pid_alive(st.get("pid")):
        print("⚠️  检测到另一个脚本实例仍在运行，保留它的静音状态文件，不恢复音量")
        return
    target = int(st.get("volume") or 0)
    cur = get_music_volume()
    if target and cur == 0:
        print(f"⚠️  检测到上次未正常退出（原音量 {target}），先恢复音量…")
        restore_volume_to(target)
    elif cur is not None and cur != 0:
        print(f"· 发现上次遗留状态（原音量 {target}），当前音量 {cur} 已被调整，不覆盖")
    _clear_mute_state()


def mute_on_start():
    global muted, saved_volume
    if not MUTE_ON_START:
        return
    v = get_music_volume()
    if v is None:
        print("⚠️  读不到媒体音量，跳过自动静音（不影响点击）")
        return
    if v == 0:
        print("🔇 当前已是静音，跳过")
        return
    saved_volume = v
    _write_mute_state(v)  # 先落盘：即使被强杀，下次启动也能兜底恢复
    toggle_mute()
    time.sleep(0.3)
    if get_music_volume() == 0:
        muted = True
        print(f"🔇 已静音（原音量 {v}，退出时恢复）")
    else:
        saved_volume = None
        _clear_mute_state()
        print("⚠️  静音未生效，继续运行")


def unmute():
    global muted, saved_volume
    # 控制台退出钩子在另一个线程里跑，加锁防止和 finally 同时恢复（重复切音量）
    with _unmute_lock:
        if not muted:
            return
        cur = get_music_volume()
        if cur is None:
            print("⚠️  读不到媒体音量，暂时无法恢复（保留状态，下次启动再试）")
            return
        if cur == 0:
            if saved_volume:
                ok = restore_volume_to(saved_volume)
            else:
                toggle_mute()
                ok = get_music_volume() not in (0, None)
            if not ok:
                print("⚠️  音量恢复未成功，保留状态文件，下次启动重试")
                return
            _clear_mute_state()
            muted = False
            saved_volume = None
            print("🔊 已恢复音量")
        else:
            # 用户自己调过音量：不覆盖，只清理状态
            print(f"🔊 当前音量 {cur}（已不是静音，可能手动调过），不覆盖")
            _clear_mute_state()
            muted = False
            saved_volume = None


def _install_exit_hooks():
    """Ctrl+C / 关窗口 / 正常退出都尝试恢复音量；强杀靠启动时的状态文件兜底。"""
    global _exit_hook_ref
    import atexit
    atexit.register(unmute)
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            HANDLER = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

            def _on_ctrl(_ctrl_type):
                try:
                    unmute()
                except Exception:
                    pass
                return False

            _exit_hook_ref = HANDLER(_on_ctrl)
            ctypes.windll.kernel32.SetConsoleCtrlHandler(_exit_hook_ref, True)
        except Exception:
            pass


# ------------------------- 主循环 -------------------------
def main():
    global uia_fails

    use_ocr = ocr_available()
    use_uia = uia_available()
    sw, sh = screen_size()

    print("🚀 汽水音乐自动看广告脚本启动")
    print(f"   逻辑分辨率: {sw}x{sh}")
    print(f"   主通道: {'OCR' if use_ocr else '（OCR 不可用）'}   "
          f"uiautomator: {'开' if use_uia else '关'}")
    print(f"   领奖目标: {REWARD_TARGETS}")
    print(f"   跳过目标: {SKIP_TARGETS if ENABLE_SKIP else '已禁用'}")
    print("   停止请按 Ctrl + C")
    print("-" * 50)

    recover_stale_mute()

    if not use_ocr and not use_uia:
        print("❌ 没有可用通道：请 pip install -r requirements.txt")
        return

    _install_exit_hooks()
    mute_on_start()
    idle = 0
    try:
        while True:
            clicked = None
            frame_nodes = None

            # 主通道：OCR。奖励弹窗等覆盖层 uiautomator 抓不到，必须靠 OCR
            if use_ocr:
                screen = screenshot()
                if screen is not None:
                    frame_nodes = ocr_nodes(screen)
                    hit = match_and_click(frame_nodes, "ocr", screen)
                    if hit:
                        clicked = hit

            # 兜底：OCR 没找到时才用 uiautomator
            if not clicked and use_uia:
                nodes = dump_nodes(timeout=UIA_TIMEOUT)
                if nodes is None:
                    uia_fails += 1
                    if uia_fails >= UIA_MAX_FAIL:
                        print(f"⚠️  uiautomator 连续失败 {uia_fails} 次，本次会话关闭")
                        use_uia = False
                else:
                    uia_fails = 0
                    if frame_nodes is None:
                        frame_nodes = nodes
                    hit = match_and_click(nodes, "uia")
                    if hit:
                        clicked = hit

            if clicked:
                idle = 0
                _reset_stuck()
                if clicked not in NO_COOLDOWN_TARGETS:
                    time.sleep(CLICK_COOLDOWN)
                continue

            # 防卡死兜底：未知页面长时间不动且无目标 → 按一次返回键
            if check_stuck_back(frame_nodes, "ocr" if use_ocr else "uia"):
                idle = 0
                time.sleep(CLICK_COOLDOWN)
                continue

            idle += 1
            if idle % 10 == 0:
                print(f"· 等待中…（{idle} 轮，未发现可点按钮）")
            time.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        unmute()


if __name__ == "__main__":
    main()
