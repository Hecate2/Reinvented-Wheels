#!/usr/bin/env python3
"""拼多多 App“多多视频 → 优质作者红包”自动刷视频领现金脚本。

流程：
    启动/切到拼多多 → 底部“多多视频” → 左上角人形图标 → “优质作者红包” →
    解析“看视频领现金 / 看短剧领现金”卡片与状态（优先 uiautomator dump，
    列表动态刷新导致 dump 无法 idle 时自动用截图 OCR 兜底；点击坐标始终取
    当前卡片识别框中心，不使用固定卡片坐标）→
    对“待领取”逐一点击；在视频页用 OCR 识别左上角“现金 看N秒领”倒计时，
    视频播完倒计时停住时自动竖直上滑刷下一条，直到出现“恭喜领到 / 已领取” →
    返回列表继续领取下一个。遇到短剧页面无法截屏时，自动上滑切到可截屏的
    商品视频页继续 OCR 观看；若上滑误入更深的受保护短剧页，则返回一次后
    再尝试上滑。多返回一层、或退出过多回到多多视频/首页时，会自动识别
    页面并重新进入红包列表。

不依赖任何大模型视觉能力：列表优先 uiautomator dump，失败时用本机 OCR；
视频页的倒计时/领奖提示使用 OCR（复用 meituan_ocr.py，优先 RapidOCR，
macOS 可回退系统 Vision）。

用法：
    python3 pdd_redpackets.py [--refresh] [--dry-run] [--max-videos N]
                              [--wait-unlocked] [--max-wait-hours 12]
                              [--skip-drama] [--drama-seconds 300]
                              [--drama-retry-seconds 300]
                              [--drama-load-seconds 5]
                              [--watch-timeout 300]

依赖：adb；OCR 用 RapidOCR（pip install rapidocr-onnxruntime）或 macOS Vision。
"""
import argparse
import datetime
import os
import random
import re
import struct
import subprocess
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from difflib import SequenceMatcher

import meituan_ocr

PKG = "com.xunmeng.pinduoduo"
HERE = os.path.dirname(os.path.abspath(__file__))
UI_XML = "/sdcard/pdd_ui.xml"

CLAIM_TEXTS = ("看视频领现金", "看短剧领现金")
STATUS_TOKEN_RE = re.compile(
    r"待领取|已领取|待解锁|已完成|已领完|已抢光|已过期|今天可领|今日可领|明天可领|明日可领"
    r"|(?:今日|今天|明日|明天|次日)?\s*\d{1,2}:\d{2}\s*可领"
)
UNLOCK_TIME_RE = re.compile(r"(今日|今天|明天|明日|次日)?\s*(\d{1,2}):(\d{2})\s*可领")
OCR_CLAIM_RE = re.compile(r"看\s*(视频|短剧)\s*领\s*现\s*金")
OCR_FANS_RE = re.compile(r"^[\d.,]+万?粉丝$")
SAFE_CLOSE_EXACT = {
    "关闭", "跳过", "以后再说", "我知道了", "知道了", "取消", "下次再说",
    "稍后再说", "我再想想", "暂不开启", "暂不升级", "暂不更新", "放弃奖励",
    "放弃奖励离开", "残忍离开",
}

_SIZE = None


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def ensure_ocr_interpreter():
    """当前解释器没有 rapidocr 时，尝试切换到装了的解释器重新执行。"""
    if os.environ.get("PDD_REDPACKETS_REEXEC") == "1":
        return
    try:
        import importlib.util
        if importlib.util.find_spec("rapidocr_onnxruntime") is not None:
            return
    except Exception:
        pass
    candidates = [
        os.environ.get("PDD_REDPACKETS_PYTHON"),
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
            os.environ["PDD_REDPACKETS_REEXEC"] = "1"
            os.execv(cand, [cand, os.path.abspath(__file__), *sys.argv[1:]])
    log("提示：当前 Python 没有 rapidocr，macOS 将尝试系统 Vision（建议 pip install rapidocr-onnxruntime）")


# ------------------------------ adb ------------------------------

def adb(*args, timeout=20):
    try:
        r = subprocess.run(["adb", *args], capture_output=True, text=True, timeout=timeout)
        return r.stdout or ""
    except (subprocess.TimeoutExpired, OSError):
        return ""


def sh(*args, timeout=20):
    return adb("shell", *[str(a) for a in args], timeout=timeout)


def screen_size():
    global _SIZE
    if _SIZE:
        return _SIZE
    out = sh("wm", "size")
    m = re.search(r"(\d+)x(\d+)", out)
    _SIZE = (int(m.group(1)), int(m.group(2))) if m else (1080, 2408)
    return _SIZE


def tap(x, y):
    x, y = int(x), int(y)
    log(f"  tap ({x},{y})")
    sh("input", "tap", x, y)


def back():
    log("  返回")
    sh("input", "keyevent", "KEYCODE_BACK")


def swipe(x1, y1, x2, y2, ms=320):
    sh("input", "swipe", int(x1), int(y1), int(x2), int(y2), int(ms))


def focus():
    """返回前台 (包名, Activity)。"""
    out = adb("shell", "dumpsys", "window", timeout=10)
    cur = app = None
    for line in out.splitlines():
        m = re.search(r" ([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)", line)
        if not m:
            continue
        if "mCurrentFocus=" in line:
            cur = (m.group(1), m.group(2))
        elif "mFocusedApp=" in line:
            app = (m.group(1), m.group(2))
    return cur or app or ("", "")


def wake_screen():
    sh("input", "keyevent", "KEYCODE_WAKEUP", timeout=8)
    sh("wm", "dismiss-keyguard", timeout=8)


def launch_app():
    wake_screen()
    adb("shell", "monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1", timeout=15)
    deadline = time.time() + 15
    while time.time() < deadline:
        pkg, _ = focus()
        if pkg == PKG:
            return True
        time.sleep(0.8)
    return False


def force_stop_launch():
    adb("shell", "am", "force-stop", PKG, timeout=10)
    time.sleep(1.0)
    ok = launch_app()
    if ok:
        time.sleep(2.0)
    return ok


def capture_png(timeout=12):
    """内存截屏，返回 (PNG bytes, w, h)，不写磁盘。"""
    try:
        r = subprocess.run(
            ["adb", "exec-out", "screencap", "-p"],
            capture_output=True, timeout=timeout,
        )
        data = r.stdout or b""
        if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        w, h = struct.unpack(">II", data[16:24])
        if w < 100 or h < 100:
            return None
        return data, w, h
    except (subprocess.SubprocessError, OSError, ValueError):
        return None


def dump_ui(timeout=7):
    """成功返回 XML 字符串；失败返回 None（绝不读取上一次的旧文件）。"""
    try:
        r = subprocess.run(
            ["adb", "shell", "uiautomator", "dump", UI_XML],
            capture_output=True, text=True, timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    out = (r.stdout or "") + (r.stderr or "")
    if "dumped to" not in out:
        return None
    xml = adb("shell", "cat", UI_XML, timeout=6)
    return xml if "<hierarchy" in xml else None


# ------------------------------ UI 结构与页面识别 ------------------------------

@dataclass
class Node:
    text: str
    desc: str
    cls: str
    bounds: tuple
    clickable: bool


@dataclass
class Card:
    author: str
    claim: str
    kind: str
    status: str          # eligible / claimed / locked / unavailable / unknown
    status_text: str
    unlock: str
    bounds: tuple
    key: str = ""


@dataclass
class ListSnapshot:
    source: str          # xml / ocr
    cards: list
    signature: tuple
    lines: tuple = ()
    size: tuple = None


def parse_bounds(b):
    m = re.match(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", b or "")
    return tuple(map(int, m.groups())) if m else None


def valid_box(b):
    return b and b[2] > b[0] and b[3] > b[1]


def center(b):
    return (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0


def parse_nodes(xml):
    if not xml:
        return []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    nodes = []
    for e in root.iter("node"):
        a = e.attrib
        b = parse_bounds(a.get("bounds", ""))
        if not valid_box(b):
            continue
        nodes.append(Node(
            text=a.get("text", "").strip(),
            desc=a.get("content-desc", "").strip(),
            cls=a.get("class", "").split(".")[-1],
            bounds=b,
            clickable=a.get("clickable") == "true",
        ))
    return nodes


def get_ui_nodes(timeout=7):
    xml = dump_ui(timeout)
    return parse_nodes(xml) if xml else None


def find_node(nodes, pred):
    if not nodes:
        return None
    for n in nodes:
        if pred(n):
            return n
    return None


def find_text(nodes, text, contains=False):
    return find_node(nodes, lambda n: (text in n.text) if contains else (n.text == text))


def is_claim_text(t):
    return t in CLAIM_TEXTS or (t.startswith("看") and t.endswith("领现金") and len(t) <= 8)


def is_list_nodes(nodes):
    if not nodes:
        return False
    has_title = any(n.text == "优质作者红包" and n.bounds[1] < 320 for n in nodes)
    if not has_title:
        return False
    return any(is_claim_text(n.text) or n.text in ("待领取", "已领取", "待解锁")
               or "每天来看优质作者视频" in n.text for n in nodes)


def is_profile_nodes(nodes):
    if not nodes:
        return False
    texts = [n.text for n in nodes if n.text]
    if any(t in ("个人主页", "创作者通知", "我的追剧", "我的书架", "浏览记录") for t in texts):
        return True
    # 个人页里“优质作者红包 N个可领”是一个完整的文本节点；列表页标题是精确的“优质作者红包”
    return any(t.startswith("优质作者红包") for t in texts)


def is_home_nodes(nodes):
    if not nodes:
        return False
    return any(n.desc == "多多视频" for n in nodes) and any(n.desc in ("首页", "个人中心", "聊天") for n in nodes)


def is_feed_nodes(nodes):
    if not nodes:
        return False
    texts = [n.text for n in nodes if n.text]
    return any("发条友善的评论吧" in t for t in texts) or (
        any(n.cls == "EditText" for n in nodes) and any(t == "发送" for t in texts)
    )


def classify_page(nodes, pkg, act):
    if pkg and pkg != PKG:
        return "external"
    if nodes is not None:
        if is_list_nodes(nodes):
            return "list"
        if is_profile_nodes(nodes):
            return "profile"
        if is_home_nodes(nodes):
            return "home"
        if is_feed_nodes(nodes):
            return "feed"
        if find_safe_close(nodes):
            return "popup"
        return "other"
    # dump 失败：通常是视频/动态页面（系统等待界面空闲超时）
    a = (act or "").lower()
    if "mainframeactivity" in a:
        return "feed"
    if "newpageactivity" in a:
        return "secure_page"
    return "unknown"


def find_safe_close(nodes):
    if not nodes:
        return None
    cands = [n for n in nodes if n.text in SAFE_CLOSE_EXACT]
    if not cands:
        cands = [n for n in nodes if n.desc in SAFE_CLOSE_EXACT]
    return cands[0] if cands else None


# ------------------------------ 列表卡片解析 ------------------------------

def classify_status(status_texts):
    joined = " ".join(status_texts)
    if "待领取" in joined:
        return "eligible"
    if "已领取" in joined or "已完成" in joined or "已到账" in joined:
        return "claimed"
    if "待解锁" in joined or UNLOCK_TIME_RE.search(joined) or "可领" in joined:
        return "locked"
    if any(k in joined for k in ("已领完", "已抢光", "已过期", "明日再来", "明天再来")):
        return "unavailable"
    return "unknown"


def find_author(nodes, claim):
    """通过卡片中的“N万粉丝/3686粉丝”节点向上找作者名；找不到说明卡片未完整显示。"""
    fan_re = re.compile(r"^[\d.]+\s*万?粉丝$")
    fans = []
    for n in nodes:
        if n is claim or not n.text or not fan_re.match(n.text):
            continue
        b = n.bounds
        if b[3] < claim.bounds[1] and claim.bounds[1] - b[3] < 300:
            fans.append(n)
    if fans:
        fan = max(fans, key=lambda n: n.bounds[3])
        authors = []
        for n in nodes:
            if n is fan or not n.text or n.text == "粉丝":
                continue
            b = n.bounds
            # 排除顶部固定标题/横幅（“优质作者红包”“再领 N 个红包”等）
            if b[1] < 320 or n.text in ("优质作者红包", "再领", "顶部"):
                continue
            if b[3] <= fan.bounds[1] + 6 and fan.bounds[1] - b[3] < 140:
                if abs(b[0] - fan.bounds[0]) < 60:
                    authors.append(n)
        if authors:
            return max(authors, key=lambda n: n.bounds[3]).text
    return ""


def compact_text(s):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", s or ""))


def prefer_card_detail(old, new):
    """同一卡片在不同滚动位置可能被截断（例如待解锁时间还没进入屏幕），保留信息更完整的一份。"""
    if old is None:
        return new
    if (old.status == new.status == "locked"
            and old.unlock not in ("", "待解锁")
            and new.unlock in ("", "待解锁")):
        return old
    return new


def make_card_key(author, claim):
    return f"{compact_text(author)}|{claim}"


def keys_match(k1, k2):
    """OCR 文本可能因图标/裁边多出少量字符，用近似匹配识别同一张卡片。"""
    if not k1 or not k2:
        return False
    if k1 == k2:
        return True
    a1, sep1, c1 = k1.partition("|")
    a2, sep2, c2 = k2.partition("|")
    if not (sep1 and sep2) or c1 != c2:
        return False
    if a1 == a2:
        return True
    if min(len(a1), len(a2)) >= 3 and (a1 in a2 or a2 in a1):
        return True
    return SequenceMatcher(None, a1, a2).ratio() >= 0.82


def ocr_claim_text(text):
    compact = compact_text(text)
    m = OCR_CLAIM_RE.search(compact)
    if not m:
        return ""
    return "看短剧领现金" if m.group(1) == "短剧" else "看视频领现金"


def is_ocr_list(lines):
    if not lines:
        return False
    texts = [compact_text(t) for _, _, _, _, t in lines if t]
    has_title = any(t == "优质作者红包" or ("优质作者红包" in t and len(t) <= 9) for t in texts)
    if not has_title:
        return False
    if any(ocr_claim_text(t) for t in texts):
        return True
    if any(tok in t for t in texts for tok in ("待领取", "已领取", "待解锁", "现金红包待领取")):
        return True
    return any(UNLOCK_TIME_RE.search(t) for t in texts)


def parse_cards_from_lines(lines, w, h):
    """从截图 OCR 行解析卡片；所有点击框直接来自当前屏幕 OCR 坐标。"""
    if not lines:
        return []
    fans = []
    claims = []
    for item in lines:
        x1, y1, x2, y2, text = item
        if not text or not valid_box((x1, y1, x2, y2)):
            continue
        compact = compact_text(text)
        if OCR_FANS_RE.match(compact):
            fans.append(item)
        claim = ocr_claim_text(text)
        if claim:
            claims.append((item, claim))

    cards = []
    for c_item, claim in claims:
        cx1, cy1, cx2, cy2, _ = c_item
        fan_cands = []
        for f in fans:
            fx1, fy1, fx2, fy2, _ = f
            if fy2 <= cy1 + 10 and 0 <= cy1 - fy2 <= max(320, h * 0.14) and fx1 < cx1:
                fan_cands.append(f)
        if not fan_cands:
            # 作者/粉丝行还未完整进入屏幕，滚动后再解析
            continue
        fan = max(fan_cands, key=lambda f: f[3])

        author_cands = []
        for item in lines:
            x1, y1, x2, y2, text = item
            if item is fan or not text or not valid_box((x1, y1, x2, y2)):
                continue
            if y2 <= fan[1] + 8 and fan[1] - y2 <= max(110, h * 0.05):
                if abs(x1 - fan[0]) <= max(70, w * 0.09) and x2 > fan[0]:
                    compact = compact_text(text)
                    if (not UNLOCK_TIME_RE.search(compact)
                            and not any(k in compact for k in ("待领取", "已领取", "待解锁", "粉丝"))):
                        author_cands.append(item)
        if not author_cands:
            continue
        author_item = max(author_cands, key=lambda it: it[3])
        author = compact_text(author_item[4])
        if not author:
            continue

        status_texts = []
        unlock = ""
        for item in lines:
            if item is c_item:
                continue
            x1, y1, x2, y2, text = item
            if not text:
                continue
            my = (y1 + y2) / 2.0
            if not (cy1 - 125 <= my <= cy2 + 110):
                continue
            compact = compact_text(text)
            if STATUS_TOKEN_RE.search(compact):
                status_texts.append(text)
                m = UNLOCK_TIME_RE.search(compact)
                if m and not unlock:
                    unlock = m.group(0).replace(" ", "")
        status_text = " ".join(status_texts)
        status = classify_status(status_texts)
        if not unlock and "待解锁" in status_text:
            unlock = "待解锁"
        kind = "short_drama" if "短剧" in claim else "video"
        cards.append(Card(
            author=author,
            claim=claim,
            kind=kind,
            status=status,
            status_text=status_text or "未知状态",
            unlock=unlock,
            bounds=(cx1, cy1, cx2, cy2),
            key=make_card_key(author, claim),
        ))
    cards.sort(key=lambda x: (x.bounds[1], x.bounds[0]))
    return cards


def cards_signature(cards):
    return tuple((c.key, c.status, c.claim, c.unlock) for c in cards)


def parse_cards(nodes):
    if not nodes:
        return []
    cards = []
    claims = [n for n in nodes if is_claim_text(n.text)]
    for c in claims:
        cb = c.bounds
        status_texts = []
        for n in nodes:
            if n is c or not n.text or is_claim_text(n.text):
                continue
            nb = n.bounds
            cy = (nb[1] + nb[3]) / 2.0
            if not (cb[1] - 130 <= cy <= cb[3] + 95):
                continue
            if STATUS_TOKEN_RE.search(n.text):
                status_texts.append(n.text)
        status_text = " ".join(status_texts)
        status = classify_status(status_texts)
        unlock = ""
        m = UNLOCK_TIME_RE.search(status_text)
        if m:
            unlock = m.group(0).replace(" ", "")
        if not unlock and "待解锁" in status_text:
            unlock = "待解锁"
        author = find_author(nodes, c)
        if not author:
            # 卡片处于屏幕边缘未完整显示（作者/粉丝行还没进入视野），跳过，滚动后再解析
            continue
        kind = "short_drama" if "短剧" in c.text else "video"
        key = make_card_key(author, c.text)
        cards.append(Card(
            author=author,
            claim=c.text,
            kind=kind,
            status=status,
            status_text=status_text or "未知状态",
            unlock=unlock,
            bounds=cb,
            key=key,
        ))
    cards.sort(key=lambda x: (x.bounds[1], x.bounds[0]))
    return cards


def list_signature(nodes):
    if not nodes:
        return ()
    return tuple(sorted((n.text, n.bounds) for n in nodes if n.text))


def parse_unlock_datetime(card, now=None):
    now = now or datetime.datetime.now()
    m = UNLOCK_TIME_RE.search(card.status_text + " " + card.unlock)
    if not m:
        return None
    dayword = m.group(1) or "今日"
    try:
        hh, mm = int(m.group(2)), int(m.group(3))
    except ValueError:
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    base = now.date()
    if dayword in ("明天", "明日", "次日"):
        base += datetime.timedelta(days=1)
    return datetime.datetime.combine(base, datetime.time(hh, mm))


# ------------------------------ 导航与恢复 ------------------------------

def tap_node(n):
    x, y = center(n.bounds)
    tap(x, y)


def enter_profile_from_feed():
    """在多多视频 feed 中点击左上角人形图标，进入个人页。"""
    w, h = screen_size()
    # 有返回箭头时人形图标偏右（~0.125w）；无返回箭头时在左侧（~0.068w）
    for xr in (0.125, 0.068, 0.085):
        tap(int(w * xr), int(h * 0.063))
        time.sleep(1.2)
        nodes = get_ui_nodes(timeout=5)
        if nodes is not None and is_profile_nodes(nodes):
            return True
    return False


def open_redpacket_from_profile(nodes=None):
    """在个人页点击“优质作者红包”入口。"""
    for _ in range(2):
        cur = nodes if nodes is not None else get_ui_nodes()
        nodes = None
        if not cur:
            time.sleep(0.5)
            continue
        n = find_node(cur, lambda x: "优质作者红包" in x.text)
        if n:
            log(f"  点击入口：{n.text}")
            tap_node(n)
            time.sleep(1.8)
            return True
        # 有时入口在下方，向下滑一次再找
        w, h = screen_size()
        swipe(w * 0.5, h * 0.72, w * 0.5, h * 0.38, 300)
        time.sleep(0.8)
    return False


def enter_duoduo_video_from_home(nodes):
    n = find_node(nodes, lambda x: x.desc == "多多视频" or x.text == "多多视频")
    if not n:
        return False
    tap_node(n)
    time.sleep(2.2)
    # 等 feed 加载：feed 页面 dump 会失败（动态页面）或只包含评论框
    for _ in range(3):
        cur = get_ui_nodes(timeout=5)
        if cur is None or is_feed_nodes(cur):
            return True
        if is_home_nodes(cur):
            # 点击可能未生效，再点一次
            n2 = find_node(cur, lambda x: x.desc == "多多视频" or x.text == "多多视频")
            if n2:
                tap_node(n2)
                time.sleep(1.8)
            continue
        return True
    return True


def ensure_redpacket_list(refresh=False, initial_obs=None):
    """把当前界面带回“优质作者红包”列表；失败则重启 App 再试。"""
    if refresh:
        force_stop_launch()
    else:
        pkg, _ = focus()
        if pkg != PKG:
            launch_app()
            time.sleep(1.0)
    for phase in range(2):
        for _ in range(10):
            obs = initial_obs if initial_obs is not None else observe_page()
            initial_obs = None
            page = obs["page"]
            nodes = obs["nodes"]
            lines = obs["lines"]
            if page == "list":
                return True
            if page == "profile":
                log("  在个人页，进入优质作者红包")
                open_redpacket_from_profile(nodes)
                continue
            if page == "home":
                log("  在首页，点击“多多视频”")
                if nodes:
                    enter_duoduo_video_from_home(nodes)
                continue
            if page == "feed":
                log("  在多多视频，点击左上角人形图标")
                if enter_profile_from_feed():
                    continue
                # 如果点不到人形图标，尝试返回一层回到首页/其它入口
                back()
                time.sleep(1.0)
                continue
            if page == "popup":
                if nodes:
                    n = find_safe_close(nodes)
                    if n:
                        log(f"  关闭弹窗：{n.text or n.desc}")
                        tap_node(n)
                        time.sleep(0.8)
                        continue
                if lines:
                    box = find_safe_close_box(lines)
                    if box:
                        x1, y1, x2, y2, label = box
                        log(f"  关闭弹窗：{label}")
                        tap((x1 + x2) / 2, (y1 + y2) / 2)
                        time.sleep(0.8)
                        continue
            if page == "external":
                log("  拼多多不在前台，重新启动")
                if not launch_app():
                    time.sleep(1.0)
                else:
                    time.sleep(1.0)
                continue
            # other / secure_page / unknown：先尝试返回一层；短剧/视频页往往需要多返回一次
            back()
            time.sleep(1.1)
        if phase == 0:
            log("  多次恢复未到红包列表，重启拼多多重试")
            force_stop_launch()
            time.sleep(2.0)
    return False


def find_ocr_text_box(lines, pred):
    if not lines:
        return None
    for x1, y1, x2, y2, text in lines:
        if pred(compact_text(text), text):
            return (x1, y1, x2, y2)
    return None


def scroll_list_to_top():
    w, h = screen_size()
    last_sig = None
    same = 0
    for _ in range(12):
        shot = recognize_shot_with_data()
        if shot and is_reward_popup(shot[2]):
            if dismiss_reward_popup(shot):
                last_sig = None
                same = 0
                continue
            time.sleep(0.5)
            continue
        lines = shot[2] if shot else []
        w, h = (shot[0], shot[1]) if shot else screen_size()
        top_box = find_ocr_text_box(lines, lambda c, raw: c == "顶部")
        if top_box:
            x, y = center(top_box)
            tap(x, y)
            time.sleep(1.1)
            last_sig = None
            same = 0
            continue
        if lines:
            # 新列表滚到顶部时，优惠券横幅会出现在标题下方
            for x1, y1, x2, y2, text in lines:
                compact = compact_text(text)
                my = (y1 + y2) / 2.0
                if 300 < my < 650 and ("全场通用" in compact or "仅剩" in compact):
                    return snapshot_from_shot(shot)
            cards = parse_cards_from_lines(lines, w, h)
            sig = cards_signature(cards)
        else:
            sig = None
        if sig and sig == last_sig:
            same += 1
            if same >= 2:
                return snapshot_from_shot(shot)
        else:
            same = 0
            last_sig = sig
        swipe(w * 0.5, h * 0.26, w * 0.5, h * 0.84, 220)
        time.sleep(0.7)
    return None


def scroll_list_next():
    """慢速拖动列表，避免 input swipe 惯性滑动跳过卡片。"""
    w, h = screen_size()
    x = random.randint(int(w * 0.38), int(w * 0.62))
    swipe(x, h * 0.78, x + random.randint(-25, 25), h * 0.30, random.randint(1050, 1350))


# ------------------------------ OCR 与观看视频 ------------------------------

_LAST_LIST_SNAP = None


def _remember_list_snapshot(snap):
    global _LAST_LIST_SNAP
    if snap is not None:
        _LAST_LIST_SNAP = (time.time(), snap)
    return snap


def take_recent_list_snapshot(max_age=1.5, consume=False):
    """取刚刚观察到的列表快照，避免同一画面重复截图+OCR。"""
    global _LAST_LIST_SNAP
    if not _LAST_LIST_SNAP:
        return None
    ts, snap = _LAST_LIST_SNAP
    if time.time() - ts > max_age:
        return None
    if consume:
        _LAST_LIST_SNAP = None
    return snap


def snapshot_from_shot(shot):
    if not shot:
        return None
    w, h, lines = shot[0], shot[1], shot[2]
    if is_reward_popup(lines):
        return None
    if not is_ocr_list(lines):
        return None
    cards = parse_cards_from_lines(lines, w, h)
    snap = ListSnapshot("ocr", cards, cards_signature(cards), tuple(lines), (w, h))
    return _remember_list_snapshot(snap)


def recognize_shot_with_data():
    cap = capture_png()
    if not cap:
        return None
    data, w, h = cap
    try:
        lines = meituan_ocr.recognize(data, w, h)
    except Exception as e:
        log(f"  OCR 失败：{e}")
        return w, h, [], data
    return w, h, lines, data


def recognize_shot():
    shot = recognize_shot_with_data()
    if not shot:
        return None
    return shot[0], shot[1], shot[2]


def get_list_snapshot():
    """读取当前红包列表。优先识别截图 OCR，必要时回退 uiautomator dump。"""
    global _LAST_LIST_SNAP
    for attempt in range(3):
        shot = recognize_shot_with_data()
        if shot is None:
            return None
        w, h, lines, _data = shot
        if is_reward_popup(lines):
            _LAST_LIST_SNAP = None
            if attempt < 2 and dismiss_reward_popup(shot):
                continue
            return None
        if is_ocr_list(lines):
            cards = parse_cards_from_lines(lines, w, h)
            snap = ListSnapshot("ocr", cards, cards_signature(cards), tuple(lines), (w, h))
            return _remember_list_snapshot(snap)
        nodes = get_ui_nodes(timeout=5)
        if nodes and is_list_nodes(nodes):
            cards = parse_cards(nodes)
            snap = ListSnapshot("xml", cards, cards_signature(cards))
            return _remember_list_snapshot(snap)
        return None
    return None


def observe_page(ui_timeout=5):
    """识别当前页面；列表页不依赖 uiautomator idle，避免倒计时导致 dump 失败。"""
    pkg, act = focus()
    obs = {
        "page": "external", "pkg": pkg, "act": act,
        "nodes": None, "lines": None, "cards": [], "size": None,
    }
    global _LAST_LIST_SNAP
    if pkg and pkg != PKG:
        return obs
    shot = None
    for attempt in range(4):
        shot = recognize_shot_with_data()
        if shot is None:
            _LAST_LIST_SNAP = None
            a = (act or "").lower()
            obs["page"] = "secure_page" if "newpageactivity" in a else "unknown"
            return obs
        w, h, lines, _data = shot
        if is_reward_popup(lines):
            _LAST_LIST_SNAP = None
            if attempt < 3 and dismiss_reward_popup(shot):
                continue
            obs["size"] = (w, h)
            obs["lines"] = lines
            obs["page"] = "popup"
            return obs
        break
    if shot is None:
        return obs
    w, h, lines = shot[0], shot[1], shot[2]
    obs["size"] = (w, h)
    obs["lines"] = lines
    if is_ocr_list(lines):
        obs["page"] = "list"
        obs["cards"] = parse_cards_from_lines(lines, w, h)
        cards = obs["cards"]
        _remember_list_snapshot(ListSnapshot(
            "ocr", cards, cards_signature(cards), tuple(lines), (w, h)))
        return obs
    _LAST_LIST_SNAP = None
    nodes = get_ui_nodes(timeout=ui_timeout)
    page = classify_page(nodes, pkg, act)
    obs["page"] = page
    obs["nodes"] = nodes
    if page == "list":
        obs["cards"] = parse_cards(nodes or [])
        _remember_list_snapshot(ListSnapshot(
            "xml", obs["cards"], cards_signature(obs["cards"])))
    return obs


def detect_reward(lines, w, h):
    joined = " ".join(t for _, _, _, _, t in lines)
    if ("恭喜领到" in joined or "领取成功" in joined or "恭喜获得" in joined
            or ("恭喜" in joined and ("领到" in joined or "获得" in joined))):
        return "恭喜领到"
    if "已到账" in joined and ("红包" in joined or "现金" in joined):
        return "已到账"
    for x1, y1, x2, y2, t in lines:
        if x2 < w * 0.36 and y1 < h * 0.35 and y2 < h * 0.40:
            compact = compact_text(t)
            if ("已领取" in compact or ("已领" in compact and "取" in compact)
                    or compact == "已领"):
                return "已领取"
    return None


def detect_countdown(lines, w, h):
    for x1, y1, x2, y2, t in lines:
        if x1 > w * 0.45 or y1 > h * 0.42:
            continue
        compact = compact_text(t)
        m = re.search(r"(?:看|着)?(\d{1,3})秒领", compact)
        if m:
            return int(m.group(1)), t
        # 新版视频页左上角显示 "01:37领" 形式的 mm:ss 倒计时
        m = re.search(r"(?:看|着)?(\d{1,2}):(\d{2})领", compact)
        if m:
            return int(m.group(1)) * 60 + int(m.group(2)), t
    return None


def looks_like_list(lines):
    return is_ocr_list(lines)


def looks_like_modal(lines):
    joined = re.sub(r"\s+", "", " ".join(t for _, _, _, _, t in lines))
    if re.search(r"看\d+秒.*领现金", joined) and "秒领" not in joined:
        return True
    return False


def find_safe_close_box(lines):
    for x1, y1, x2, y2, t in lines:
        compact = re.sub(r"\s+", "", t)
        if compact in SAFE_CLOSE_EXACT:
            return x1, y1, x2, y2, compact
    return None


def is_reward_popup(lines):
    """识别领取成功的优惠券弹窗（它覆盖在列表上，后台列表仍会被 OCR 看到）。"""
    if not lines:
        return False
    joined = "".join(compact_text(t) for _, _, _, _, t in lines if t)
    if "成功领取" in joined and "红包" in joined and ("恭喜" in joined or "今日" in joined):
        return True
    if "去使用" in joined and ("后失效" in joined or "指定场景通用" in joined):
        return True
    # “额外得 X 折优惠券”也是红包列表顶部进度横幅的固定文案
    # （如“再领N个红包，额外得5折优惠券”），只检查屏幕中下方的弹窗正文。
    h = screen_size()[1]
    body_parts = []
    for _, y1, _, y2, t in lines:
        c = compact_text(t)
        if not c:
            continue
        if "再领" in c and "红包" in c:
            continue
        if (y1 + y2) / 2.0 < h * 0.15:
            continue
        body_parts.append(c)
    body = "".join(body_parts)
    if "额外得" in body and "优惠券" in body:
        return True
    return False


def _decode_png_rgb(data):
    try:
        import io
        import numpy as np
        from PIL import Image
        return np.asarray(Image.open(io.BytesIO(data)).convert("RGB"))
    except Exception:
        pass
    try:
        import cv2
        import numpy as np
        arr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
        if arr is not None:
            return arr[:, :, ::-1]
    except Exception:
        pass
    return None


def find_popup_close_point(data, w, h, lines):
    """从当前截图的像素中定位领奖弹窗右上角的白色圆形 X 按钮。"""
    marker_ys = []
    for x1, y1, x2, y2, t in lines or []:
        c = compact_text(t)
        if any(k in c for k in ("成功领取", "额外得", "去使用", "后失效", "指定场景通用")):
            marker_ys.append(y1)
    top_marker = min(marker_ys) if marker_ys else int(h * 0.33)
    y_lo = max(0, int(h * 0.10))
    y_hi = min(h - 1, top_marker - max(2, int(h * 0.003)), int(h * 0.55))
    x_lo = int(w * 0.5)
    arr = _decode_png_rgb(data) if data else None
    if arr is not None and arr.ndim == 3 and y_hi > y_lo + 8:
        try:
            import numpy as np
            sub = arr[y_lo:y_hi, x_lo:w]
            if sub.size:
                brightness = sub.min(axis=2)
                min_size = max(10, int(w * 0.015))
                max_size = int(w * 0.18)
                for thr in (205, 195, 185, 175):
                    ys, xs = np.where(brightness >= thr)
                    if len(xs) < 5:
                        continue
                    pts = set(zip(ys.tolist(), xs.tolist()))
                    best = None
                    while pts:
                        seed = pts.pop()
                        stack = [seed]
                        comp = [seed]
                        while stack:
                            cy, cx = stack.pop()
                            for dy in (-1, 0, 1):
                                ny = cy + dy
                                for dx in (-1, 0, 1):
                                    if not dx and not dy:
                                        continue
                                    nb = (ny, cx + dx)
                                    if nb in pts:
                                        pts.remove(nb)
                                        stack.append(nb)
                                        comp.append(nb)
                        cy0 = min(p[0] for p in comp)
                        cy1 = max(p[0] for p in comp)
                        cx0 = min(p[1] for p in comp)
                        cx1 = max(p[1] for p in comp)
                        bw = cx1 - cx0 + 1
                        bh = cy1 - cy0 + 1
                        if not (min_size <= bw <= max_size and min_size <= bh <= max_size):
                            continue
                        if not (0.5 <= bw / float(bh) <= 2.0):
                            continue
                        area = len(comp)
                        if best is None or area > best[0]:
                            best = (area, (cx0 + cx1) / 2.0 + x_lo,
                                    (cy0 + cy1) / 2.0 + y_lo)
                    if best is not None:
                        return int(round(best[1])), int(round(best[2]))
        except Exception:
            pass
    # 极端兜底：仍按当前屏幕尺寸落在该弹窗右上角区域
    return int(round(w * 0.848)), int(round(h * 0.282))


def dismiss_reward_popup(shot):
    """若当前是领奖后的优惠券弹窗，点击右上角 X 关闭。返回是否已点击。"""
    global _LAST_LIST_SNAP
    if not shot:
        return False
    w, h, lines = shot[0], shot[1], shot[2]
    if not is_reward_popup(lines):
        return False
    data = shot[3] if len(shot) >= 4 else None
    _LAST_LIST_SNAP = None
    x, y = find_popup_close_point(data, w, h, lines)
    x = max(0, min(w - 1, int(x)))
    y = max(0, min(h - 1, int(y)))
    log(f"  关闭领奖弹窗（点击右上角 X：{x},{y}）")
    tap(x, y)
    time.sleep(1.0)
    _LAST_LIST_SNAP = None
    return True


def do_vertical_swipe():
    """参考 adb_swipe_vertical.py：只在竖直方向上滑，坐标略带随机。"""
    w, h = screen_size()
    src_x = random.randint(int(w * 0.127), int(w * 0.715))
    src_y = random.randint(int(h * 0.291), int(h * 0.311))
    dst_x = max(0, min(w - 1, src_x + random.randint(-77, 120)))
    dst_y = src_y - random.randint(int(h * 0.25), int(h * 0.29))
    swipe(src_x, src_y, dst_x, max(0, dst_y), random.randint(350, 397))


def resolve_secure_drama_screen(deadline, back_first=False, load_seconds=0):
    """短剧受保护页无法截屏：通过上滑切到可截屏的商品视频页。

    上滑有时会进入更深的短剧播放页（仍无法截屏），此时返回一次后再尝试上滑。
    返回 recognize_shot() 的结果；预算耗尽仍无法截屏则返回 None。
    """
    if load_seconds > 0:
        log(f"  页面受保护无法截屏（短剧），预留加载 {load_seconds} 秒")
        time.sleep(load_seconds)
    backs = 0
    if back_first and time.time() < deadline:
        backs += 1
        log("  上滑后仍为受保护短剧页（可能进入更深短剧页），返回一次")
        back()
        time.sleep(1.5)
        shot = recognize_shot()
        if shot is not None:
            return shot
    swipes = 0
    while time.time() < deadline:
        swipes += 1
        log(f"  短剧页无法截屏，上滑尝试切到可截屏商品视频（第 {swipes} 次）")
        do_vertical_swipe()
        time.sleep(2.5)
        shot = recognize_shot()
        if shot is not None:
            return shot
        if time.time() >= deadline:
            break
        if backs < 4:
            backs += 1
            log("  上滑后仍无法截屏（可能进入更深短剧页），返回一次后再试上滑")
            back()
            time.sleep(1.5)
            shot = recognize_shot()
            if shot is not None:
                return shot
    return None


def next_drama_watch_seconds(args):
    """首次短剧尝试用较长默认时长，后续每次尝试用短时长。"""
    args.drama_attempts = getattr(args, "drama_attempts", 0) + 1
    if args.drama_attempts == 1:
        return args.drama_seconds, "首次"
    return args.drama_retry_seconds, f"第 {args.drama_attempts} 次"


def watch_video(card, args):
    """观看视频直到领奖/超时。返回 (result, note)。

    result: reward / blind / maybe_done / not_started / left / timeout / unknown
    """
    start = time.time()
    deadline = start + args.watch_timeout
    last_count = None
    last_change = start
    next_swipe = start + random.uniform(4.0, 7.5)
    seen_signal = False
    empty_shots = 0
    unknown_since = None
    modal_logged = False
    drama_mode = False

    while time.time() < deadline:
        shot = recognize_shot()
        now = time.time()
        if shot is None:
            empty_shots += 1
            if empty_shots >= 2:
                if not drama_mode and (card.kind == "short_drama" or time.time() - start > 5):
                    # FLAG_SECURE 短剧页：上滑切到可截屏的商品视频，再继续 OCR 倒计时流程
                    seconds, label = next_drama_watch_seconds(args)
                    drama_mode = True
                    log(f"  {label}短剧尝试：无法截屏，加载预留 {args.drama_load_seconds} 秒，"
                        f"最多用 {seconds} 秒尝试上滑切到商品视频")
                    # 短剧预算之外再留出识别受保护页、上滑和 OCR 的少量余量
                    deadline = time.time() + args.drama_load_seconds + seconds + 5
                    shot = resolve_secure_drama_screen(
                        deadline, back_first=False, load_seconds=args.drama_load_seconds)
                    if shot is None:
                        log(f"  短剧受保护页尝试 {seconds} 秒后仍无法截屏，退出观看")
                        return "blind", str(seconds)
                    log("  已切换到可截屏页面，继续识别倒计时/领奖提示")
                    empty_shots = 0
                    now = time.time()
                elif drama_mode:
                    # 商品视频页上滑后可能进入更深的受保护短剧页：返回一次再上滑回来
                    log("  再次遇到受保护短剧页，尝试返回一次并上滑切回可截屏页面")
                    shot = resolve_secure_drama_screen(deadline, back_first=True)
                    if shot is None:
                        log("  无法从受保护短剧页恢复到可截屏页面")
                        return "timeout", None
                    log("  已恢复可截屏页面，继续识别倒计时/领奖提示")
                    empty_shots = 0
                    now = time.time()
                else:
                    time.sleep(0.8)
                    continue
            else:
                time.sleep(0.8)
                continue
        empty_shots = 0
        w, h, lines = shot

        reward = detect_reward(lines, w, h)
        if reward:
            log(f"  看到领奖提示：{reward}")
            return "reward", reward

        if looks_like_list(lines):
            if seen_signal:
                log("  已回到红包列表")
                return "maybe_done", None
            return "not_started", None

        count_info = detect_countdown(lines, w, h)
        if count_info:
            seen_signal = True
            unknown_since = None
            count, raw = count_info
            prev_count = last_count
            if last_count != count:
                if last_count is not None and count > last_count:
                    # 倒计时刷新/换了新任务，重置滑动计时
                    next_swipe = now + random.uniform(4.0, 7.5)
                last_count = count
                last_change = now
                log(f"  倒计时 {count} 秒")
            if count > 0 and (prev_count is None or count > prev_count):
                # 任务本身可能就要求看 180 秒以上；按可见倒计时补足预算并留余量
                needed = now + count + 25
                cap = start + max(args.watch_timeout + 120, 600)
                if needed > deadline and deadline < cap:
                    deadline = min(needed, cap)
            if count <= 0:
                time.sleep(0.5)
                continue
            frozen = now - last_change >= 4.0
            periodic = count > 2 and now >= next_swipe
            swiped = False
            if frozen or periodic:
                log(f"  {'倒计时停住' if frozen else '定时'}上滑视频")
                do_vertical_swipe()
                next_swipe = now + random.uniform(4.0, 7.5)
                last_change = now
                swiped = True
            time.sleep(0.7 if swiped else 0.25)
            continue

        if looks_like_modal(lines):
            seen_signal = True
            unknown_since = None
            if not modal_logged:
                log("  等待视频加载/开红包弹窗...")
                modal_logged = True
            time.sleep(0.5)
            continue

        safe_box = find_safe_close_box(lines)
        if safe_box:
            x1, y1, x2, y2, label = safe_box
            log(f"  关闭弹窗：{label}")
            tap((x1 + x2) / 2, (y1 + y2) / 2)
            unknown_since = None
            time.sleep(0.8)
            continue

        if unknown_since is None:
            unknown_since = now
        if now - unknown_since > 12:
            log("  长时间未识别到倒计时或领奖提示，退出观看")
            return "unknown", None
        time.sleep(0.4)
    log(f"  观看超时（已等待 {time.time() - start:.0f} 秒）")
    return "timeout", None


# ------------------------------ 领取单个红包 ------------------------------

def check_card_on_current_screen(key):
    """在当前列表画面中查找指定卡片状态；找不到返回 None。"""
    snap = take_recent_list_snapshot(max_age=1.5) or get_list_snapshot()
    if not snap:
        return None
    for c in snap.cards:
        if keys_match(c.key, key):
            return c.status
    return None


def return_from_short_drama_to_list():
    """从短剧页回到红包列表。

    短剧可能只需要返回 1 次，也可能先回到短剧详情等中间页、需要返回 2 次。
    因此绝不连续盲按返回：每次返回前先识别当前页面，已在列表就不返回；
    返回一次后交给 ensure_redpacket_list() 重新识别，到列表立即停止，
    若误退到个人页/多多视频/首页则重新导航回红包列表。
    """
    obs = observe_page()
    page = obs["page"]
    if page == "list":
        log("  当前已在红包列表，无需返回")
        return True
    if page in ("profile", "home", "feed", "external", "popup"):
        log(f"  短剧页已离开（当前 {page}），重新导航回红包列表")
        return ensure_redpacket_list(initial_obs=obs)
    # 仍在短剧/中间页：只返回一次，之后每一步都重新识别页面
    back()
    time.sleep(1.0)
    return ensure_redpacket_list()


def claim_card(card, args):
    """点击并观看一个红包。返回 (success_bool_or_None, note)。"""
    # 当前卡片可能靠近屏幕下方，确保点击点有效
    result = "not_started"
    note = None
    for attempt in range(2):
        tap_node(card)
        time.sleep(2.0)
        result, note = watch_video(card, args)
        if result != "not_started":
            break
        log("  点击后仍在列表，重试点击")
        time.sleep(0.8)

    if result == "not_started":
        return False, "点击未生效"

    if result == "reward":
        back()
        time.sleep(1.0)
        ok = ensure_redpacket_list()
        return True, note or "已领到"

    if result == "maybe_done":
        ok = ensure_redpacket_list()
        status = check_card_on_current_screen(card.key) if ok else None
        if status == "claimed":
            return True, "列表显示已领取"
        if status == "eligible":
            return False, "观看中断，返回列表后红包仍待领取"
        return None, "观看中断且未能确认领取状态"

    if result == "blind":
        # 短剧可能 1~2 次返回才到列表，逐次识别并确认，避免多按返回退出列表
        ok = return_from_short_drama_to_list()
        status = check_card_on_current_screen(card.key) if ok else None
        watched = note or str(getattr(args, "drama_seconds", "?"))
        if status == "claimed":
            return True, "列表中已变为已领取"
        if status == "eligible":
            return False, f"定时观看 {watched} 秒后仍未领取"
        return None, "短剧观看完成，状态待下次扫描确认"

    # timeout / unknown / left
    if result != "left":
        back()
        time.sleep(1.0)
    ok = ensure_redpacket_list()
    status = check_card_on_current_screen(card.key) if ok else None
    if status == "claimed":
        return True, "列表中已变为已领取"
    return False, f"观看未完成（{result}）"


# ------------------------------ 扫描/主流程 ------------------------------

def collect_all_cards():
    """回到列表顶部，向下扫描全列表，返回去重后的 Card 列表。"""
    cards = {}
    pending = scroll_list_to_top()
    last_sig = None
    same_count = 0
    for _ in range(60):
        snap = pending
        pending = None
        if snap is None:
            snap = get_list_snapshot()
        if not snap:
            if not ensure_redpacket_list():
                break
            snap = take_recent_list_snapshot(max_age=1.5, consume=True) or get_list_snapshot()
            if not snap:
                break
        for c in snap.cards:
            existing = next((k for k in cards if keys_match(k, c.key)), None)
            store_key = existing or c.key
            cards[store_key] = prefer_card_detail(cards.get(store_key), c)
        sig = snap.signature
        if sig == last_sig:
            same_count += 1
            if same_count >= 3:
                break
        else:
            same_count = 0
            last_sig = sig
        scroll_list_next()
        time.sleep(0.9)
    return list(cards.values())


def pending_cards(cards):
    return [c for c in cards if c.status == "eligible"]


def key_is_attempted(key, attempted):
    return any(keys_match(key, k) for k in attempted)


def selected_target(cards, attempted, args):
    for c in cards:
        if c.status != "eligible" or key_is_attempted(c.key, attempted):
            continue
        if c.kind == "short_drama" and args.skip_drama:
            continue
        return c
    return None


def print_locked_summary(locked):
    if not locked:
        return
    log("暂未解锁的红包：")
    for c in locked.values():
        log(f"  [待解锁] {c.author}  {c.unlock or c.status_text}")


def main():
    ap = argparse.ArgumentParser(description="拼多多多多视频优质作者红包自动领取")
    ap.add_argument("--refresh", action="store_true", help="运行前强制停止并重启拼多多")
    ap.add_argument("--dry-run", action="store_true", help="只扫描并打印红包列表，不点击领取")
    ap.add_argument("--max-videos", type=int, default=50, help="本次最多尝试领取几个红包（默认 50）")
    ap.add_argument("--wait-unlocked", action="store_true",
                    help="当前可领的红包领完后，如有定时解锁红包则等到解锁时间继续领")
    ap.add_argument("--max-wait-hours", type=float, default=12.0,
                    help="--wait-unlocked 最长等待小时数（默认 12）")
    ap.add_argument("--skip-drama", action="store_true", help="跳过“看短剧领现金”红包")
    ap.add_argument("--drama-seconds", type=int, default=300,
                    help="首次短剧尝试的最长观看预算秒数（默认 300）")
    ap.add_argument("--drama-retry-seconds", type=int, default=300,
                    help="后续每次短剧尝试的最长观看预算秒数（默认 300）")
    ap.add_argument("--drama-load-seconds", type=int, default=5,
                    help="每次短剧尝试预留的页面加载秒数（默认 5）")
    ap.add_argument("--watch-timeout", type=int, default=300,
                    help="单个视频基础观看超时秒数（默认 300，识别到更长倒计时会自动补足）")
    args = ap.parse_args()
    args.drama_attempts = 0

    ensure_ocr_interpreter()
    backend = meituan_ocr.backend_name()
    if not backend:
        log("没有可用的 OCR 后端：请先 pip install rapidocr-onnxruntime")
        return 1
    log(f"OCR 后端：{backend}")
    meituan_ocr.prewarm(False, *screen_size())

    wake_screen()
    pkg, _ = focus()
    if args.refresh or pkg != PKG:
        if args.refresh:
            log("强制重启拼多多...")
            force_stop_launch()
        else:
            log("启动拼多多...")
            launch_app()
            time.sleep(1.0)
    if not ensure_redpacket_list():
        log("无法进入“优质作者红包”列表，退出")
        return 1

    if args.dry_run:
        cards = collect_all_cards()
        if not cards:
            log("没有扫描到红包卡片（可能今日已领完或页面结构变化）")
        broad = {"eligible": "可领取", "claimed": "已领取", "locked": "待解锁",
                 "unavailable": "不可领", "unknown": "未知"}
        for c in cards:
            extra = f"  {c.unlock}" if c.unlock else ""
            log(f"[{broad.get(c.status, c.status)}] {c.author}  {c.claim}  ({c.status_text}){extra}")
        return 0

    attempted = set()
    locked_seen = {}
    attempts = 0
    confirmed = 0
    uncertain = 0
    failed = 0
    skipped_drama = 0

    while attempts < args.max_videos:
        locked_seen = {}
        pending_snap = scroll_list_to_top()
        last_sig = None
        same_count = 0
        while attempts < args.max_videos:
            snap = pending_snap
            pending_snap = None
            if snap is None:
                snap = get_list_snapshot()
            if not snap:
                log("  当前不在红包列表，尝试恢复")
                if not ensure_redpacket_list():
                    log("  无法回到红包列表，结束")
                    attempts = args.max_videos
                    break
                pending_snap = take_recent_list_snapshot(max_age=1.5, consume=True)
                last_sig = None
                same_count = 0
                continue

            cards = snap.cards
            for c in cards:
                if c.status == "locked":
                    existing = next((k for k in locked_seen if keys_match(k, c.key)), None)
                    store_key = existing or c.key
                    locked_seen[store_key] = prefer_card_detail(locked_seen.get(store_key), c)

            # 处理被 --skip-drama 跳过的短剧卡
            for c in cards:
                if (c.kind == "short_drama" and c.status == "eligible" and args.skip_drama
                        and not key_is_attempted(c.key, attempted)):
                    attempted.add(c.key)
                    skipped_drama += 1
                    log(f"跳过短剧红包：{c.author}")

            target = selected_target(cards, attempted, args)
            if target is not None:
                attempted.add(target.key)
                attempts += 1
                log(f"领取 {target.author}  [{target.claim}]  {target.status_text}")
                ok, note = claim_card(target, args)
                if ok is True:
                    confirmed += 1
                    log(f"  ✔ 完成：{note}")
                elif ok is None:
                    uncertain += 1
                    log(f"  ? 状态待确认：{note}")
                else:
                    failed += 1
                    log(f"  ✘ 失败：{note}")
                last_sig = None
                same_count = 0
                pending_snap = take_recent_list_snapshot(max_age=1.5, consume=True)
                continue

            sig = snap.signature
            if sig == last_sig:
                same_count += 1
                if same_count >= 3:
                    log("已到红包列表底部")
                    break
            else:
                same_count = 0
                last_sig = sig
            scroll_list_next()
            time.sleep(0.9)

        if attempts >= args.max_videos:
            break
        if not args.wait_unlocked:
            break

        # 计算最近的可解锁时间
        now = datetime.datetime.now()
        candidates = []
        for c in locked_seen.values():
            dt = parse_unlock_datetime(c, now)
            if dt and dt > now + datetime.timedelta(seconds=2):
                candidates.append((dt, c))
        if not candidates:
            break
        dt, c = min(candidates, key=lambda x: x[0])
        wait_sec = (dt - now).total_seconds() + 8
        max_wait = args.max_wait_hours * 3600
        if wait_sec > max_wait:
            log(f"最近解锁时间 {dt.strftime('%m-%d %H:%M')}，超过最长等待 {args.max_wait_hours:g} 小时，不等待")
            break
        log(f"等待红包解锁：{c.author} {c.unlock or c.status_text} → {dt.strftime('%m-%d %H:%M')}（{int(wait_sec)} 秒）")
        deadline = time.time() + wait_sec
        last_log = time.time()
        while time.time() < deadline:
            time.sleep(min(30.0, max(0.0, deadline - time.time())))
            if time.time() - last_log >= 300:
                rem = max(0, int(deadline - time.time()))
                log(f"  仍在等待解锁，剩余 {rem // 60} 分 {rem % 60} 秒")
                last_log = time.time()
        wake_screen()
        # 重新打开列表，让页面刷新解锁状态
        back()
        time.sleep(1.2)
        if not ensure_redpacket_list():
            log("解锁后无法回到红包列表，结束")
            break

    print_locked_summary(locked_seen)
    log(f"本次共尝试 {attempts} 个红包：确认领取 {confirmed} 个，待确认 {uncertain} 个，失败 {failed} 个"
        + (f"，跳过短剧 {skipped_drama} 个" if skipped_drama else ""))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print()
        log("已中断")
        sys.exit(130)
