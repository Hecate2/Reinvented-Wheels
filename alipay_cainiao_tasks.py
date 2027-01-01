#!/usr/bin/env python3
"""支付宝“菜鸟 → 现金活动会场”自动做任务领现金脚本。

流程：
    进入支付宝菜鸟小程序“现金活动会场” → 用 uiautomator dump 解析任务列表
    （页面会渲染全部任务，未滚入屏幕的节点文字仍在，bounds 为 [0,0][0,0]，
    所以能一次拿到完整列表；真正点击前再滚动到可见区域）→
    只做奖励 <=0.02 元的简单任务，以及打开菜鸟 App 的 0.12 元特殊任务，
    跳过 >0.02 元的游戏关卡任务 →
    浏览任务识别“N秒后可领奖励”，循环上滑直到倒计时结束并点“关闭”；
    跳到其他 App 的任务等待一段时间后用 am force-stop 结束它回到支付宝；
    等待期间如果目标 App 又弹出别的新 App，也会把新 App 杀掉并拉回目标 App；
    任务完成后槽位会替换成新任务，脚本每次重新解析 →
    当前所有可做任务都尝试完后，才谨慎点“换一换”：处理可能的确认弹窗、
    等待列表刷新并滚回顶部重新解析全部任务；仅当连续 3 次“换一换”
    都没有刷出新的可做任务时才退出。

不依赖大模型视觉：列表/坐标优先 uiautomator dump，动态浏览页用本机 OCR 兜底
（复用 app_ocr.py，优先 RapidOCR，macOS 可回退系统 Vision）。

用法：
    python3 alipay_cainiao_tasks.py [--dry-run] [--max-tasks N]
                                    [--swap-limit N] [--app-wait 秒]
                                    [--meituan-wait 秒] [--browse-timeout 秒]

依赖：adb；OCR 用 RapidOCR（pip install rapidocr-onnxruntime）或 macOS Vision。
"""
import argparse
import os
import re
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass

import app_ocr

ALIPAY_PKG = "com.eg.android.AlipayGphone"
UI_XML = "/sdcard/cainiao_tasks_ui.xml"
MAX_EASY_REWARD = 0.02
MAX_CAINIAO_REWARD = 0.12
SYSTEM_PKGS = {
    "com.android.systemui", "com.android.launcher", "com.android.launcher3",
    "com.miui.home", "com.huawei.android.launcher", "com.oppo.launcher",
    "com.vivo.launcher", "com.bbk.launcher2", "com.bbk.launcher",
    "com.google.android.apps.nexuslauncher",
}

REWARD_RE = re.compile(r"^\s*\+\s*(\d+(?:\.\d+)?)\s*元\s*$")
BALANCE_RE = re.compile(r"我的现金\s*[：:]\s*(\d+(?:\.\d+)?)\s*元")
COUNTDOWN_RE = re.compile(r"(\d+)\s*秒后可领奖励")
NON_ACTIONABLE = (
    "已完成", "已领取", "已领完", "已结束", "已过期", "已抢光",
    "明日", "明天", "待解锁", "已签到", "已参与",
)
ACTIONABLE_WORDS = (
    "去完成", "去领取", "立即领取", "领取", "去签到", "去逛逛",
    "去打开", "去体验", "去下载", "去看看", "去参与", "去使用",
)
HARD_TASK_WORDS = ("玩", "游戏", "通关", "过关", "消除", "关卡", "挑战")
TOP_CLOSE_TEXTS = {"关闭", "跳过"}
MEITUAN_PKGS = {"com.sankuai.meituan", "com.sankuai.meituan.takeoutnew"}

_SIZE = None


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def ensure_ocr_interpreter():
    """当前解释器没有 rapidocr 时，尝试切换到装了的解释器重新执行。"""
    if os.environ.get("CAINIAO_TASKS_REEXEC") == "1":
        return
    try:
        import importlib.util
        if importlib.util.find_spec("rapidocr_onnxruntime") is not None:
            return
    except Exception:
        pass
    candidates = [
        os.environ.get("CAINIAO_TASKS_PYTHON"),
        os.environ.get("PDD_PYTHON"),
        "/usr/bin/python3",
        "/tmp/mtocr/bin/python",
    ]
    for cand in candidates:
        if not cand or not os.path.exists(cand):
            continue
        try:
            if os.path.realpath(cand) == os.path.realpath(sys.executable):
                continue
            r = subprocess.run(
                [cand, "-c", "import rapidocr_onnxruntime"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
            )
        except Exception:
            continue
        if r.returncode == 0:
            os.environ["CAINIAO_TASKS_REEXEC"] = "1"
            os.execv(cand, [cand, os.path.abspath(__file__), *sys.argv[1:]])
    log("提示：当前 Python 没有 rapidocr，macOS 将尝试系统 Vision")


# ------------------------------ adb ------------------------------

def adb(*args, timeout=20):
    try:
        r = subprocess.run(["adb", *[str(a) for a in args]], capture_output=True, text=True, timeout=timeout)
        return r.stdout or ""
    except (subprocess.TimeoutExpired, OSError):
        return ""


def sh(*args, timeout=20):
    return adb("shell", *args, timeout=timeout)


def screen_size():
    global _SIZE
    if _SIZE:
        return _SIZE
    m = re.search(r"(\d+)x(\d+)", sh("wm", "size"))
    _SIZE = (int(m.group(1)), int(m.group(2))) if m else (1080, 2408)
    return _SIZE


def tap(x, y):
    x, y = int(x), int(y)
    log(f"  tap ({x},{y})")
    sh("input", "tap", x, y)


def back():
    log("  返回键")
    sh("input", "keyevent", "KEYCODE_BACK")


def swipe(x1, y1, x2, y2, ms=420):
    sh("input", "swipe", int(x1), int(y1), int(x2), int(y2), int(ms))


def swipe_list(direction):
    """direction=1 向下看后面的任务（手指上滑）；-1 回看前面的任务。"""
    w, h = screen_size()
    x = w // 2
    top, bottom = int(h * 0.33), int(h * 0.75)
    if direction > 0:
        swipe(x, bottom, x, top)
    else:
        swipe(x, top, x, bottom)


def focus():
    """返回前台 (包名, Activity)。只看最新的 DISPLAY CONTENTS，忽略 LAST ANR 历史快照。"""
    out = adb("shell", "dumpsys", "window", timeout=10)
    marker = "WINDOW MANAGER DISPLAY CONTENTS"
    if marker in out:
        out = out.rsplit(marker, 1)[-1]
    cur = app = None
    for line in out.splitlines():
        if "mCurrentFocus=" in line:
            m = re.search(r" ([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)", line)
            cur = (m.group(1), m.group(2)) if m else None
        elif "mFocusedApp=" in line:
            m = re.search(r" ([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)", line)
            app = (m.group(1), m.group(2)) if m else None
    return cur or app or ("", "")


def launch_pkg(pkg, timeout=12):
    adb("shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1", timeout=15)
    deadline = time.time() + timeout
    while time.time() < deadline:
        if focus()[0] == pkg:
            return True
        time.sleep(0.6)
    return False


def force_stop(pkg):
    if not pkg or pkg == ALIPAY_PKG or pkg in SYSTEM_PKGS:
        return
    log(f"  结束 App：{pkg}")
    adb("shell", "am", "force-stop", pkg, timeout=10)


def capture_png(timeout=12):
    """内存截屏，返回 (PNG bytes, w, h)。"""
    try:
        r = subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True, timeout=timeout)
        data = r.stdout or b""
        if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        w, h = struct.unpack(">II", data[16:24])
        if w < 100 or h < 100:
            return None
        return data, w, h
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def dump_tree(timeout=7):
    """uiautomator dump 并解析成 XML 根；失败返回 None（不读旧文件）。"""
    try:
        r = subprocess.run(
            ["adb", "shell", "uiautomator", "dump", UI_XML],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if "dumped to" not in ((r.stdout or "") + (r.stderr or "")):
        return None
    xml = adb("exec-out", "cat", UI_XML, timeout=6)
    if "<hierarchy" not in xml:
        return None
    try:
        return ET.fromstring(xml)
    except ET.ParseError:
        return None


# ------------------------------ UI 解析 ------------------------------

def text_of(e):
    return (e.attrib.get("text") or "").strip()


def desc_of(e):
    return (e.attrib.get("content-desc") or "").strip()


def parse_bounds(b):
    m = re.match(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", b or "")
    return tuple(map(int, m.groups())) if m else (0, 0, 0, 0)


def node_bounds(e):
    return parse_bounds(e.attrib.get("bounds"))


def center(box):
    return ((box[0] + box[2]) // 2, (box[1] + box[3]) // 2)


def valid_box(box):
    return box[2] > box[0] and box[3] > box[1] and box[2] > 0 and box[3] > 0


def safe_task_box(box, w=None, h=None):
    """任务按钮安全点击区域（避开顶部吸顶标题和底部边缘）。"""
    if w is None:
        w, h = screen_size()
    if not valid_box(box) or box[0] < 0 or box[2] > w or box[1] < 0 or box[3] > h:
        return False
    if box[3] - box[1] < int(h * 0.012) or box[2] - box[0] < int(w * 0.025):
        return False
    cy = center(box)[1]
    return int(h * 0.105) <= cy <= int(h * 0.905)


def visible_entries(root):
    if root is None:
        return []
    out = []
    for e in root.iter("node"):
        t = text_of(e)
        d = desc_of(e)
        b = node_bounds(e)
        if (t or d) and valid_box(b):
            out.append((e, t, d, b))
    return out


@dataclass
class Task:
    slot: int
    title: str
    subtitle: str
    reward: float
    reward_text: str
    status: str
    button_box: tuple
    title_box: tuple

    def key(self):
        return (self.slot, self.title, round(self.reward, 2))


VENUE_NAMES = ("现金活动会场", "现金会场")


def is_cash_venue_text(text):
    return any(name in (text or "") for name in VENUE_NAMES)


def is_task_page(root):
    if root is None:
        return False
    for _, t, d, _ in visible_entries(root):
        if is_cash_venue_text(t) or is_cash_venue_text(d):
            return True
    return False


def balance_from_root(root):
    if root is None:
        return None
    for e in root.iter("node"):
        m = BALANCE_RE.search(text_of(e))
        if m:
            return float(m.group(1))
    return None


def parse_tasks(root):
    """解析现金活动会场任务列表。

    列表容器直接把所有任务子节点平铺：每个任务依次是图标 Image、
    标题 TextView、副标题 TextView、可选箭头 Image、奖励 TextView、按钮 TextView。
    列表滚出屏幕的节点 bounds 为 [0,0][0,0]，但文字仍在，可据此拿到完整列表。
    """
    if root is None:
        return []
    best, best_count = None, 0
    for e in root.iter("node"):
        cnt = sum(1 for ch in e if REWARD_RE.match(text_of(ch)))
        if cnt > best_count:
            best, best_count = e, cnt
    if best is None or best_count < 1:
        return []
    tasks = []
    pending = []
    children = list(best)
    i = 0
    while i < len(children):
        ch = children[i]
        t = text_of(ch)
        m = REWARD_RE.match(t)
        if not m:
            if t:
                pending.append(t)
            i += 1
            continue
        if len(pending) >= 2:
            title, subtitle = pending[-2], pending[-1]
        elif pending:
            title, subtitle = pending[-1], ""
        else:
            title, subtitle = "", ""
        status, btn_box = "", (0, 0, 0, 0)
        j = i + 1
        next_i = i + 1
        while j < len(children) and j <= i + 3:
            nt = text_of(children[j])
            if nt:
                status = nt
                btn_box = node_bounds(children[j])
                next_i = j + 1
                break
            j += 1
        tasks.append(Task(
            slot=len(tasks), title=title, subtitle=subtitle,
            reward=float(m.group(1)), reward_text=t, status=status,
            button_box=btn_box, title_box=node_bounds(ch),
        ))
        pending = []
        i = next_i
    return tasks


def is_actionable(task):
    s = task.status
    if not s or any(w in s for w in NON_ACTIONABLE):
        return False
    return any(w in s for w in ACTIONABLE_WORDS)


def classify_task(task):
    text = f"{task.title} {task.subtitle}"
    if any(w in text for w in HARD_TASK_WORDS):
        return False, "游戏/关卡"
    if task.reward <= MAX_EASY_REWARD + 1e-6:
        return True, "低额任务"
    if "菜鸟" in text and task.reward <= MAX_CAINIAO_REWARD + 1e-6:
        return True, "菜鸟App特殊任务"
    return False, f"奖励{task.reward:.2f}元过高"


# ------------------------------ OCR 兜底 ------------------------------

def ocr_lines(data, w, h):
    try:
        return app_ocr.recognize(data, w, h)
    except Exception as exc:
        log(f"  OCR 失败：{exc}")
        return []


def ocr_top_lines(crop_h=430):
    """截屏并只 OCR 顶部区域（浏览页倒计时/关闭按钮），坐标仍是全屏坐标。"""
    shot = capture_png()
    if not shot:
        return []
    data, w, h = shot
    crop_h = min(crop_h, h)
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        crop = im.crop((0, 0, w, crop_h))
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        return ocr_lines(buf.getvalue(), w, crop_h)
    except Exception:
        return ocr_lines(data, w, h)


def ocr_full_lines():
    shot = capture_png()
    if not shot:
        return []
    data, w, h = shot
    return ocr_lines(data, w, h)


def lines_to_boxes(lines):
    out = []
    for x1, y1, x2, y2, text in lines or []:
        out.append(((int(x1), int(y1), int(x2), int(y2)), str(text)))
    return out


def ocr_find(lines, predicate, safe_top_ratio=0.0):
    w, h = screen_size()
    for box, text in lines_to_boxes(lines):
        if predicate(text) and box[3] > int(h * safe_top_ratio):
            return box, text
    return None, None


# ------------------------------ 页面导航与滚动 ------------------------------

def find_visible_text(root, predicate, min_y_ratio=0.0, max_y_ratio=1.0):
    w, h = screen_size()
    for e, t, d, b in visible_entries(root):
        if predicate(t, d) and int(h * min_y_ratio) <= center(b)[1] <= int(h * max_y_ratio):
            return b, t or d
    return None, None


def find_alipay_nav_close(root=None):
    """支付宝内嵌 H5/小程序页面顶部导航：优先右上角“关闭”，其次左上角“返回”。"""
    w, h = screen_size()
    close_box = back_box = None
    if root is not None:
        for e, t, d, b in visible_entries(root):
            if not valid_box(b):
                continue
            cx, cy = center(b)
            if cy > h * 0.22:
                continue
            label = (d or t).strip()
            rid = e.attrib.get("resource-id", "")
            if label == "关闭" and cx > w * 0.6:
                if close_box is None or b[3] > close_box[3]:
                    close_box = b
            elif label == "返回" or rid.endswith("frameLayout_backButton"):
                if back_box is None:
                    back_box = b
            elif label == "返回首页" or rid.endswith("frameLayout_homeButton"):
                if back_box is None:
                    back_box = b
    if close_box or back_box:
        return close_box or back_box
    lines = ocr_top_lines(380)
    for box, t in lines_to_boxes(lines):
        tt = t.strip()
        cx, cy = center(box)
        if tt in ("X", "×", "关闭") and cx > w * 0.72 and cy < h * 0.14:
            return box
        if tt in ("返回", "〈", "<") and cx < w * 0.2 and cy < h * 0.14:
            return box
    return None


def wait_task_page(timeout=8):
    """轮询等待任务页加载完成。"""
    root = None
    end = time.time() + timeout
    while time.time() < end:
        root = dump_tree(timeout=6)
        if root is not None and is_task_page(root):
            return root
        time.sleep(0.8)
    return root


def is_cainiao_home(root):
    if root is None:
        return False
    text = " ".join(text_of(e) + " " + desc_of(e) for e in root.iter("node"))
    return any(k in text for k in (
        "全网包裹一键查", "全部任务", "取包裹", "寄包裹", "卡券包", "在途包裹"
    ))


def wait_cainiao_home_loaded(timeout=10):
    """等待菜鸟小程序首页加载完成，返回当前 root；不做下拉刷新。"""
    deadline = time.time() + timeout
    root = None
    last_ocr = 0.0
    while time.time() < deadline:
        root = dump_tree(timeout=6)
        if root is not None and is_task_page(root):
            return root
        box, _ = find_visible_text(root, lambda t, d: "全部任务" in t or "全部任务" in d)
        if box:
            return root
        if root is not None and is_cainiao_home(root) and time.time() - last_ocr >= 2.0:
            last_ocr = time.time()
            text = " ".join(t for _, t in lines_to_boxes(ocr_full_lines())).replace(" ", "")
            if "全部任务" in text or "现金会场" in text:
                return root
        time.sleep(1.0)
    return root


def click_ocr_cash_entry():
    """菜鸟首页的“全部任务/现金会场”横幅文本可能不在 XML 中，用 OCR 定位点击。"""
    boxes = lines_to_boxes(ocr_full_lines())
    for name in ("全部任务", "现金会场"):
        for box, t in boxes:
            if name in t.replace(" ", ""):
                log(f"  OCR 点击“{name}”")
                tap(*center(box))
                return True
    return False


def click_cash_entry_from_home(root):
    """从菜鸟小程序首页进入现金会场：先 XML，再 OCR。"""
    box, label = find_visible_text(root, lambda t, d: "全部任务" in t or "全部任务" in d)
    if box:
        log(f"  点击“{label}”")
        tap(*center(box))
    elif not click_ocr_cash_entry():
        return None
    root = wait_task_page(timeout=10)
    return root if root is not None and is_task_page(root) else None


def open_cash_page():
    """从支付宝首页或菜鸟小程序首页进入“现金会场”（旧称“现金活动会场”）。"""
    log("进入菜鸟“现金会场”...")
    pkg, _ = focus()
    if pkg != ALIPAY_PKG:
        if not launch_pkg(ALIPAY_PKG):
            log("  无法拉起支付宝")
            return None
        time.sleep(1.5)
    for attempt in range(3):
        root = dump_tree(timeout=8)
        if root is not None and is_task_page(root):
            return root
        # 已在菜鸟小程序首页但内容还没加载：等待（不刷新页面）
        if is_cainiao_home(root):
            box, _ = find_visible_text(root, lambda t, d: "全部任务" in t or "全部任务" in d)
            if not box:
                root = wait_cainiao_home_loaded()
                if root is not None and is_task_page(root):
                    return root
            task_root = click_cash_entry_from_home(root)
            if task_root is not None:
                return task_root
        # 支付宝首页：点“菜鸟”入口
        box, label = find_visible_text(
            root, lambda t, d: (t == "菜鸟" or d == "菜鸟"), min_y_ratio=0.12
        )
        if box:
            log(f"  点击“{label}”入口")
            tap(*center(box))
            time.sleep(1.5)
            root = wait_cainiao_home_loaded()
            if root is not None and is_task_page(root):
                return root
            task_root = click_cash_entry_from_home(root)
            if task_root is not None:
                return task_root
        # 菜鸟首页兜底：点“更多”
        box, label = find_visible_text(
            root, lambda t, d: t == "更多" and not d, min_y_ratio=0.25, max_y_ratio=0.6
        )
        if box:
            log("  点击“更多”")
            tap(*center(box))
            root = wait_task_page(timeout=8)
            if root is not None and is_task_page(root):
                return root
        # XML 不可用时用 OCR 兜底
        if root is None:
            lines = ocr_full_lines()
            for pred, name in (
                (lambda t: "全部任务" in t, "全部任务"),
                (lambda t: "现金会场" in t, "现金会场"),
                (lambda t: t == "菜鸟", "菜鸟"),
                (lambda t: "更多" in t, "更多"),
            ):
                b, _ = ocr_find(lines, pred, safe_top_ratio=0.1)
                if b:
                    log(f"  OCR 点击“{name}”")
                    tap(*center(b))
                    root = wait_task_page(timeout=10)
                    if root is not None and is_task_page(root):
                        return root
                    break
        time.sleep(0.8)
    return dump_tree(timeout=8)


def top_ocr_says_task(lines=None):
    lines = lines if lines is not None else ocr_top_lines(430)
    return any(is_cash_venue_text(t) for _, t in lines_to_boxes(lines))


def is_external_pkg(pkg):
    return bool(pkg) and pkg != ALIPAY_PKG and pkg not in SYSTEM_PKGS


def checkin_coin_box(root):
    """任务页顶部 7 天签到条：若显示“签到”，返回其上方金币的点击框。"""
    if root is None:
        return None
    w, h = screen_size()
    entries = visible_entries(root)
    sign_box = None
    for _, t, _, b in entries:
        if t == "签到" and center(b)[1] < int(h * 0.29):
            sign_box = b
            break
    if not sign_box:
        return None
    cx = center(sign_box)[0]
    tw = sign_box[2] - sign_box[0]
    best = None
    for e, _, _, b in entries:
        if "Image" not in e.attrib.get("class", "") or not valid_box(b):
            continue
        if abs(center(b)[0] - cx) <= tw * 0.75 and b[3] <= sign_box[1] + 6 \
                and b[1] >= sign_box[1] - int(h * 0.09):
            if best is None or b[3] > best[3]:
                best = b
    if best:
        return best
    # XML 里找不到金币节点时，按“签到”文字高度动态推算其正上方位置
    ch = sign_box[3] - sign_box[1]
    cy = sign_box[1] - int(ch * 0.8)
    return (sign_box[0], cy - ch // 2, sign_box[2], cy + ch // 2)


def maybe_checkin(root):
    """检测到顶部“签到”时顺手点一下签到上方的金币。返回 (root, 是否点了)。"""
    box = checkin_coin_box(root)
    if not box:
        return root, False
    before = balance_from_root(root)
    log(f"发现每日签到，点击签到金币 {center(box)}")
    tap(*center(box))
    time.sleep(1.8)
    root2 = dump_tree(timeout=7)
    if root2 is not None and is_task_page(root2):
        after = balance_from_root(root2)
        if before is not None and after is not None and after > before + 0.004:
            log(f"  签到完成：余额 {before:.2f}→{after:.2f} 元")
        elif checkin_coin_box(root2) is None:
            log("  签到完成")
        else:
            log("  已点击签到，但页面仍显示签到")
        return root2, True
    return root, True


def page_text(root):
    if root is None:
        return ""
    return " ".join((text_of(e) or "") + " " + (desc_of(e) or "") for e in root.iter("node"))


def settle_alipay_landing(timeout=14):
    """外部 App 被结束回到支付宝后，部分任务落地页（如淘宝福利购“逛一逛10秒 得奖励”）
    需要在前台停留倒计时才会显示“任务已完成”并记账，提前返回会丢奖励。

    返回 True 表示页面已自动回到任务列表（调用方不要再按返回键）。
    """
    deadline = time.time() + timeout
    waited = False
    while time.time() < deadline:
        pkg, _ = focus()
        if pkg != ALIPAY_PKG:
            return False
        root = dump_tree(timeout=3)
        if root is not None and is_task_page(root):
            return True
        text = page_text(root)
        done_words = ("任务已完成", "恭喜获得", "领取成功", "奖励已发放")
        needs_wait = any(k in text for k in done_words)
        browse_landing = (
            any(k in text for k in ("逛一逛", "浏览", "观看")) and "得奖励" in text
        )
        if not text.strip() or (not needs_wait and not browse_landing):
            # WebView 文本可能不全，截图 OCR 兜底一次
            shot = capture_png()
            if shot:
                lines = ocr_lines(shot[0], shot[1], shot[2])
                text = " ".join(t for _, t in lines_to_boxes(lines))
                needs_wait = any(k in text for k in done_words)
                browse_landing = (
                    any(k in text for k in ("逛一逛", "浏览", "观看")) and "得奖励" in text
                )
        if needs_wait:
            log("  支付宝任务落地页显示“任务已完成”，等待记账")
            time.sleep(1.2)
            return False
        if not browse_landing:
            return False
        if not waited:
            log(f"  在支付宝任务跳转页内等待完成（最多 {timeout} 秒）...")
            waited = True
        time.sleep(1.5)
    if waited:
        log("  支付宝任务跳转页等待超时")
    return False


def return_to_task_page(timeout=12):
    """从外部 App/跳转页/内部页回到任务列表；不会在任务页上误按返回。"""
    deadline = time.time() + timeout
    backs = 0
    nav_taps = 0
    dialog_closes = 0
    last_note = ""
    while time.time() < deadline:
        pkg, _ = focus()
        if is_external_pkg(pkg):
            force_stop(pkg)
            time.sleep(0.9)
            continue
        if pkg != ALIPAY_PKG:
            launch_pkg(ALIPAY_PKG)
            time.sleep(1.0)
            continue
        root = dump_tree(timeout=5)
        if root is not None and is_task_page(root):
            return root
        if settle_alipay_landing():
            continue
        deadline = max(deadline, time.time() + 8)
        root = dump_tree(timeout=5)
        if root is not None and is_task_page(root):
            return root
        if root is not None and dialog_closes < 4 and dismiss_page_dialog(root, ocr_fallback=True):
            log("  关闭支付宝页面弹窗")
            dialog_closes += 1
            continue
        nav = find_alipay_nav_close(root)
        if nav and nav_taps < 3:
            log(f"  点击页面顶部关闭/返回 {center(nav)}")
            tap(*center(nav))
            nav_taps += 1
            time.sleep(1.2)
            continue
        if root is None:
            lines = ocr_top_lines(430)
            if top_ocr_says_task(lines):
                # dump 暂时 busy，但顶部 OCR 确认在任务页，不要按返回
                time.sleep(0.5)
                continue
            note = "顶部OCR非任务页"
        else:
            note = "Alipay 非任务页"
        if backs < 3:
            if note != last_note:
                log(f"  返回任务页（{note}）")
                last_note = note
            back()
            backs += 1
            time.sleep(1.0)
            continue
        time.sleep(0.4)
    log("  多次尝试未回到任务页，重新进入会场")
    return open_cash_page()


def recover_task_page():
    """外部 App 被结束后或误入其他页面时回到任务列表。"""
    return return_to_task_page()


def ensure_task_page():
    pkg, _ = focus()
    if pkg == ALIPAY_PKG:
        root = dump_tree(timeout=8)
        if root is not None and is_task_page(root):
            return root
    return open_cash_page()


def page_signature(root):
    tasks = parse_tasks(root)
    return tuple((t.slot, t.title, t.reward_text, t.title_box) for t in tasks)


def task_content_signature(tasks):
    """任务列表内容签名（不含坐标，用于判断换一换后列表是否真的刷新）。"""
    return tuple((t.slot, t.title, t.subtitle, t.reward_text, t.status) for t in tasks)


def untried_doable_tasks(tasks, tried):
    out = []
    for t in tasks:
        elig, _ = classify_task(t)
        if elig and is_actionable(t) and t.key() not in tried:
            out.append(t)
    return out


def locate_task(tasks, key, slot_hint=None):
    matches = [t for t in tasks if t.key() == key]
    if not matches:
        return None
    if slot_hint is not None:
        for t in matches:
            if t.slot == slot_hint:
                return t
    return matches[0]


def bring_task_into_view(key, slot_hint=None, max_scrolls=12):
    """把目标任务的“去完成”按钮滚动到安全可点区域。"""
    w, h = screen_size()
    last_sig = None
    stuck = 0
    root = None
    for _ in range(max_scrolls):
        root = dump_tree(timeout=7)
        if root is None or not is_task_page(root):
            root = recover_task_page()
        tasks = parse_tasks(root)
        task = locate_task(tasks, key, slot_hint)
        if task is None:
            return None, root
        if is_actionable(task) and safe_task_box(task.button_box, w, h):
            return task, root
        direction = None
        if valid_box(task.title_box):
            by = center(task.button_box)[1] if valid_box(task.button_box) else (task.title_box[1] + task.title_box[3]) // 2
            if by < int(h * 0.105):
                direction = -1
            elif by > int(h * 0.905):
                direction = 1
        vis = [t.slot for t in tasks if valid_box(t.title_box)]
        if direction is None and vis:
            if task.slot < min(vis):
                direction = -1
            elif task.slot > max(vis):
                direction = 1
            else:
                direction = 1 if task.slot >= vis[len(vis) // 2] else -1
        if direction is None:
            direction = 1
        sig = page_signature(root)
        if sig == last_sig:
            stuck += 1
            if stuck >= 2:
                break
        else:
            stuck = 0
            last_sig = sig
        swipe_list(direction)
        time.sleep(0.85)
    return None, root


def find_swap_box(root):
    w, h = screen_size()
    for e, t, d, b in visible_entries(root):
        if t == "换一换" and safe_task_box(b, w, h):
            return b
    return None


def find_swap_confirm(root):
    """识别“换一换”二次确认弹窗的确认按钮（即使弹窗覆盖在任务页之上）。"""
    if root is None:
        return None, ""
    cancel_boxes = []
    candidates = []
    swap_boxes = []
    for e, t, d, b in visible_entries(root):
        if not valid_box(b):
            continue
        label = (t or d).strip()
        if label in ("取消", "暂不", "再想想", "不了"):
            cancel_boxes.append(b)
        elif label in (
            "确认", "确定", "继续", "确认换一换", "确定换一换",
            "立即换一换", "继续换一换", "再换一次",
        ):
            candidates.append((b, label))
        elif label == "换一换":
            swap_boxes.append((b, label))
    on_task_page = is_task_page(root)
    if candidates:
        # 任务页上看不到“取消”按钮时只接受明确确认文案，避免误点任务按钮
        if not cancel_boxes and on_task_page:
            candidates = [c for c in candidates if c[1] != "继续"]
        if candidates:
            if cancel_boxes:
                cb = cancel_boxes[0]
                candidates.sort(key=lambda c: abs(center(c[0])[1] - center(cb)[1]))
            else:
                candidates.sort(key=lambda c: center(c[0])[1])
            return candidates[0]
    # 有些弹窗确认按钮仍写“换一换”：有取消按钮时选与取消同一行；
    # 若确认页本身不是任务页（看不到“现金活动会场”），也可直接点。
    if swap_boxes and (cancel_boxes or not on_task_page):
        if cancel_boxes:
            cb = cancel_boxes[0]
            swap_boxes.sort(key=lambda c: abs(center(c[0])[1] - center(cb)[1]))
        else:
            swap_boxes.sort(key=lambda c: center(c[0])[1])
        return swap_boxes[0]
    return None, ""


def list_top_visible(tasks, w=None, h=None):
    """首个任务的奖励/标题行完整落在内容区内，才算真正滚到顶部。"""
    if w is None or h is None:
        w, h = screen_size()
    if not tasks:
        return False
    tb = tasks[0].title_box
    if not valid_box(tb):
        return False
    cy = center(tb)[1]
    return (
        tb[0] >= 0 and tb[2] <= w and tb[1] >= 0
        and int(h * 0.105) <= cy <= int(h * 0.905)
    )


def scroll_list_to_top(max_swipes=12, root=None):
    """把任务列表滚回顶部，确保刷新后顶部任务也参与解析。"""
    w, h = screen_size()
    last_sig = None
    stuck = 0
    swipes = 0
    idle_waits = 0
    while swipes < max_swipes and idle_waits < 8:
        if root is None:
            root = dump_tree(timeout=7)
            if root is None or not is_task_page(root):
                root = recover_task_page()
        tasks = parse_tasks(root)
        if not tasks:
            # 刷新/加载中不要盲目下拉（顶部下拉可能触发页面重载）
            idle_waits += 1
            time.sleep(0.6)
            root = None
            continue
        idle_waits = 0
        if list_top_visible(tasks, w, h):
            return root
        sig = page_signature(root)
        if sig == last_sig:
            stuck += 1
            if stuck >= 2:
                return root
        else:
            stuck = 0
            last_sig = sig
        swipe_list(-1)
        swipes += 1
        time.sleep(0.85)
        root = None
    return root


def wait_after_swap(before_sig, tried, timeout=25.0):
    """换一换后处理确认弹窗并等待列表刷新。

    返回 (root, tasks, new_candidates, refreshed)。refreshed=True 表示已观测到
    列表内容发生变化（或出现新可做任务）；False 表示等待期间未检测到刷新。
    """
    deadline = time.time() + timeout
    root = None
    last_tasks_sig = None
    stable_changed = 0
    non_task = 0
    dump_fail = 0
    while time.time() < deadline:
        root = dump_tree(timeout=6)
        if root is None:
            # 刷新动画期间 uiautomator dump 可能失败，先重试，不立刻返回/跳转
            dump_fail += 1
            if dump_fail >= 2:
                pkg, _ = focus()
                if pkg and pkg != ALIPAY_PKG:
                    root = recover_task_page()
                    deadline = max(deadline, time.time() + 8.0)
                dump_fail = 0
            time.sleep(0.8)
            continue
        dump_fail = 0

        if dismiss_page_dialog(root):
            log("  关闭换一换后的提示弹窗")
            non_task = 0
            last_tasks_sig = None
            stable_changed = 0
            continue

        box, label = find_swap_confirm(root)
        if box:
            log(f"  点击换一换确认“{label}”")
            tap(*center(box))
            time.sleep(1.2)
            deadline = max(deadline, time.time() + 12.0)
            non_task = 0
            last_tasks_sig = None
            stable_changed = 0
            continue

        if not is_task_page(root):
            non_task += 1
            pkg, _ = focus()
            if pkg and pkg != ALIPAY_PKG:
                root = recover_task_page()
                non_task = 0
                deadline = max(deadline, time.time() + 8.0)
            elif non_task >= 4:
                log("  换一换后页面异常，返回任务列表...")
                root = recover_task_page()
                non_task = 0
                deadline = max(deadline, time.time() + 8.0)
            time.sleep(0.8)
            continue
        non_task = 0

        tasks = parse_tasks(root)
        if not tasks:
            time.sleep(0.8)
            continue
        root = scroll_list_to_top(root=root)
        tasks = parse_tasks(root)
        if not tasks:
            time.sleep(0.8)
            continue
        new_candidates = untried_doable_tasks(tasks, tried)
        if new_candidates:
            return root, tasks, new_candidates, True
        sig = task_content_signature(tasks)
        if sig != before_sig:
            if sig == last_tasks_sig:
                stable_changed += 1
                if stable_changed >= 2:
                    return root, tasks, [], True
            else:
                stable_changed = 0
                last_tasks_sig = sig
        time.sleep(0.8)
    tasks = parse_tasks(root) if root is not None else []
    return root, tasks, [], False


def bring_swap_into_view(max_scrolls=12):
    last_sig = None
    stuck = 0
    root = None
    for _ in range(max_scrolls):
        root = dump_tree(timeout=7)
        if root is None or not is_task_page(root):
            root = recover_task_page()
        box = find_swap_box(root)
        if box:
            return box, root
        sig = page_signature(root)
        if sig == last_sig:
            stuck += 1
            if stuck >= 2:
                return None, root
        else:
            stuck = 0
            last_sig = sig
        swipe_list(1)
        time.sleep(0.85)
    return None, root


# ------------------------------ 任务执行 ------------------------------

def looks_like_browse_root(root):
    if root is None:
        return False
    for e in root.iter("node"):
        t = text_of(e)
        if "可领奖励" in t or "秒后可领" in t:
            return True
    return False


def parse_browse_state(root, lines, w, h):
    countdown, done, close_box = None, False, None
    if root is not None:
        for e in root.iter("node"):
            t = text_of(e)
            if not t:
                continue
            m = COUNTDOWN_RE.search(t.replace(" ", ""))
            if m:
                countdown = int(m.group(1))
            elif "可领奖励" in t:
                done = True
            if t in TOP_CLOSE_TEXTS and valid_box(node_bounds(e)) and close_box is None:
                close_box = node_bounds(e)
    if root is None or (countdown is None and not done):
        for box, t in lines_to_boxes(lines):
            tt = t.replace(" ", "")
            m = COUNTDOWN_RE.search(tt)
            if m:
                countdown = int(m.group(1))
            elif "可领奖励" in tt:
                done = True
            if ("关闭" in tt or "跳过" in tt) and close_box is None:
                close_box = box
    elif close_box is None and lines:
        for box, t in lines_to_boxes(lines):
            if "关闭" in t.replace(" ", "") or "跳过" in t.replace(" ", ""):
                close_box = box
                break
    return countdown, done, close_box


def do_browse(args):
    """处理支付宝内“查看商品或滑动 N 秒后可领奖励”浏览页。

    该页是动态广告页，uiautomator dump 经常因动画无法 idle，因此倒计时/
    关闭按钮改用顶部截图 OCR 识别（框中心点击，不写死坐标）。
    """
    w, h = screen_size()
    deadline = time.time() + args.browse_timeout
    while time.time() < deadline:
        lines = ocr_top_lines(430)
        if top_ocr_says_task(lines):
            return True, "已回到任务列表"
        countdown, done, close_box = parse_browse_state(None, lines, w, h)
        if countdown is None and not done and close_box is None:
            time.sleep(0.6)
            continue
        if countdown is not None and countdown > 1:
            swipe(w // 2, int(h * 0.80), w // 2, int(h * 0.28), 450)
            time.sleep(1.0)
            continue
        if countdown is not None and countdown <= 1:
            time.sleep(1.0)
            lines2 = ocr_top_lines(430)
            if top_ocr_says_task(lines2):
                return True, "已回到任务列表"
            c2, _, box2 = parse_browse_state(None, lines2, w, h)
            if c2 is not None and c2 > 1:
                continue
            close_box = box2 or close_box
        if close_box:
            log("  倒计时达标，关闭浏览页")
            tap(*center(close_box))
            time.sleep(1.2)
            return True, "浏览完成并关闭"
        time.sleep(0.6)
    return False, "浏览倒计时超时"


def app_text_candidates(root, lines, predicate):
    w, h = screen_size()
    out = []
    if root is not None:
        for e, t, d, b in visible_entries(root):
            if predicate(t, d) and valid_box(b) and b[3] > h * 0.05 and b[1] < h * 0.95:
                out.append((b, t or d))
    if not out and lines:
        for box, t in lines_to_boxes(lines):
            if predicate(t, "") and box[3] > h * 0.05 and box[1] < h * 0.95:
                out.append((box, t))
    out.sort(key=lambda x: (x[0][1], x[0][0]))
    return out


def keep_target_foreground(target_pkg):
    pkg, _ = focus()
    if pkg and pkg != target_pkg and pkg != ALIPAY_PKG and pkg not in SYSTEM_PKGS:
        log(f"  页面被其他 App 抢占：{pkg}，结束它并拉回 {target_pkg}")
        force_stop(pkg)
        time.sleep(0.8)
        if focus()[0] != target_pkg:
            launch_pkg(target_pkg, timeout=6)
            time.sleep(1.0)
        return True
    return False


def click_taobao_subsidy(target_pkg):
    """在淘宝首页点“百亿补贴”入口并停留几秒（特殊任务）。

    淘宝首页 uiautomator dump 经常返回空文件，直接截图 OCR 更稳。
    """
    log("  在淘宝首页寻找“百亿补贴”入口...")
    w, h = screen_size()
    # 等淘宝真正进入首页（启动过程会短暂显示欢迎页/被支付宝引导页遮挡）
    deadline = time.time() + 15
    while time.time() < deadline:
        pkg, act = focus()
        if is_external_pkg(pkg) and pkg != target_pkg:
            keep_target_foreground(target_pkg)
            time.sleep(0.8)
            continue
        if pkg == ALIPAY_PKG:
            time.sleep(0.8)
            continue
        if pkg == target_pkg and "TBMainActivity" in (act or ""):
            break
        time.sleep(0.6)
    for attempt in range(6):
        pkg, _ = focus()
        if is_external_pkg(pkg) and pkg != target_pkg:
            keep_target_foreground(target_pkg)
        if pkg == ALIPAY_PKG:
            # 有时还会停在支付宝跳转页，稍等它拉起淘宝
            time.sleep(0.8)
            continue
        time.sleep(0.8 if attempt == 0 else 0.7)
        lines = ocr_full_lines()
        cands = app_text_candidates(
            None, lines,
            lambda t, d: t.strip() == "百亿补贴"
            or ("百亿补贴" in t.replace(" ", "") and len(t.strip()) <= 8),
        )
        cands = [c for c in cands if h * 0.16 <= center(c[0])[1] < h * 0.62]
        if cands:
            box, label = cands[0]
            log(f"  点击淘宝“{label}”")
            tap(*center(box))
            time.sleep(4.0)
            return True
        # 首页可能有弹窗遮挡，尝试关掉
        closed = False
        for box, label in lines_to_boxes(lines):
            if label.strip() in ("跳过", "关闭", "我知道了", "以后再说"):
                log(f"  关闭淘宝弹窗“{label}”")
                tap(*center(box))
                time.sleep(0.9)
                closed = True
                break
        if not closed:
            time.sleep(0.6)
    log("  未找到淘宝首页“百亿补贴”入口")
    return False


def ensure_meituan_video(target_pkg):
    """进入美团视频页：通常任务会直接打开视频流；若在首页则点底部“视频”页签。"""
    log("  检查美团视频页面...")
    keep_target_foreground(target_pkg)
    time.sleep(1.0)
    _, act = focus()
    if "MSVPageActivity" in (act or ""):
        return True
    w, h = screen_size()
    use_xml = True
    for _ in range(3):
        keep_target_foreground(target_pkg)
        if focus()[0] != target_pkg:
            time.sleep(0.6)
            continue
        root = dump_tree(timeout=5) if use_xml else None
        if root is None:
            use_xml = False
        texts = [t for _, t, _, _ in visible_entries(root) if t] if root else []
        if any(t in ("推荐", "关注", "短剧", "畅听") for t in texts):
            return True
        lines = None if texts else ocr_full_lines()
        cands = app_text_candidates(root, lines, lambda t, d: "视频" in t)
        # 只点位于底部的“视频”页签/入口，避免误点内容里的“视频”字样
        bottom = [x for x in cands if center(x[0])[1] > h * 0.72]
        if bottom:
            box, label = bottom[0]
            log(f"  点击美团“{label}”页签")
            tap(*center(box))
            time.sleep(2.0)
            return True
        time.sleep(0.6)
    return False


def wait_in_external_app(target_pkg, args, task):
    """等待目标 App 完成任务；若它又弹出别的新 App，杀掉新 App 并恢复目标 App。

    结束时会把目标 App 及期间弹出的所有新 App 都 force-stop（例如美团视频
    结束后要同时结束美团和它弹出的新 App）。
    """
    text = f"{task.title} {task.subtitle}"
    special_subsidy = "百亿补贴" in text
    meituan_video = target_pkg in MEITUAN_PKGS or "美团" in text
    popups = set()
    if special_subsidy:
        # 淘宝百亿补贴：点跳转页按钮进入淘宝 -> 点百亿补贴 -> 等几秒 -> kill
        time.sleep(0.8)
        click_taobao_subsidy(target_pkg)
        pkg, _ = focus()
        if is_external_pkg(pkg) and pkg != target_pkg:
            popups.add(pkg)
        for p in {target_pkg} | popups:
            force_stop(p)
        time.sleep(1.2)
        return
    if meituan_video:
        dwell = args.meituan_wait
    elif target_pkg == "com.tmall.wireless" or "天猫" in text:
        dwell = max(args.app_wait, 50.0)  # 天猫加载慢，“福气红包页面”浏览需要更久
    elif "千问" in text or target_pkg == "com.aliyun.tongyi":
        dwell = 3.0  # 千问打开后很快就能完成，不需久等
    else:
        dwell = args.app_wait
    if meituan_video:
        time.sleep(0.5)
        ensure_meituan_video(target_pkg)
    log(f"  在 {target_pkg} 停留 {dwell:.0f} 秒（期间监控是否又弹出新 App）...")
    end = time.time() + dwell
    started = time.time()
    while time.time() < end:
        time.sleep(1.0)
        pkg, _ = focus()
        if not pkg or pkg == target_pkg or pkg in SYSTEM_PKGS:
            continue
        if pkg == ALIPAY_PKG:
            # 刚跳转后的 Activity 过渡期 focus 可能短暂回到支付宝，别误判
            if time.time() - started < 2.5:
                continue
            time.sleep(0.6)
            pkg2, _ = focus()
            if pkg2 == ALIPAY_PKG:
                log("  目标 App 已自行退回支付宝")
                break
            continue
        popups.add(pkg)
        log(f"  目标 App 弹出其他 App：{pkg}，结束它")
        force_stop(pkg)
        time.sleep(0.9)
        p2, _ = focus()
        if p2 == ALIPAY_PKG:
            log("  弹出 App 结束后已回到支付宝")
            break
        if is_external_pkg(p2) and p2 != target_pkg:
            popups.add(p2)
            log(f"  还有弹窗 App：{p2}，结束它")
            force_stop(p2)
            time.sleep(0.6)
        elif not p2 or p2 in SYSTEM_PKGS:
            log(f"  拉回 {target_pkg}")
            launch_pkg(target_pkg, timeout=6)
            time.sleep(0.6)
    # 结束时把目标 App 以及期间弹出的所有新 App 都彻底结束
    pkg, _ = focus()
    to_kill = set(popups) | {target_pkg}
    if is_external_pkg(pkg):
        to_kill.add(pkg)
    for p in to_kill:
        force_stop(p)
    time.sleep(1.0)


def jump_button_text(text):
    tt = (text or "").strip()
    if not tt or tt == "去完成":
        return False
    if "完成任务" in tt and ("去" in tt or "打开" in tt):
        return True
    if tt in ("立即打开", "打开APP", "去打开", "下载并打开", "打开应用"):
        return True
    if "下载打开" in tt or ("下载" in tt and "打开" in tt and "APP" in tt.upper()):
        return True
    if re.match(r"^打开(淘宝|天猫|美团|一淘|拼多多|抖音|京东|支付宝|菜鸟)(APP)?$", tt):
        return True
    if re.match(r"^(立即|去)?打开(淘宝|天猫|美团|一淘|拼多多|抖音|京东|支付宝|菜鸟)(APP)?$", tt):
        return True
    return False


def find_jump_button(root):
    w, h = screen_size()
    if root is None or is_task_page(root):
        return None, None
    for _, t, d, b in visible_entries(root):
        label = t or d
        if jump_button_text(label) and safe_task_box(b, w, h):
            return b, label
    return None, None


def find_ocr_jump_button(lines):
    for box, label in lines_to_boxes(lines):
        if jump_button_text(label):
            return box, label
    return None, None


def close_watch_ad():
    """关闭“观看视频”领奖后的广告/小游戏页（右上角 X）。"""
    w, h = screen_size()
    root = dump_tree(timeout=4)
    if root is not None:
        best = None
        for e, t, d, b in visible_entries(root):
            if (t == "关闭" or d == "关闭") and valid_box(b) and center(b)[1] < h * 0.2:
                if best is None or b[3] > best[3]:
                    best = b
        if best:
            tap(*center(best))
            return True
    lines = ocr_top_lines(430)
    for box, t in lines_to_boxes(lines):
        tt = t.strip()
        if tt in ("X", "×", "x", "关闭") and center(box)[0] > w * 0.72 and center(box)[1] < h * 0.12:
            tap(*center(box))
            return True
    return False


def watch_progress(title):
    m = re.search(r"\((\d+)\s*/\s*(\d+)\)", title)
    return (int(m.group(1)), int(m.group(2))) if m else None


def media_region_changes():
    """截取中部媒体区域两次，判断画面是否在变化（区分视频广告与静态商品页）。"""
    import io
    from PIL import Image, ImageChops, ImageStat
    shot1 = capture_png()
    time.sleep(1.2)
    shot2 = capture_png()
    if not shot1 or not shot2:
        return None
    imgs = []
    for data, w, h in (shot1, shot2):
        im = Image.open(io.BytesIO(data)).convert("L")
        im = im.crop((0, int(h * 0.09), w, int(h * 0.52))).resize((80, 48))
        imgs.append(im)
    diff = ImageChops.difference(imgs[0], imgs[1])
    mean = ImageStat.Stat(diff).mean[0]
    return mean > 2.5


def top_left_countdown(lines, w, h):
    """识别左上角倒计时（小游戏常见 Ns / N秒 / mm:ss），返回最大秒数或 None。"""
    best = None
    for box, t in lines_to_boxes(lines):
        cx, cy = center(box)
        if cx > w * 0.55 or cy > h * 0.22:
            continue
        s = t.strip().replace(" ", "")
        m = re.search(r"(\d{1,3})(?:s|S|秒)", s)
        if m:
            sec = int(m.group(1))
        else:
            m = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", s)
            if not m:
                continue
            sec = int(m.group(1)) * 60 + int(m.group(2))
        if 0 < sec <= 180:
            best = sec if best is None else max(best, sec)
    return best


def watch_one_video(timeout=80):
    """看完一个视频/浏览广告：结束后点右上角关闭；需滑屏的浏览广告自动滑屏。
    有时会进入小游戏页：只需留在游戏内等左上角倒计时结束即可完成任务。"""
    w, h = screen_size()
    start = time.time()
    saw_countdown = False
    checked_static = False
    claimed = False
    last_count = None
    last_count_change = time.time()
    browsing_mode = False
    last_swipe = 0.0
    game_mode = False
    game_deadline = 0.0
    last_game_check = 0.0
    while True:
        now = time.time()
        elapsed = now - start
        if game_mode:
            if now >= game_deadline or elapsed >= 240:
                break
        elif elapsed >= timeout:
            break
        lines = ocr_top_lines(430)
        joined = " ".join(t for _, t in lines_to_boxes(lines))
        now = time.time()
        if not game_mode and ("后领奖" in joined or ("秒" in joined and any(
                k in joined for k in ("奖励", "领奖", "浏览")))):
            saw_countdown = True
            m = re.search(r"(\d+)\s*秒", joined)
            if m:
                sec = int(m.group(1))
                if sec != last_count:
                    last_count = sec
                    last_count_change = now
        if "已领奖" in joined or "已领取" in joined \
                or (saw_countdown and "关闭领取" in joined):
            claimed = True
            break
        if not saw_countdown and not game_mode:
            gsec = top_left_countdown(lines, w, h)
            if gsec is not None:
                game_mode = True
                game_deadline = now + gsec + 3.0
                log(f"  进入小游戏页（左上角倒计时 {gsec} 秒），留在游戏内等待完成...")
        if game_mode:
            if "挑战成功" in joined or "任务完成" in joined:
                claimed = True
                break
            if now - last_game_check >= 2.0:
                last_game_check = now
                root = dump_tree(timeout=2)
                if root is not None and is_task_page(root):
                    log("  小游戏结束，已回到任务列表")
                    return "claimed"
            time.sleep(1.0)
            continue
        elapsed = now - start
        if not saw_countdown and elapsed >= 2.0 and "关闭领取" in joined:
            log("  遇到“关闭领取奖励”广告页，点右上角关闭重试")
            if not close_watch_ad():
                back()
            time.sleep(1.2)
            return "static"
        if not saw_countdown and elapsed >= 5.0 and not checked_static:
            checked_static = True
            changing = media_region_changes()
            if changing is False:
                log("  广告页为静态商品页（不计视频进度），点右上角关闭")
                if not close_watch_ad():
                    back()
                time.sleep(1.2)
                return "static"
            if changing:
                log("  检测到长视频广告正在播放...")
        # 倒计时长时间不动说明是“浏览N秒”广告，需要持续滑屏推进
        if saw_countdown and not browsing_mode and now - last_count_change >= 4.5:
            browsing_mode = True
            log("  检测到需滑屏浏览的广告，自动滑屏...")
        if browsing_mode and now - last_swipe >= 1.1:
            swipe(w // 2, int(h * 0.72), w // 2, int(h * 0.35), 450)
            last_swipe = time.time()
        # 长视频广告约 60 秒，留余量等 75 秒
        if saw_countdown is False and checked_static and elapsed >= 75:
            log("  长视频广告播放结束，点右上角关闭")
            if not close_watch_ad():
                back()
            time.sleep(1.2)
            return "long"
        time.sleep(1.0)
    if game_mode and not claimed:
        log("  小游戏倒计时结束，关闭并返回任务页")
        root = dump_tree(timeout=4)
        if root is not None and is_task_page(root):
            return "claimed"
        if not close_watch_ad():
            back()
        time.sleep(1.0)
        return "game"
    if not claimed:
        log("  未等到“已领奖”，关闭当前广告页")
        if not close_watch_ad():
            back()
        time.sleep(1.0)
        return "failed"
    time.sleep(0.5)
    closed = close_watch_ad()
    time.sleep(1.2)
    if not closed:
        back()
        time.sleep(1.0)
    return "claimed"


def do_watch_videos(args):
    """完成“观看视频 (0/3)”类任务：逐个看视频/广告→回任务页，直到不再显示。"""
    static_retries = 0
    for _ in range(6):
        root = dump_tree(timeout=7)
        if root is None or not is_task_page(root):
            root = return_to_task_page(timeout=8)
        tasks = parse_tasks(root)
        wt = [t for t in tasks if "观看视频" in t.title and is_actionable(t)]
        if not wt:
            return True
        task = wt[0]
        before_prog = watch_progress(task.title)
        vis, root = bring_task_into_view(task.key(), task.slot)
        if vis is None:
            log(f"  无法点击观看视频任务：{task.title}")
            return False
        log(f"  开始观看：{task.title}")
        tap(*center(vis.button_box))
        time.sleep(1.0)
        result = watch_one_video()
        root = return_to_task_page(timeout=8)
        wt2 = [t for t in parse_tasks(root) if "观看视频" in t.title and is_actionable(t)]
        if not wt2:
            log("  观看视频任务已完成")
            return True
        after_prog = watch_progress(wt2[0].title)
        log(f"  视频进度：{wt2[0].title}")
        if before_prog is not None and after_prog is not None and after_prog <= before_prog:
            if result == "static" and static_retries < 2:
                static_retries += 1
                log("  广告源为静态商品页，换一次再试")
                continue
            log("  进度未增加，停止重试")
            return False
    return False


def wait_external_launch(seconds):
    end = time.time() + seconds
    pkg = focus()[0]
    while time.time() < end:
        if is_external_pkg(pkg):
            return pkg
        time.sleep(0.4)
        pkg = focus()[0]
    return pkg if is_external_pkg(pkg) else None


def handle_internal_page(root, args):
    """点击任务后仍在支付宝内（非浏览页）：点页面按钮或快速返回。"""
    texts = [t for _, t, _, _ in visible_entries(root) if t][:8] if root else []
    log(f"  Alipay 内其他页面：{texts}")
    tapped = False
    for label in ("立即签到", "一键签到", "立即领取", "领取奖励", "去签到", "立即参与", "立即领取奖励"):
        box, lb = find_visible_text(root, lambda t, d, label=label: t == label or label in t)
        if box:
            log(f"  点击页面按钮“{lb}”")
            tap(*center(box))
            tapped = True
            break
    if tapped:
        time.sleep(1.2)
    else:
        # 无需停留的页面：优先点顶部关闭/返回按钮，系统返回键在小程序页可能无效
        time.sleep(0.4)
        root2 = dump_tree(timeout=4)
        nav = find_alipay_nav_close(root2 if root2 is not None else root)
        if nav:
            log("  点击页面顶部关闭/返回")
            tap(*center(nav))
        else:
            back()
        time.sleep(1.0)
    return "Alipay 内页面已处理"


def ocr_dismiss_dialog():
    """XML 看不到原生授权弹窗（如“发送以下消息”底部弹层）时，用 OCR 点“取消/不同意”。"""
    lines = ocr_full_lines()
    boxes = lines_to_boxes(lines)
    joined = " ".join(t for _, t in boxes)
    if not any(k in joined for k in ("发送以下消息", "隐私保护指引", "申请", "授权", "权限")):
        return False
    for label in ("取消", "不同意", "拒绝，不再询问", "不允许", "拒绝", "我知道了", "以后再说"):
        for box, t in boxes:
            if t.strip() == label:
                log(f"  OCR 关闭弹窗“{label}”")
                tap(*center(box))
                time.sleep(0.8)
                return True
    return False


def dismiss_page_dialog(root, ocr_fallback=False):
    """关闭小程序权限/提示弹窗（优先拒绝授权，不点关闭页面的 X）。"""
    labels = ("不同意", "拒绝，不再询问", "拒绝", "不允许", "跳过", "我知道了", "以后再说", "取消")
    for label in labels:
        def match(t, d, label=label):
            t = (t or "").strip()
            d = (d or "").strip()
            return t == label or d == label or (
                label in ("拒绝", "不同意") and (t.startswith("拒绝，") or t.startswith("不同意"))
            )
        box, lb = find_visible_text(root, match)
        if box:
            log(f"  关闭页面弹窗“{lb}”")
            tap(*center(box))
            time.sleep(0.8)
            return True
    if ocr_fallback:
        return ocr_dismiss_dialog()
    return False


def required_dwell_seconds(task):
    """需要停留/浏览的任务返回所需秒数，否则 0。"""
    text = f"{task.title} {task.subtitle}"
    m = re.search(r"(\d+)\s*(?:秒|s)", text)
    if m:
        return int(m.group(1))
    if "闪购" in text:
        return 8  # 淘宝闪购页内计时器约 5 秒，留余量
    if any(w in text for w in ("浏览", "逛一逛", "观看", "阅读")):
        return 15
    return 0


def dwell_on_internal_page(dwell_seconds):
    """在支付宝内浏览/停留页等待并模拟浏览；若页面自动回到任务页则提前结束。"""
    w, h = screen_size()
    total = dwell_seconds + 10
    start = time.time()
    last_swipe = start
    last_check = 0.0
    log(f"  页面需停留约 {dwell_seconds} 秒，浏览等待 {total} 秒...")
    while time.time() - start < total:
        time.sleep(1.0)
        if time.time() - last_swipe >= 4.0:
            swipe(w // 2, int(h * 0.72), w // 2, int(h * 0.35), 450)
            last_swipe = time.time()
        if time.time() - last_check >= 2.5:
            last_check = time.time()
            root = dump_tree(timeout=3)
            if root is not None and is_task_page(root):
                log("  页面已自动回到任务列表")
                return True
            if root is not None and dismiss_page_dialog(root):
                log("  关闭页面权限/提示弹窗")
    root = dump_tree(timeout=4)
    if root is not None and is_task_page(root):
        log("  页面已自动回到任务列表")
        return True
    if root is not None and dismiss_page_dialog(root):
        log("  关闭页面权限/提示弹窗")
        time.sleep(1.0)
        root = dump_tree(timeout=4)
        if root is not None and is_task_page(root):
            log("  页面已自动回到任务列表")
            return True
    if top_ocr_says_task():
        return True
    nav = find_alipay_nav_close(root)
    if nav:
        log("  点击页面顶部关闭/返回")
        tap(*center(nav))
    else:
        back()
    time.sleep(1.2)
    return False


def inspect_alipay_page():
    """判断当前支付宝页面类型：task/browse/jump/redirect/internal/loading/unknown。"""
    root = dump_tree(timeout=3)
    if root is not None:
        if is_task_page(root):
            return "task", root, None, None, ""
        if looks_like_browse_root(root):
            return "browse", root, None, None, ""
        btn, label = find_jump_button(root)
        if btn is not None:
            return "jump", root, None, btn, label
        text = " ".join((t or d) for _, t, d, _ in visible_entries(root))
        if "正在跳转" in text:
            return "redirect", root, None, None, text
        if not text.strip():
            # 页面还在加载（WebView/小程序过渡），XML 里暂时没有可见文字
            return "loading", root, None, None, ""
        return "internal", root, None, None, text
    lines = ocr_top_lines(430)
    joined = " ".join(t for _, t in lines_to_boxes(lines))
    if "可领奖励" in joined or "秒后可领" in joined:
        return "browse", None, lines, None, joined
    if is_cash_venue_text(joined):
        return "task", None, lines, None, joined
    return "unknown", None, lines, None, joined


def verify_completion(task, before_balance, root):
    for attempt in range(6):
        bal = balance_from_root(root)
        if before_balance is not None and bal is not None and bal > before_balance + 0.004:
            return True, f"现金 {before_balance:.2f}→{bal:.2f} 元"
        if root is not None and is_task_page(root):
            tasks = parse_tasks(root)
            same = any(t.key() == task.key() and is_actionable(t) for t in tasks)
            if not same:
                return True, "任务已从列表消失/替换"
        if attempt < 5:
            time.sleep(1.0)
            if attempt in (1, 3):
                root = return_to_task_page(timeout=6)
            else:
                latest = dump_tree(timeout=6)
                if latest is not None and is_task_page(latest):
                    root = latest
    return False, f"任务仍在列表，余额 {balance_from_root(root)}"


def execute_task(task, args):
    before_balance = balance_from_root(dump_tree(timeout=7))
    log(f"执行任务：[{task.slot:02d}] {task.title} / {task.subtitle} ({task.reward_text})")
    if "观看视频" in task.title:
        finished = do_watch_videos(args)
        root_after = return_to_task_page(timeout=8)
        remaining = [t for t in parse_tasks(root_after) if "观看视频" in t.title and is_actionable(t)]
        if finished and not remaining:
            ok, why = verify_completion(task, before_balance, root_after)
        else:
            ok, why = False, f"仍有观看视频任务：{remaining[0].title if remaining else '未知'}"
        if ok:
            log(f"  完成：{why}")
        else:
            log(f"  未确认完成：{why}")
        return ok
    task_text = f"{task.title} {task.subtitle}"
    dwell_seconds = required_dwell_seconds(task)
    tap(*center(task.button_box))
    time.sleep(0.7)
    handled = False
    still_task_checks = 0
    deadline = time.time() + 14
    while time.time() < deadline:
        pkg = focus()[0]
        if is_external_pkg(pkg):
            log(f"  已跳转外部 App：{pkg}")
            wait_in_external_app(pkg, args, task)
            handled = True
            break
        kind, root, lines, btn, label = inspect_alipay_page()
        # dump_tree / OCR 耗时期间前台可能已切到外部 App，先复查一次
        pkg = focus()[0]
        if is_external_pkg(pkg):
            log(f"  已跳转外部 App：{pkg}")
            wait_in_external_app(pkg, args, task)
            handled = True
            break
        if kind == "loading":
            time.sleep(0.8)
            continue
        if kind == "task":
            still_task_checks += 1
            if still_task_checks >= 2:
                log("  点击后仍在任务页")
                handled = True
                break
            time.sleep(0.8)
            continue
        still_task_checks = 0
        if kind == "browse":
            _, detail = do_browse(args)
            log(f"  浏览页：{detail}")
            handled = True
            break
        if kind == "jump":
            log(f"  点击跳转页按钮“{label}”")
            tap(*center(btn))
            time.sleep(0.8)
            pkg = wait_external_launch(3.5)
            if not pkg and "百亿补贴" in task_text:
                pkg = wait_external_launch(2.5)
            if pkg:
                log(f"  已跳转外部 App：{pkg}")
                wait_in_external_app(pkg, args, task)
                handled = True
                break
            continue
        if kind == "redirect":
            pkg = wait_external_launch(3.0)
            if pkg:
                log(f"  已跳转外部 App：{pkg}")
                wait_in_external_app(pkg, args, task)
                handled = True
                break
            continue
        if kind == "unknown":
            full = ocr_full_lines()
            pkg = focus()[0]
            if is_external_pkg(pkg):
                log(f"  已跳转外部 App：{pkg}")
                wait_in_external_app(pkg, args, task)
                handled = True
                break
            fulltext = " ".join(t for _, t in lines_to_boxes(full))
            if "可领奖励" in fulltext or "秒后可领" in fulltext:
                _, detail = do_browse(args)
                log(f"  浏览页：{detail}")
                handled = True
                break
            btn, label = find_ocr_jump_button(full)
            if btn is not None:
                log(f"  点击跳转页按钮“{label}”")
                tap(*center(btn))
                time.sleep(0.8)
                pkg = wait_external_launch(3.0)
                if pkg:
                    log(f"  已跳转外部 App：{pkg}")
                    wait_in_external_app(pkg, args, task)
                    handled = True
                    break
                continue
            if not fulltext.strip():
                time.sleep(0.8)
                continue
            root = None
        # 支付宝内页面
        if root is not None:
            dismiss_page_dialog(root)
        if dwell_seconds > 0:
            dwell_on_internal_page(dwell_seconds)
        else:
            detail = handle_internal_page(root, args)
            log(f"  {detail}")
        handled = True
        break
    if not handled:
        log("  页面判定超时，尝试返回")
        back()
        time.sleep(0.8)
    root_after = return_to_task_page(timeout=10)
    ok, why = verify_completion(task, before_balance, root_after)
    if ok:
        log(f"  完成：{why}")
    else:
        log(f"  未确认完成：{why}")
    return ok


def print_tasks(root, tasks):
    balance = balance_from_root(root)
    log(f"余额：{balance if balance is not None else '?'} 元，共解析 {len(tasks)} 个任务")
    for t in tasks:
        elig, reason = classify_task(t)
        if elig and is_actionable(t):
            mark = f"可做({reason})"
        elif elig:
            mark = f"跳过(状态:{t.status})"
        else:
            mark = f"跳过({reason})"
        vis = "可见" if safe_task_box(t.button_box) else "需滚动"
        log(f"  [{t.slot:02d}] {t.reward_text:>7} {mark} {vis} | {t.title} / {t.subtitle}")


def main():
    ensure_ocr_interpreter()
    parser = argparse.ArgumentParser(description="支付宝菜鸟“现金活动会场”自动做任务")
    parser.add_argument("--dry-run", action="store_true", help="只解析并打印任务列表，不执行")
    parser.add_argument("--max-tasks", type=int, default=50, help="最多完成多少个任务（默认 50）")
    parser.add_argument("--swap-limit", type=int, default=3, help="连续多少次“换一换”未刷出新的可做任务即结束（默认 3，0 禁用“换一换”）")
    parser.add_argument("--app-wait", type=float, default=19.0, help="外部 App 停留秒数（默认 19，含页面加载余量）")
    parser.add_argument("--meituan-wait", type=float, default=40.0, help="美团视频停留秒数（默认 40）")
    parser.add_argument("--browse-timeout", type=float, default=45.0, help="浏览任务超时秒数（默认 45）")
    args = parser.parse_args()

    root = ensure_task_page()
    if root is None or not is_task_page(root):
        log("未能进入菜鸟“现金会场”")
        return 1
    root = scroll_list_to_top()
    if not args.dry_run:
        root, checked = maybe_checkin(root)
        if checked and (root is None or not is_task_page(root)):
            root = return_to_task_page()
    tasks = parse_tasks(root)
    if args.dry_run:
        print_tasks(root, tasks)
        return 0

    start_balance = balance_from_root(root)
    expected_balance = start_balance
    log(f"开始：余额 {start_balance} 元，共 {len(tasks)} 个任务")
    tried = set()
    done = 0
    failed = []
    pending = []  # 奖励延迟到账的任务（如头条极速版），先跳过、后续按余额确认
    pending_titles = set()
    swaps = 0
    empty_swaps = 0
    while done < args.max_tasks:
        root = dump_tree(timeout=8)
        if root is None or not is_task_page(root):
            root = recover_task_page()
        tasks = parse_tasks(root)
        if not tasks:
            log("没有解析到任务，停止")
            break
        bal_now = balance_from_root(root)
        if pending and bal_now is not None and expected_balance is not None:
            while pending and bal_now + 0.004 >= expected_balance + pending[0].reward:
                p = pending.pop(0)
                expected_balance = round(expected_balance + p.reward, 2)
                done += 1
                log(f"  延迟到账确认：{p.title} +{p.reward:.2f} 元，现金 {bal_now:.2f} 元（已完成 {done} 个）")
        if not pending and bal_now is not None:
            expected_balance = bal_now
        for t in tasks:
            if t.title in pending_titles:
                tried.add(t.key())
        candidates = [t for t in untried_doable_tasks(tasks, tried) if t.title not in pending_titles]
        if candidates:
            if empty_swaps:
                log(f"  发现新的可做任务，连续无新任务计数清零（原 {empty_swaps} 次）")
                empty_swaps = 0
        if not candidates:
            if args.swap_limit <= 0:
                log("当前可做任务已处理完，未启用“换一换”，结束")
                break
            if empty_swaps >= args.swap_limit:
                log(f"连续 {empty_swaps} 次“换一换”都没有刷出新的可做任务，结束")
                break
            box, root = bring_swap_into_view()
            if not box:
                log("找不到“换一换”按钮，结束")
                break
            before_sig = task_content_signature(parse_tasks(root))
            log(f"当前可做任务已处理完，点“换一换”（已连续 {empty_swaps} 次未刷出新的可做任务）")
            tap(*center(box))
            swaps += 1
            root, tasks, new_candidates, refreshed = wait_after_swap(before_sig, tried)
            if new_candidates:
                empty_swaps = 0
                names = "、".join(t.title for t in new_candidates[:3])
                more = f" 等 {len(new_candidates)} 个" if len(new_candidates) > 3 else ""
                log(f"  刷出新的可做任务：{names}{more}")
            else:
                empty_swaps += 1
                note = f"列表已刷新，共 {len(tasks)} 个任务" if refreshed else "等待超时/列表未变化"
                log(f"  未刷出新的可做任务（{note}，连续 {empty_swaps}/{args.swap_limit} 次）")
            continue
        task = candidates[0]
        tried.add(task.key())
        vis_task, root = bring_task_into_view(task.key(), task.slot)
        if vis_task is None:
            if locate_task(parse_tasks(root), task.key(), task.slot) is None:
                log(f"任务列表已刷新，跳过：{task.title}")
            else:
                log(f"无法把任务滚到可点击位置：{task.title}")
                failed.append(task.title)
            continue
        ok = execute_task(vis_task, args)
        if ok:
            done += 1
            if expected_balance is not None:
                expected_balance = round(expected_balance + vis_task.reward, 2)
        elif "头条极速版" in vis_task.title:
            pending.append(vis_task)
            pending_titles.add(vis_task.title)
            tried.add(vis_task.key())
            log(f"  奖励可能延迟到账，先不判失败、继续其他任务（待确认 {len(pending)} 个）")
        else:
            failed.append(vis_task.title)
        log(f"进度：已完成 {done} 个，失败/未确认 {len(failed)} 个")

    root = dump_tree(timeout=8)
    if root is None or not is_task_page(root):
        root = recover_task_page()
    final_balance = balance_from_root(root)
    if pending and final_balance is not None and expected_balance is not None:
        while pending and final_balance + 0.004 >= expected_balance + pending[0].reward:
            p = pending.pop(0)
            expected_balance = round(expected_balance + p.reward, 2)
            done += 1
            log(f"  延迟到账确认：{p.title} +{p.reward:.2f} 元，现金 {final_balance:.2f} 元（已完成 {done} 个）")
    log(f"结束：完成 {done} 个，失败/未确认 {len(failed)} 个，延迟到账待确认 {len(pending)} 个，"
        f"换一换 {swaps} 次（连续无新任务 {empty_swaps} 次），余额 {final_balance} 元")
    if failed:
        log("未确认完成：" + "、".join(failed))
    if pending:
        log("延迟到账待确认：" + "、".join(p.title for p in pending))
    return 0


if __name__ == "__main__":
    sys.exit(main())
