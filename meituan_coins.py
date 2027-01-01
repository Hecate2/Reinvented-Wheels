#!/usr/bin/env python3
"""美团 App 游戏区自动玩“试玩/指定游戏 N 秒奖励美团币”。

流程：进入“视频 → 游戏”区 → 同时做 UI dump（卡片标题/启动点/分区）与截图 OCR（+N 徽标/秒数）→
选美团界面显示带奖励徽标的卡（不因 JSON 已有 rewarded/skipped 记录跳过，仅按本轮内存去重）→
启动后不点屏幕，累计停留时间（含广告页、排除外部 App）→ 双击返回 → 立即截图 OCR 捕获“任务完成 +N”toast；
第 1 次未领到则先记入内存并立即原地重试，不重启美团；连续 2 次未领到才 force-stop 重启美团，
随后回到游戏区顶部照常扫描（不假设重启后仍会给出原游戏列表，本轮不再重试该卡）。
遇到“需要重启游戏才能更新”提示时，等停留时间足够后再点确认并立即退出。
已处理记录按天保存在 meituan_coins_state.json。

用法：
    python3 meituan_coins.py [--refresh] [--dry-run] [--max-games N]

依赖：adb；OCR 用 RapidOCR（pip install rapidocr-onnxruntime）。若当前 python 没有 rapidocr，
脚本会自动尝试 /usr/bin/python3、/tmp/mtocr/bin/python（也可用环境变量 MEITUAN_COINS_PYTHON 指定）。
macOS 无 RapidOCR 时回退系统 Vision（app_ocr.swift）。
"""
import argparse
import concurrent.futures
import json
import os
import re
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass

import app_ocr

PKG = "com.sankuai.meituan"
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(HERE, "meituan_coins_state.json")
UI_XML = "/sdcard/mt_ui.xml"

REWARD_RE = re.compile(r"[+＋]\s*(\d{1,4})")
TRY_SECONDS_RE = re.compile(r"试玩\s*(\d+)\s*秒")
SECTION_SECONDS_RE = re.compile(r"(?:玩指定游戏|指定游戏)?\s*(\d+)\s*秒\s*可(?:得|领)")
SECTION_DEFAULT = {"好游推荐": 60, "小编精选": 80, "热门内容": 120}
SECTION_NAMES = set(SECTION_DEFAULT)
NOT_TITLE = {"去玩", "热", "新", "联动", "首发", "热门", "福利", "广告", "超快", "提现", "更多",
             "正版", "全部", "最新", "推荐", "游戏", "赚钱", "查看全部", "去完成", "搜索",
             "好游推荐", "小编精选", "热门内容", "游戏分类", "新游榜", "热门榜", "最近在玩"}
DONE_STATUSES = {"rewarded", "already", "failed", "skipped"}
SAFE_CLOSE_RE = re.compile(r"取消|关闭|跳过|以后再说|暂不开启|暂不|下次再说|我再想想|我知道了|知道了|稍后再说|暂不更新|暂不升级")
AD_LEAVE_RE = re.compile(r"放弃奖励离开|放弃奖励|放弃离开")
AD_CLOSE_RE = re.compile(r"关闭|跳过|关闭广告|跳过广告|关闭页面|以后再说|暂不")
TOAST_TITLE_RE = re.compile(r"任务完成|恭喜获得|奖励已到账|领取成功")
TOAST_SKIP_RE = re.compile(r"已完成|继续|更多游戏")
ALREADY_RE = re.compile(r"已达上限|已达到上限|已领完|今日已领|已经领过|明天再来|明日再来|次数已用完|今日次数")
FAIL_TOAST_RE = re.compile(r"广告任务未完成|无法获得奖|任务未完成|未完成，无法")
UPDATE_RESTART_RE = re.compile(
    r"(?:重启|重新启动|重新进入)[\s\S]{0,16}(?:游戏|更新|升级|生效)"
    r"|(?:更新|升级|新版本|版本)[\s\S]{0,16}(?:重启|重新启动|重新进入)"
    r"|需要重启游戏"
)
UPDATE_RESTART_CONFIRM_RE = re.compile(
    r"^\s*(?:确认|确定|好的|好|确认重启(?:游戏)?|立即重启(?:游戏)?|退出并重启|退出重启"
    r"|重启并更新(?:游戏)?|重启更新(?:游戏)?|重启(?:游戏)?|重新启动(?:游戏)?"
    r"|立即更新(?:并重启)?|更新并重启(?:游戏)?|确认更新(?:并重启)?|确认并重启|立即重启更新|立即重启并更新)\s*$"
)
UPDATE_RESTART_EXCLUDE_RE = re.compile(r"取消|关闭|跳过|暂不|稍后|以后再说|下次再说|我再想想")
SYSTEM_PKG_RE = re.compile(r"launcher|desktop|systemui|keyguard|(?:^|\.)home(?:$|\.)", re.I)

AD_APPS = set()
_SIZE = None


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def ensure_ocr_interpreter():
    """当前解释器没有 rapidocr 时，自动切换到一个装了的解释器重新执行。"""
    if os.environ.get("MEITUAN_COINS_REEXEC") == "1":
        return
    try:
        import importlib.util
        if importlib.util.find_spec("rapidocr_onnxruntime") is not None:
            return
    except Exception:
        pass
    candidates = [os.environ.get("MEITUAN_COINS_PYTHON"), os.environ.get("MEITUAN_PYTHON"),
                  "/usr/bin/python3", "/tmp/mtocr/bin/python"]
    for cand in candidates:
        if not cand or not os.path.exists(cand):
            continue
        try:
            if os.path.realpath(cand) == os.path.realpath(sys.executable):
                continue
            r = subprocess.run([cand, "-c", "import rapidocr_onnxruntime"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        except Exception:
            continue
        if r.returncode == 0:
            os.environ["MEITUAN_COINS_REEXEC"] = "1"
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


def double_back():
    log("  快速双击返回")
    sh("input", "keyevent", "KEYCODE_BACK", "KEYCODE_BACK")


def swipe(x1, y1, x2, y2, ms=300):
    sh("input", "swipe", int(x1), int(y1), int(x2), int(y2), ms)


def focus():
    """返回前台 (包名, Activity)；优先 mCurrentFocus，其次 mFocusedApp。"""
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


def is_ad_activity(act):
    a = (act or "").lower()
    return "adactivity" in a or ".ads." in a or "ads." in a or "advert" in a or "rewardad" in a


def is_game_activity(act):
    a = (act or "").lower()
    if is_ad_activity(act):
        return False
    return "mgc" in a or "gameactivity" in a or "gameplay" in a


def capture_png(timeout=15):
    """内存截屏，返回 (PNG bytes, w, h)，不写磁盘。"""
    try:
        r = subprocess.run(
            ["adb", "exec-out", "screencap", "-p"],
            capture_output=True, check=True, timeout=timeout,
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


def dump_ui():
    try:
        r = subprocess.run(["adb", "shell", "uiautomator", "dump", UI_XML],
                           capture_output=True, text=True, timeout=5)
        out = (r.stdout or "") + (r.stderr or "")
    except (subprocess.TimeoutExpired, OSError):
        return None
    if "dumped to" not in out:
        return None
    xml = adb("shell", "cat", UI_XML, timeout=6)
    return xml if "<hierarchy" in xml else None


def _shot_ocr_cap(accurate=False):
    for _ in range(2):
        cap = capture_png()
        if cap:
            break
    else:
        return 0, 0, [], None
    data, w, h = cap
    try:
        lines = app_ocr.recognize(data, w, h, accurate)
    except Exception as e:
        log(f"  OCR 失败：{e}")
        return w, h, None, data
    return w, h, lines, data


def _shot_and_ocr(accurate=False):
    w, h, lines, _ = _shot_ocr_cap(accurate)
    return w, h, lines


# ------------------------------ 界面结构 ------------------------------

@dataclass
class Node:
    cls: str
    text: str
    desc: str
    rid: str
    clickable: bool
    bounds: tuple
    package: str


def parse_bounds(b):
    m = re.match(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", b or "")
    return tuple(map(int, m.groups())) if m else None


def parse_nodes(xml):
    if not xml:
        return []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    nodes = []

    def walk(e):
        if e.tag != "node":
            for child in e:
                walk(child)
            return
        a = e.attrib
        b = parse_bounds(a.get("bounds", ""))
        # 祖先 bounds 无效（如 WebView 中隐藏的轮播项 [0,0][0,0]）时，
        # 后代可能仍带过期的非零 bounds；整棵子树都不可见，必须跳过。
        if not valid_box(b):
            return
        nodes.append(Node(
            cls=a.get("class", "").split(".")[-1],
            text=a.get("text", "").strip(),
            desc=a.get("content-desc", "").strip(),
            rid=a.get("resource-id", ""),
            clickable=a.get("clickable") == "true",
            bounds=b,
            package=a.get("package", ""),
        ))
        for child in e:
            walk(child)

    walk(root)
    return nodes


def center(b):
    return (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0


def valid_box(b):
    return b and b[2] > b[0] and b[3] > b[1]


def content_rect(nodes, w, h):
    """App 可见内容区：排除顶部标签栏和底部系统导航栏。"""
    top = int(h * 0.085)
    tabs_y2 = [n.bounds[3] for n in nodes
               if valid_box(n.bounds) and n.text in ("畅听", "小说", "游戏", "短剧", "推荐", "搜索")
               and n.bounds[1] < h * 0.12 and n.bounds[3] < h * 0.16]
    if tabs_y2:
        top = min(int(h * 0.13), max(tabs_y2) + 32)
    bottom = int(h * 0.921)
    for n in nodes:
        b = n.bounds
        if valid_box(b) and b[0] <= 1 and b[1] <= 1 and b[2] >= w - 1 and h * 0.85 < b[3] <= h:
            bottom = max(bottom, min(b[3], h))
    return top, bottom


def title_ok(t):
    if not t or len(t) < 2 or len(t) > 14 or t in NOT_TITLE:
        return False
    if REWARD_RE.search(t) or re.search(r"秒|可得|领取|去玩|查看|广告|¥|￥|元|美团币|规则|说明|[，,。；;]$", t):
        return False
    return True


@dataclass
class Card:
    title: str
    launch: tuple
    kind: str = "ocr"
    title_box: tuple = (0, 0, 0, 0)
    span_x: tuple = (0, 0)
    anchor_x: float = 0.0
    card_box: tuple = (0, 0, 0, 0)
    reward: int = 0
    seconds: int = 0
    try_seconds: int = None
    ref_y: float = 0.0


@dataclass
class Screen:
    w: int
    h: int
    lines: list
    xml: str
    nodes: list
    top: int
    bottom: int
    cards: list = None
    ocr_ok: bool = True
    png: bytes = None


def capture_screen(accurate=False, with_ui=True):
    if with_ui:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            f_img = ex.submit(_shot_ocr_cap, accurate)
            f_xml = ex.submit(dump_ui)
            w, h, lines, png = f_img.result()
            xml = f_xml.result()
    else:
        w, h, lines, png = _shot_ocr_cap(accurate)
        xml = None
    nodes = parse_nodes(xml)
    if not w or not h:
        return Screen(0, 0, [], None, [], 0, 0, None, False)
    ocr_ok = lines is not None
    top, bottom = content_rect(nodes, w, h)
    return Screen(w, h, lines or [], xml, nodes, top, bottom,
                  ocr_ok=ocr_ok, png=png)


def grab_screen():
    """截图 + OCR + UI dump；截图或 OCR 失败时重试，避免误判页面到底。"""
    for _ in range(2):
        screen = capture_screen()
        if screen.w and screen.ocr_ok:
            return screen
        log("  截图/OCR 失败，重试")
        time.sleep(0.6)
    return None


def parse_ui_cards(screen):
    """从 uiautomator 树解析三类卡片：去玩大卡、图标行、热门内容网格。"""
    if screen.cards is not None:
        return screen.cards
    w, h, top, bottom = screen.w, screen.h, screen.top, screen.bottom
    nodes = screen.nodes
    cards = []
    text_nodes = [n for n in nodes if n.cls == "TextView" and n.text and title_ok(n.text) and valid_box(n.bounds)]
    btn_nodes = [n for n in nodes if n.text == "去玩" and valid_box(n.bounds)]

    # 1) 带“去玩”按钮的大卡/排行榜行
    for btn in btn_nodes:
        bb = btn.bounds
        bcx, bcy = center(bb)
        if not (top + 8 < bcy < bottom - 8 and 20 < bcx < w - 20):
            continue
        cands = []
        for t in text_nodes:
            tb = t.bounds
            tcx, tcy = center(tb)
            if tb[2] > bb[0] + 30 or tb[0] > bb[0]:
                continue
            if not (bb[1] - 60 <= tcy <= bb[3] + 45) or abs(tcy - bcy) > 95:
                continue
            cands.append((abs(tcy - bcy) * 2 + max(0, bb[0] - tb[2]) * 0.2, t))
        if not cands:
            continue
        tn = min(cands, key=lambda x: x[0])[1]
        tb = tn.bounds
        cards.append(Card(
            title=tn.text, launch=(int(bcx), int(bcy)), kind="button",
            title_box=tb, span_x=(tb[0] - 25, bb[2] + 35), anchor_x=bcx,
            card_box=(tb[0] - 25, tb[1], bb[2] + 35, max(bb[3], tb[3])),
            ref_y=center(tb)[1],
        ))

    # 2) “小编精选”等处的图标行
    for img in nodes:
        if img.cls != "Image" or img.desc != "icon" or not valid_box(img.bounds):
            continue
        ib = img.bounds
        iw, ih = ib[2] - ib[0], ib[3] - ib[1]
        if iw < 60 or ih < 60:
            continue
        icx, icy = center(ib)
        if not (top + 8 < icy < bottom - 8 and 20 < icx < w - 20):
            continue
        cands = []
        for t in text_nodes:
            tb = t.bounds
            tcx, tcy = center(tb)
            if tb[1] < ib[3] - 8 or tb[1] > ib[3] + 140:
                continue
            if not (ib[0] - 55 <= tcx <= ib[2] + 55):
                continue
            cands.append(((tb[1] - ib[3]) + abs(tcx - icx) * 0.25, t))
        if not cands:
            continue
        tn = min(cands, key=lambda x: x[0])[1]
        cards.append(Card(
            title=tn.text, launch=(int(icx), int(icy)), kind="icon",
            title_box=tn.bounds, span_x=(ib[0] - 15, ib[2] + 25),
            anchor_x=ib[2] - 0.35 * iw, card_box=ib, ref_y=center(tn.bounds)[1],
        ))

    # 3) 热门内容网格：Image content-desc 即游戏名，下方同名 TextView 是标题行
    for img in nodes:
        if img.cls != "Image" or not valid_box(img.bounds):
            continue
        desc = img.desc
        if not desc or desc in ("img", "icon") or not title_ok(desc):
            continue
        ib = img.bounds
        iw, ih = ib[2] - ib[0], ib[3] - ib[1]
        if iw < 120 or ih < 60:
            continue
        cands = []
        for t in text_nodes:
            if norm_title(t.text) != norm_title(desc):
                continue
            tb = t.bounds
            if tb[1] < ib[3] - 35 or tb[1] > ib[3] + 160:
                continue
            tcx, _ = center(tb)
            if not (ib[0] - 30 <= tcx <= ib[2] + 30):
                continue
            cands.append((tb[1] - ib[3], t))
        if not cands:
            continue
        tn = min(cands, key=lambda x: x[0])[1]
        tb = tn.bounds
        # 图片被顶部标签栏/底部裁掉太多时，尝试点可见标题，否则跳过（避免点到顶部 tab）
        vis_top, vis_bottom = max(ib[1], top), min(ib[3], bottom)
        vis_h = max(0, vis_bottom - vis_top)
        launch = None
        if ih >= 140 and vis_h >= max(160, ih * 0.55):
            cy = (vis_top + vis_bottom) // 2
            if top + 10 < cy < bottom - 10:
                launch = ((ib[0] + ib[2]) // 2, cy)
        if launch is None:
            tcx, tcy = center(tb)
            if tb[1] >= top + 5 and tb[3] <= bottom - 5 and tcy > top + 35:
                launch = (int(tcx), int(tcy))
        if launch is None:
            continue
        cards.append(Card(
            title=tn.text, launch=launch, kind="grid", title_box=tb,
            span_x=(ib[0] - 10, ib[2] + 10), card_box=ib, ref_y=center(tb)[1],
        ))

    # 同一卡片可能因节点重复出现，按标题+位置去重
    uniq = []
    seen = set()
    for c in cards:
        k = (c.kind, norm_title(c.title), c.title_box, c.launch)
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    screen.cards = uniq
    return uniq


def _load_badge_image(png):
    if not png:
        return None
    try:
        import io
        from PIL import Image
        return Image.open(io.BytesIO(png)).convert("RGB")
    except Exception:
        return None


def _badge_style_ok(img, line):
    """真实奖励徽标是深色胶囊上的浅黄文字；排除游戏图内白色 +1 等伪徽标。"""
    if img is None:
        return True
    x1, y1, x2, y2, _ = line
    left, top = max(0, int(x1)), max(0, int(y1))
    right, bottom = min(img.width, int(x2)), min(img.height, int(y2))
    if right <= left or bottom <= top:
        return True
    pixels = list(img.crop((left, top, right, bottom)).getdata())
    bright = [p for p in pixels if (p[0] + p[1] + p[2]) / 3.0 >= 150]
    if len(bright) < 6:
        return True
    n = float(len(bright))
    r = sum(p[0] for p in bright) / n
    g = sum(p[1] for p in bright) / n
    b = sum(p[2] for p in bright) / n
    return (r - b) >= 25 and (g - b) >= 15


def parse_reward_cards(screen, current_seconds):
    """结合 UI 卡片结构与 OCR 奖励徽标，返回 (cards, 新 carried_seconds)。"""
    w, h = screen.w, screen.h
    lines = screen.lines
    ui_cards = parse_ui_cards(screen)

    # OCR 徽标（排除 “任务完成 +N” 等浮层提示）
    badge_img = _load_badge_image(screen.png)
    toast_titles = [l for l in lines
                    if TOAST_TITLE_RE.search(l[4]) and not TOAST_SKIP_RE.search(l[4])]
    badges = []
    for l in lines:
        x1, y1, x2, y2, text = l
        m = REWARD_RE.search(text)
        if not m or "可得" in text or "可领取" in text:
            continue
        if TOAST_TITLE_RE.search(text) and not TOAST_SKIP_RE.search(text):
            continue
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        if cy < screen.top or cy > screen.bottom or not (15 < cx < w - 15):
            continue
        if (x2 - x1) > 520 or (y2 - y1) > 95:
            continue
        is_toast_badge = False
        for tl in toast_titles:
            tcx = (tl[0] + tl[2]) / 2.0
            if abs(cx - tcx) <= 180 and tl[3] - 20 <= cy <= tl[3] + 220:
                is_toast_badge = True
                break
        if is_toast_badge:
            continue
        reward = int(m.group(1))
        if not (1 <= reward <= 9999):
            continue
        if not _badge_style_ok(badge_img, l):
            continue
        try_sec = _near_try_seconds(l, lines)
        badges.append((l, reward, try_sec))

    # 分区秒数标记（UI 标题 + OCR 副标题）。UI 树会包含屏幕外的
    # DOM 节点（bounds 全 0），必须过滤，否则所有分区默认秒数会叠在 y=0 处。
    markers = []
    for n in screen.nodes:
        if n.text in SECTION_DEFAULT and valid_box(n.bounds):
            cy = center(n.bounds)[1]
            if not (0 < cy <= screen.bottom + 40):
                continue
            sec = SECTION_DEFAULT[n.text]
            for l in lines:
                m = SECTION_SECONDS_RE.search(l[4])
                if m and abs(center(l)[1] - cy) <= 90:
                    sec = int(m.group(1))
            if 5 <= sec <= 900:
                markers.append((cy, sec))
    for l in lines:
        cy = center(l)[1]
        if not (0 < cy <= screen.bottom + 40):
            continue
        t = l[4].strip()
        m = SECTION_SECONDS_RE.search(t)
        if m:
            sec = int(m.group(1))
            if 5 <= sec <= 900:
                markers.append((cy, sec))
        else:
            for name, sec in SECTION_DEFAULT.items():
                if name in t and len(t) <= 16:
                    markers.append((cy, sec))
                    break
    markers = sorted(set(markers))

    result = []
    used_cards = set()
    used_badges = set()
    if ui_cards and badges:
        pairs = []
        for bi, (bl, reward, try_sec) in enumerate(badges):
            for ci, card in enumerate(ui_cards):
                cost = _match_cost(bl, card, screen)
                if cost is not None:
                    pairs.append((cost, bi, ci))
        pairs.sort(key=lambda x: x[0])
        for cost, bi, ci in pairs:
            if bi in used_badges or ci in used_cards:
                continue
            used_badges.add(bi)
            used_cards.add(ci)
            bl, reward, try_sec = badges[bi]
            c = ui_cards[ci]
            result.append(Card(
                title=c.title, launch=c.launch, kind=c.kind, title_box=c.title_box,
                span_x=c.span_x, anchor_x=c.anchor_x, card_box=c.card_box,
                reward=reward, try_seconds=try_sec, ref_y=c.ref_y,
            ))
    # 徽标未匹配到 UI 卡片时用纯 OCR 兜底（或 UI dump 失败时全部兜底）
    for bi, (bl, reward, try_sec) in enumerate(badges):
        if bi in used_badges:
            continue
        c = _ocr_fallback_card(bl, reward, try_sec, screen)
        if c:
            result.append(c)

    # 关联分区秒数；持久化 carried seconds
    last = current_seconds
    for c in sorted(result, key=lambda c: (c.ref_y, c.launch[0])):
        for y, sec in markers:
            if y <= c.ref_y:
                last = sec
            else:
                break
        c.seconds = int(c.try_seconds or last or 120)
    new_current = current_seconds
    for y, sec in markers:
        if y <= screen.bottom:
            new_current = sec
    result.sort(key=lambda c: (c.ref_y, c.launch[0]))
    return result, new_current


def _near_try_seconds(line, lines):
    x1, y1, x2, y2, text = line
    m = TRY_SECONDS_RE.search(text)
    if m:
        return int(m.group(1))
    best, bestd = None, 1e9
    for o in lines:
        m = TRY_SECONDS_RE.search(o[4])
        if not m:
            continue
        ox1, oy1, ox2, oy2, _ = o
        vgap = max(0, max(y1, oy1) - min(y2, oy2))
        hgap = max(0, max(x1, ox1) - min(x2, ox2))
        if vgap > 30 or hgap > 350:
            continue
        d = vgap * 3 + hgap
        if d < bestd:
            bestd, best = d, int(m.group(1))
    return best


def _match_cost(b, card, screen):
    bx1, by1, bx2, by2, text = b
    bcx, bcy = (bx1 + bx2) / 2.0, (by1 + by2) / 2.0
    tx1, ty1, tx2, ty2 = card.title_box
    sx1, sx2 = card.span_x
    if card.kind in ("button", "icon"):
        if not (sx1 <= bcx <= sx2):
            return None
        if by2 > ty1 + 30 or bcy >= (ty1 + ty2) / 2.0:
            return None
        vgap = ty1 - by2
        if vgap < -25 or vgap > 200:
            return None
        return vgap * 2.0 + abs(bcx - card.anchor_x) * 0.3
    # grid: 徽标与标题同行、在右侧（或 OCR 把标题和徽标识别成一行）
    if not (sx1 - 20 <= bcx <= sx2 + 20):
        return None
    tcy = (ty1 + ty2) / 2.0
    vdiff = abs(bcy - tcy)
    if vdiff > max(35.0, (ty2 - ty1) * 0.8):
        return None
    if bx2 < tx2 - 5 or bx1 < tx1 - 50:
        return None
    pure = bool(re.fullmatch(r"\W*[+＋]\s*\d{1,4}\W*", text.strip()))
    if pure and bx1 < tx2 - 30:
        return None
    hgap = max(0.0, bx1 - tx2)
    if hgap > 340:
        return None
    hpen = hgap if pure else abs((bx1 + bx2) / 2.0 - (tx1 + tx2) / 2.0)
    return vdiff * 2.0 + hpen * 0.25


def _split_title_from_badge(text):
    pre = re.split(r"[®©⑥⑧⑨⑦⑤①-⑳✪]", text)[0].strip()
    if title_ok(pre):
        return pre
    m = REWARD_RE.search(pre)
    if m:
        pre2 = pre[:m.start()].strip()
        if title_ok(pre2):
            return pre2
    return None


def _find_play_button(lines, title_line):
    tx1, ty1, tx2, ty2, _ = title_line
    tcy = (ty1 + ty2) / 2.0
    best, bestd = None, 1e9
    for l in lines:
        if l[4].strip() != "去玩":
            continue
        lx1, ly1, lx2, ly2, _ = l
        lcy = (ly1 + ly2) / 2.0
        if abs(lcy - tcy) <= 90 and lx1 >= tx2 - 40 and lx1 - tx2 <= 420:
            d = abs(lcy - tcy) * 2 + max(0, lx1 - tx2) * 0.2
            if d < bestd:
                bestd, best = d, l
    return best


def _ocr_fallback_card(badge_line, reward, try_sec, screen):
    bx1, by1, bx2, by2, text = badge_line
    bcx, bcy = (bx1 + bx2) / 2.0, (by1 + by2) / 2.0
    title = _split_title_from_badge(text)
    if title:
        btn = _find_play_button(screen.lines, badge_line)
        if btn:
            launch = (int((btn[0] + btn[2]) / 2), int((btn[1] + btn[3]) / 2))
        else:
            launch = (int(bcx), int(bcy))
        return Card(title=title, launch=launch, kind="ocr",
                    title_box=badge_line[:4], reward=reward, try_seconds=try_sec, ref_y=bcy)
    cands = []
    for l in screen.lines:
        if l is badge_line or not title_ok(l[4].strip()):
            continue
        x1, y1, x2, y2, t = l
        if REWARD_RE.search(t):
            continue
        if TOAST_TITLE_RE.search(t) and not TOAST_SKIP_RE.search(t):
            continue
        cy = (y1 + y2) / 2.0
        # 网格：标题在徽标左侧同一行
        if abs(cy - bcy) <= 45 and x2 <= bx1 + 30 and bx1 - x2 <= 330 and x1 < bx1:
            cost = abs(cy - bcy) * 2 + (bx1 - x2) * 0.2
            cands.append((cost, "grid", l, None))
            continue
        # 图标/大卡：标题在徽标下方
        if cy <= bcy or not (-10 <= y1 - by2 <= 200):
            continue
        btn = _find_play_button(screen.lines, l)
        if btn:
            anchor = (btn[0] + btn[2]) / 2.0
        else:
            anchor = (x1 + x2) / 2.0
        if abs(anchor - bcx) > 320:
            continue
        cost = (y1 - by2) * 2 + abs(anchor - bcx) * 0.2
        cands.append((cost, "below", l, btn))
    if not cands:
        return None
    _, mode, tl, btn = min(cands, key=lambda x: x[0])
    tx1, ty1, tx2, ty2, ttext = tl
    title = ttext.strip()
    title_box = tl[:4]
    if mode == "grid":
        launch = (int((tx1 + tx2) / 2), int((ty1 + ty2) / 2))
        ref_y = (ty1 + ty2) / 2.0
    else:
        if btn:
            launch = (int((btn[0] + btn[2]) / 2), int((btn[1] + btn[3]) / 2))
        else:
            launch = (int(bcx), int(bcy))
        ref_y = (ty1 + ty2) / 2.0
    return Card(title=title, launch=launch, kind="ocr", title_box=title_box,
                reward=reward, try_seconds=try_sec, ref_y=ref_y)


def is_zone_screen(screen):
    if screen.nodes:
        play_nodes = 0
        for n in screen.nodes:
            if not valid_box(n.bounds):
                continue
            t = n.text.strip()
            if t in SECTION_NAMES or t in ("最近在玩", "游戏分类", "新游榜", "热门榜"):
                return True
            if t == "去玩":
                play_nodes += 1
        if play_nodes >= 2 or len(parse_ui_cards(screen)) >= 2:
            return True
    lo = max(0, screen.top - 30)
    hi = screen.bottom + 10
    play_count = 0
    badges = 0
    for l in screen.lines:
        cy = center(l)[1]
        if not (lo <= cy <= hi):
            continue
        t = l[4].strip()
        if t in SECTION_NAMES or any(s in t for s in SECTION_NAMES) or t in ("最近在玩", "游戏分类", "新游榜", "热门榜"):
            return True
        if t == "去玩":
            play_count += 1
        if REWARD_RE.fullmatch(t):
            badges += 1
    return play_count >= 2 or badges >= 1


def screen_signature(screen):
    return tuple(l[4] for l in screen.lines if l[1] > screen.h * 0.07)


def signature_same(a, b):
    """判断连续两屏是否几乎相同（容忍顶部计时/网速等少量 OCR 噪声）。"""
    if a == b:
        return True
    if not a or not b:
        return False
    sa, sb = set(a), set(b)
    common = len(sa & sb)
    return common >= max(5, int(min(len(sa), len(sb)) * 0.8))


# ------------------------------ 状态记录 ------------------------------

def norm_title(t):
    return re.sub(r"[\s·:：,，.。!！?？\"'“”‘’（）()【】\[\]…—\-•·|/]", "", str(t or ""))


def _edit_distance(a, b):
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def titles_match(a, b):
    """标题模糊匹配：容忍 OCR 少量错字，但不把“斗地主/手心斗地主”这类不同游戏合并。"""
    na, nb = norm_title(a), norm_title(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    max_len = max(len(na), len(nb))
    if max_len <= 3:
        return False
    return _edit_distance(na, nb) / max_len <= 0.3


def same_card(a, b):
    return a.seconds == b.seconds and titles_match(a.title, b.title)


def card_key(card):
    return f"{norm_title(card.title)}@{card.seconds}"


def card_seen(retries, card):
    if card_key(card) in retries:
        return True
    for k in retries:
        title, sep, sec = k.rpartition("@")
        if sep and sec == str(card.seconds) and titles_match(title, card.title):
            return True
    return False


def mark_retry(retries, card):
    """记录该卡已重试过；返回 True 表示这是第一次重试。"""
    if card_seen(retries, card):
        return False
    retries.add(card_key(card))
    return True


def load_state():
    today = time.strftime("%Y-%m-%d")
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        raw = {}
    st = {"date": today, "games": {}}
    if not isinstance(raw, dict) or raw.get("date") != today:
        log(f"新的一天，清空领取记录（{STATE_FILE}）")
        return st
    games = raw.get("games", {})
    if not isinstance(games, dict):
        games = {}
    for k, v in games.items():
        if not isinstance(v, dict):
            continue
        title = str(v.get("title") or k)
        sec = v.get("seconds")
        if sec is None:
            continue
        try:
            sec = int(sec)
        except (TypeError, ValueError):
            continue
        key = k if "@" in k else f"{norm_title(title)}@{sec}"
        old = st["games"].get(key)
        if old is None or (v.get("status") == "rewarded" and old.get("status") != "rewarded"):
            st["games"][key] = {**v, "title": title, "seconds": sec}
    log(f"读取领取记录：{len(st['games'])} 条")
    return st


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def is_done(st, title, seconds):
    for v in st["games"].values():
        if v.get("status") not in DONE_STATUSES:
            continue
        if int(v.get("seconds", -1)) == int(seconds) and titles_match(title, v.get("title", "")):
            return True
    return False


def record_card(st, card, status, reward=0):
    key = card_key(card)
    st["games"][key] = {
        "title": card.title, "status": status, "reward": reward,
        "seconds": card.seconds, "time": time.strftime("%H:%M:%S"),
    }
    save_state(st)


# ------------------------------ 恢复/导航 ------------------------------

def recover_env(max_tries=6):
    """退出广告拉起的 App / 从桌面拉起美团，直到美团回到前台。"""
    for i in range(max_tries):
        pkg, act = focus()
        if pkg == PKG:
            return True
        if not pkg:
            time.sleep(0.6)
            continue
        if "permission" in pkg.lower() or "packageinstaller" in pkg.lower():
            back()
            time.sleep(0.6)
            continue
        if SYSTEM_PKG_RE.search(pkg):
            log(f"  当前在桌面/系统界面（{pkg}），拉起美团")
            sh("monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1")
            for _ in range(16):
                time.sleep(0.5)
                if focus()[0] == PKG:
                    return True
            continue
        AD_APPS.add(pkg)
        log(f"  广告打开了外部 App：{pkg}（{act}），退出它")
        back()
        time.sleep(0.7)
        if focus()[0] == pkg:
            back()
            time.sleep(0.5)
            if focus()[0] == pkg:
                log(f"  返回无效，强制停止 {pkg}")
                sh("am", "force-stop", pkg)
                time.sleep(0.6)
    return focus()[0] == PKG


def close_popup(screen):
    """关闭首页安全弹窗（忽略定位引导弹窗，避免跳到系统定位设置）。"""
    nodes, w, h = screen.nodes, screen.w, screen.h
    if any("开启定位服务" in (n.text + n.desc) and valid_box(n.bounds) for n in nodes):
        return False
    for n in nodes:
        if not n.clickable or not valid_box(n.bounds):
            continue
        label = (n.text or n.desc).strip()
        if SAFE_CLOSE_RE.fullmatch(label) or (
                n.desc == "关闭" and center(n.bounds)[1] < h * 0.5):
            tap(*center(n.bounds))
            log(f"  关闭弹窗“{label or n.desc}”")
            return True
    return False


def force_stop_launch_app():
    log("完全重启美团 App")
    sh("am", "force-stop", PKG)
    time.sleep(0.8)
    sh("monkey", "-p", PKG, "-c", "android.intent.category.LAUNCHER", "1")
    for _ in range(20):
        time.sleep(0.5)
        if focus()[0] == PKG:
            break
    time.sleep(2.0)
    log(f"  美团已启动：{focus()}")


_LAST_ZONE_SCREEN = None


def _remember_zone_screen(screen):
    global _LAST_ZONE_SCREEN
    if screen and screen.w and screen.ocr_ok and screen.nodes:
        _LAST_ZONE_SCREEN = (time.time(), screen)
    return screen


def take_recent_zone_screen(max_age=2.0):
    """取刚刚 ensure_game_zone() 已验证过的游戏区画面，避免原地重复截图+OCR。"""
    global _LAST_ZONE_SCREEN
    if not _LAST_ZONE_SCREEN:
        return None
    ts, screen = _LAST_ZONE_SCREEN
    if time.time() - ts > max_age:
        return None
    _LAST_ZONE_SCREEN = None
    return screen


def ensure_game_zone(refresh=False):
    """确保在“视频 → 游戏”区；不滚动页面，保留当前位置。"""
    if refresh:
        force_stop_launch_app()
    log("确认游戏区页面")
    unknown = 0
    fast_mode = False  # 点底部“视频”后用 OCR 快速识别视频流顶部的“游戏”标签
    game_tab_taps = 0  # 已点“游戏”标签次数，防止当前就在已选中的“游戏”标签页时死循环
    zone_scroll_tried = False
    for i in range(16):
        pkg, act = focus()
        if pkg != PKG:
            recover_env()
            time.sleep(0.4)
            continue
        if is_ad_activity(act):
            close_ad()
            continue
        screen = capture_screen(with_ui=not fast_mode)
        if not screen.w:
            log("  截图失败，重试")
            time.sleep(0.8)
            continue
        if is_zone_screen(screen):
            log(f"  已在游戏区（第 {i + 1} 次检查）")
            _remember_zone_screen(screen)
            return True
        if close_popup(screen):
            time.sleep(0.8)
            unknown = 0
            continue
        # 顶部标签“游戏”
        game_pt = None
        for n in screen.nodes:
            if n.text == "游戏" and valid_box(n.bounds):
                cx, cy = center(n.bounds)
                if cy < screen.h * 0.14 and 0.15 * screen.w < cx < 0.85 * screen.w:
                    game_pt = (cx, cy)
                    break
        if not game_pt:
            # 顶部标签栏；OCR 可能把相邻标签合并成“听小说游戏/短剧推荐”
            tab_chars = set("听小说游戏短剧推荐畅听搜索三Q>〉")
            for l in screen.lines:
                t = l[4].strip()
                cx, cy = center(l)
                compact = re.sub(r"\s+", "", t)
                if not (screen.h * 0.035 < cy < screen.h * 0.095):
                    continue
                if compact in ("游戏", "游戏>", "游戏〉"):
                    if 0.15 * screen.w < cx < 0.85 * screen.w:
                        game_pt = (cx, cy)
                        break
                elif ("游戏" in compact and len(compact) <= 12
                      and all(ch in tab_chars for ch in compact)):
                    # 合并标签无法精确定位“游戏”两字，用该设备实测的标签位置兜底
                    game_pt = (screen.w * 0.44, screen.h * 0.062)
                    break
        if game_pt:
            if game_tab_taps == 0:
                tap(*game_pt)
                log("  点顶部“游戏”标签")
                game_tab_taps += 1
                unknown = 0
                fast_mode = False
                time.sleep(1.5)
                continue
            if not zone_scroll_tried:
                # 已点过一次仍未识别到游戏区：可能本来就在“游戏”标签页，只是页面向下滚到了
                # 不包含分区标题/奖励卡的区域（再点标签无效果），滑回顶部即可重新识别。
                zone_scroll_tried = True
                log("  点击“游戏”标签后页面未变化，滑回顶部查找游戏区")
                scroll_to_top()
                unknown = 0
                fast_mode = False
                continue
        # 底部导航“视频”
        vid_pt = None
        for n in screen.nodes:
            if n.desc == "视频" and valid_box(n.bounds):
                cx, cy = center(n.bounds)
                if cy > screen.h * 0.82:
                    vid_pt = (cx, cy)
                    break
        if not vid_pt:
            for l in screen.lines:
                if "视频" in l[4]:
                    cx, cy = center(l)
                    if cy > screen.h * 0.82 and screen.w * 0.1 < cx < screen.w * 0.6:
                        vid_pt = (cx, cy)
                        break
        if vid_pt:
            tap(*vid_pt)
            log("  点底部“视频”")
            unknown = 0
            fast_mode = True
            time.sleep(1.8)
            continue
        # 视频流推荐页 UI dump 失败且 OCR 没识别到“游戏”时，若顶部标签行有“推荐/短剧/小说”，点固定标签位置
        top_texts = []
        for l in screen.lines:
            t = l[4].strip()
            if screen.h * 0.035 < center(l)[1] < screen.h * 0.095:
                top_texts.append(t)
        if any(t in ("推荐", "短剧", "小说") or
               (len(t) <= 12 and any(k in t for k in ("推荐", "短剧", "小说"))
                and "游戏中心" not in t)
               for t in top_texts):
            if game_tab_taps == 0:
                pt = (int(screen.w * 0.44), int(screen.h * 0.062))
                tap(*pt)
                log("  点顶部“游戏”标签（固定位置兜底）")
                game_tab_taps += 1
                unknown = 0
                fast_mode = False
                time.sleep(1.8)
                continue
            if not zone_scroll_tried:
                zone_scroll_tried = True
                log("  点击“游戏”标签后页面未变化，滑回顶部查找游戏区")
                scroll_to_top()
                unknown = 0
                fast_mode = False
                continue
        if fast_mode:
            # OCR 没找到导航控件，退回完整截图+UI dump 再判断
            fast_mode = False
            continue
        # 可能仍在启动/加载页，先等几次再返回，避免把美团退回桌面
        unknown += 1
        if unknown <= 3:
            log("  页面未识别，等待加载")
            time.sleep(1.5)
            continue
        log("  当前页面不认识，返回上一层")
        back()
        time.sleep(0.8)
        unknown = 0
    log("  未能进入游戏区")
    return False


def click_ad_leave(nodes=None):
    """若存在广告“确认要离开吗？”弹窗，点“放弃奖励离开”。"""
    if nodes is None:
        nodes = parse_nodes(dump_ui())
    for n in nodes:
        if not valid_box(n.bounds):
            continue
        label = (n.text + " " + n.desc).strip()
        if AD_LEAVE_RE.search(label):
            tap(*center(n.bounds))
            log("  广告确认离开，点“放弃奖励离开”")
            time.sleep(0.8)
            return True
    return False


def find_close_x_icon(png_data, w, h):
    """在广告画面右上角查找独立绘制的“×”关闭图标（无 UI 节点/OCR 文本时兜底）。"""
    if not png_data or not w or not h:
        return None
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    try:
        img = cv2.imdecode(np.frombuffer(png_data, np.uint8), cv2.IMREAD_GRAYSCALE)
    except Exception:
        return None
    if img is None:
        return None
    ih, iw = img.shape[:2]
    if iw < 100 or ih < 100:
        return None
    x0 = int(iw * 0.76)
    y0 = max(0, int(ih * 0.025))
    y1 = min(ih, int(ih * 0.22))
    roi = img[y0:y1, x0:iw]
    if roi.size == 0:
        return None
    min_side = min(iw, ih)
    min_px = max(12, int(min_side * 0.018))
    max_px = max(min_px + 4, int(min_side * 0.075))
    candidates = []
    masks = (
        ("bright", (roi >= 160).astype(np.uint8) * 255),
        ("dark", (roi <= 90).astype(np.uint8) * 255),
    )
    for mode, mask in masks:
        try:
            n, labels, stats, _ = cv2.connectedComponentsWithStats(mask, 8)
        except Exception:
            continue
        for i in range(1, n):
            x, y, bw, bh, area = stats[i]
            acx = x0 + x + bw / 2.0
            acy = y0 + y + bh / 2.0
            if acx < iw * 0.78:
                continue
            if bw < min_px or bh < min_px or bw > max_px or bh > max_px:
                continue
            if not (0.65 <= bw / float(bh) <= 1.5):
                continue
            fill = area / float(bw * bh)
            if not (0.05 <= fill <= 0.45):
                continue
            comp = labels[y:y + bh, x:x + bw] == i
            ys, xs = np.nonzero(comp)
            if not len(xs):
                continue
            xn = xs / float(max(1, bw - 1))
            yn = ys / float(max(1, bh - 1))
            on1 = np.abs(xn - yn) <= 0.20
            on2 = np.abs(xn + yn - 1) <= 0.20
            diag_frac = float((on1 | on2).mean())
            # 必须是两条交叉对角线组成的细线“×”，排除方块/实心图形/普通文字。
            if diag_frac < 0.85:
                continue
            if min(int(on1.sum()), int(on2.sum())) < area * 0.30:
                continue
            if not ((np.abs(xn - 0.5) <= 0.18) & (np.abs(yn - 0.5) <= 0.18)).any():
                continue
            quads = [
                ((xn < 0.38) & (yn < 0.38)).any(),
                ((xn > 0.62) & (yn < 0.38)).any(),
                ((xn < 0.38) & (yn > 0.62)).any(),
                ((xn > 0.62) & (yn > 0.62)).any(),
            ]
            if not all(quads):
                continue
            score = diag_frac * 100 + min(int(on1.sum()), int(on2.sum())) / float(area) * 50
            score -= abs(acx / iw - 0.91) * 10 + abs(acy / ih - 0.07) * 10
            candidates.append((score, acx, acy))
    if not candidates:
        return None
    candidates.sort(key=lambda t: t[0], reverse=True)
    _, cx, cy = candidates[0]
    return int(round(cx)), int(round(cy))


def close_ad():
    """关闭广告或广告离开确认弹窗。"""
    w, h = screen_size()
    xml = dump_ui()
    nodes = parse_nodes(xml)
    valid = [n for n in nodes if valid_box(n.bounds)]
    if valid:
        # 广告可能横屏，以 UI 树实际坐标范围为准，不能用竖屏的 wm size 取 max
        w = max(n.bounds[2] for n in valid)
        h = max(n.bounds[3] for n in valid)
    if click_ad_leave(nodes):
        return True
    for n in nodes:
        if not valid_box(n.bounds):
            continue
        label = (n.text or n.desc).strip()
        if label and AD_CLOSE_RE.fullmatch(label) and (n.clickable or n.desc == "关闭"):
            if label == "关闭悬浮窗":
                continue
            tap(*center(n.bounds))
            log(f"  关闭广告按钮“{label}”")
            time.sleep(0.9)
            return True
    best = None
    for n in nodes:
        if not n.clickable or not valid_box(n.bounds):
            continue
        cx, cy = center(n.bounds)
        if not (cx > w * 0.78 and cy < h * 0.34):
            continue
        area = (n.bounds[2] - n.bounds[0]) * (n.bounds[3] - n.bounds[1])
        if area <= 0 or area > w * h * 0.05:
            continue
        label = (n.text or n.desc).strip()
        if re.search(r"打开|确认|领取|下载|安装|同意|允许|开启|去开启", label):
            continue
        if best is None or area < best[0]:
            best = (area, cx, cy)
    if best:
        tap(best[1], best[2])
        log(f"  点广告右上角关闭按钮 ({int(best[1])},{int(best[2])})")
        time.sleep(0.9)
        return True
    sw, sh, lines, png = _shot_ocr_cap(False)
    if sw and sh:
        w, h = sw, sh
    for l in lines or []:
        t = l[4].strip()
        if AD_LEAVE_RE.search(t) or AD_CLOSE_RE.fullmatch(t) or "跳过" in t:
            tap(*center(l))
            log(f"  点广告关闭（OCR）“{t}”")
            time.sleep(0.9)
            return True
    for l in lines or []:
        t = l[4].strip()
        if t not in ("×", "✕", "✖", "╳", "✗", "X", "x"):
            continue
        cx, cy = center(l)
        if cx > w * 0.78 and cy < h * 0.30:
            tap(int(cx), int(cy))
            log(f"  点广告右上角关闭符号“{t}”")
            time.sleep(0.9)
            return True
    pt = find_close_x_icon(png, w, h)
    if pt:
        tap(*pt)
        log(f"  点广告右上角关闭图标 ({pt[0]},{pt[1]})")
        time.sleep(0.9)
        return True
    log("  找不到广告关闭按钮，返回")
    back()
    time.sleep(0.9)
    return False


def _node_label(n):
    return (n.text + " " + n.desc).strip()


def has_update_restart_dialog(nodes):
    blob = "\n".join(_node_label(n) for n in nodes if valid_box(n.bounds) and _node_label(n))
    return bool(UPDATE_RESTART_RE.search(blob))


def find_update_restart_button(nodes):
    best = None
    for n in nodes:
        if not n.clickable or not valid_box(n.bounds):
            continue
        label = next((x for x in (n.text.strip(), n.desc.strip())
                      if x and UPDATE_RESTART_CONFIRM_RE.match(x)), None)
        if not label:
            continue
        if UPDATE_RESTART_EXCLUDE_RE.search(label):
            continue
        priority = 2 if re.search(r"重启|重新启动|立即更新|更新并", label) else 1
        if best is None or priority > best[0]:
            best = (priority, n, label)
    return (best[1], best[2]) if best else (None, "")


def find_update_restart_action(nodes=None, with_ocr=True):
    """查找“需要重启游戏才能更新”提示的确认按钮，返回 ((x, y), 标签) 或 None。"""
    if nodes is None:
        nodes = parse_nodes(dump_ui())
    if has_update_restart_dialog(nodes):
        btn, label = find_update_restart_button(nodes)
        if btn is not None:
            return center(btn.bounds), label
    if not with_ocr:
        return None
    w, h, lines = _shot_and_ocr(False)
    if not lines:
        return None
    blob = "\n".join(l[4] for l in lines)
    if not UPDATE_RESTART_RE.search(blob):
        return None
    best = None
    for l in lines:
        label = l[4].strip()
        if not label or not UPDATE_RESTART_CONFIRM_RE.match(label):
            continue
        if UPDATE_RESTART_EXCLUDE_RE.search(label):
            continue
        priority = 2 if re.search(r"重启|重新启动|立即更新|更新并", label) else 1
        if best is None or priority > best[0]:
            best = (priority, center(l), label)
    if best:
        return best[1], best[2] + "（OCR）"
    return None


def tap_update_restart(action):
    (x, y), label = action
    tap(x, y)
    log(f"  游戏提示需重启更新，点“{label}”")
    time.sleep(0.8)


def confirm_update_restart():
    """若出现“需要重启游戏才能更新”提示，点确认重启。返回是否点击。"""
    action = find_update_restart_action()
    if not action:
        return False
    tap_update_restart(action)
    return True


def wait_game_restart(timeout=12):
    """确认重启更新后，等游戏重启（保持游戏前台）后立即返回以便退出。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(0.5)
        pkg, act = focus()
        if pkg != PKG:
            recover_env()
            continue
        if is_ad_activity(act):
            close_ad()
            continue
        if is_game_activity(act):
            time.sleep(0.4)
            return True
    return False


def handle_game_dialog():
    """游戏内只点明确的“取消/关闭/跳过/我知道了”等安全按钮，不点确认/确定/好的。

    若发现“需要重启游戏才能更新”提示，返回其确认按钮 ((x, y), 标签)，保留到时间等够后再点。
    """
    xml = dump_ui()
    nodes = parse_nodes(xml)
    if has_update_restart_dialog(nodes):
        btn, label = find_update_restart_button(nodes)
        if btn is not None:
            return center(btn.bounds), label
        return None
    for n in nodes:
        if not valid_box(n.bounds):
            continue
        label = (n.text or n.desc).strip()
        if n.clickable and label and SAFE_CLOSE_RE.fullmatch(label):
            tap(*center(n.bounds))
            log(f"  游戏内弹窗，点“{label}”")
            time.sleep(0.5)
            return True
    return None


def scroll_to_top():
    w, h = screen_size()
    log("回到游戏区顶部")
    for _ in range(10):
        swipe(w // 2, int(h * 0.24), w // 2, int(h * 0.82), 120)
        time.sleep(0.25)
    time.sleep(0.8)


def scroll_next(screen):
    log("向下滑动一屏")
    swipe(screen.w // 2, int(screen.h * 0.78), screen.w // 2, int(screen.h * 0.32), 400)


# ------------------------------ 玩一个游戏 ------------------------------

def exit_game():
    """只在确认仍在游戏 Activity 时快速双击返回；广告/外部 App 单独处理。"""
    for _ in range(8):
        pkg, act = focus()
        if pkg == PKG and not is_game_activity(act) and not is_ad_activity(act):
            log(f"  已退出游戏，前台：{act}")
            return True
        if pkg != PKG:
            log(f"  退出时前台为 {pkg}/{act}，恢复美团")
            recover_env()
            time.sleep(0.3)
            continue
        if is_ad_activity(act):
            close_ad()
            continue
        if is_game_activity(act):
            double_back()
            time.sleep(0.75)
            pkg2, act2 = focus()
            if pkg2 == PKG and is_game_activity(act2):
                time.sleep(0.45)
                pkg2, act2 = focus()
                if pkg2 == PKG and is_game_activity(act2):
                    if confirm_update_restart():
                        wait_game_restart()
                    elif not click_ad_leave():
                        dismiss_fail_result_dialog()
            continue
        log(f"  已离开游戏页面：{act}")
        return True
    pkg, act = focus()
    if pkg == PKG and is_game_activity(act):
        log("  多次返回仍未退出游戏，强制停止美团")
        sh("am", "force-stop", PKG)
        time.sleep(0.8)
        return False
    return pkg == PKG


def dismiss_fail_result_dialog(nodes=None):
    """关闭游戏内“广告任务未完成/无法获得奖励”结果弹窗，避免返回键无法退出。"""
    if nodes is None:
        nodes = parse_nodes(dump_ui())
    labels = [_node_label(n) for n in nodes
              if valid_box(n.bounds) and _node_label(n)]
    if not any(FAIL_TOAST_RE.search(t) for t in labels):
        return False
    for n in nodes:
        if not n.clickable or not valid_box(n.bounds):
            continue
        label = (n.text or n.desc).strip()
        if label in ("确认", "确定", "知道了", "好的", "关闭"):
            tap(*center(n.bounds))
            log(f"  游戏内未完成提示，点“{label}”")
            time.sleep(0.6)
            return True
    return False


def parse_toast_lines(lines, w, h):
    titles = []
    for l in lines:
        t = l[4]
        if not TOAST_TITLE_RE.search(t) or TOAST_SKIP_RE.search(t):
            continue
        cx, cy = center(l)
        if abs(cx - w / 2.0) <= w * 0.32 and h * 0.18 <= cy <= h * 0.82:
            titles.append(l)
    if titles:
        t = min(titles, key=lambda l: abs(center(l)[1] - h * 0.47))
        tx1, ty1, tx2, ty2, _ = t
        tcx, tcy = center(t)
        best, bestd = None, 1e9
        for l in lines:
            m = REWARD_RE.search(l[4])
            if not m or "可得" in l[4] or "可领取" in l[4]:
                continue
            cx, cy = center(l)
            if abs(cx - tcx) <= 280 and ty1 - 40 <= cy <= ty2 + 190:
                d = abs(cx - tcx) + abs(cy - (ty2 + 30)) * 0.6
                if d < bestd:
                    bestd, best = d, int(m.group(1))
        return ("reward", best)
    mid_lines = []
    for l in lines:
        cx, cy = center(l)
        if abs(cx - w / 2.0) <= w * 0.30 and h * 0.38 <= cy <= h * 0.62:
            mid_lines.append(l)
    for l in mid_lines:
        if ALREADY_RE.search(l[4]):
            log(f"  看到提示：{l[4]}")
            return ("already", 0)
    for l in mid_lines:
        if FAIL_TOAST_RE.search(l[4]):
            log(f"  看到提示：{l[4]}")
            return ("not_credited", 0)
    return None


def read_reward_toast():
    """退出游戏后立即抓 2 张图再 OCR，尽量不错过短暂的“任务完成 +N”提示。"""
    shots = []
    t0 = time.time()
    for i, delay in enumerate((0.0, 0.6)):
        wait = delay - (time.time() - t0)
        if wait > 0:
            time.sleep(wait)
        cap = capture_png()
        if cap:
            shots.append(cap)
    for data, w, h in shots:
        try:
            lines = app_ocr.recognize(data, w, h, False)
        except Exception as e:
            log(f"  toast OCR 失败：{e}")
            continue
        res = parse_toast_lines(lines, w, h)
        if res:
            log(f"  退出提示：{res}")
            return res
    log("  未捕获退出奖励提示")
    return None


def play_game(card):
    """启动、等待、退出并返回 (状态, 奖励)。状态：reward/already/not_credited/none/not_started。"""
    need = card.seconds + 3
    log(f"▶ 启动「{card.title}」：要求 {card.seconds} 秒，+{card.reward} 币，等待 {need} 秒")
    tap(*card.launch)
    t0 = time.time()
    entered = False
    while time.time() - t0 < 20:
        time.sleep(0.4)
        pkg, act = focus()
        if pkg != PKG:
            recover_env()
            continue
        if is_ad_activity(act):
            close_ad()
            continue
        if is_game_activity(act):
            entered = True
            break
    if not entered:
        log("  20 秒内未进入游戏页面，标记未启动")
        pkg, act = focus()
        if pkg != PKG:
            recover_env()
        elif pkg == PKG and (is_game_activity(act) or is_ad_activity(act)):
            exit_game()
        return ("not_started", None)
    log(f"  已进入游戏页面（{act}），开始累计游戏内时间")
    valid = 0.0
    elapsed = 0.0
    last = time.time()
    next_ui = time.time() + 3.0
    ads = 0
    end_check_at = max(0.0, need - 16.0)
    update_checked = False
    update_action = None
    wall_limit = time.time() + need + 300
    while elapsed < need and time.time() < wall_limit:
        now = time.time()
        dt = now - last
        last = now
        pkg, act = focus()
        if pkg == PKG and is_game_activity(act):
            valid += dt
            elapsed += dt
            if not update_checked and elapsed >= end_check_at:
                # 在临近结束、仍处于游戏停留时间内检查“重启更新”提示，不额外拖长总耗时
                update_checked = True
                update_action = find_update_restart_action(with_ocr=True)
                consumed = time.time() - last
                if consumed > 0:
                    valid += consumed
                    elapsed += consumed
                    last = time.time()
            if elapsed >= need:
                break
            if time.time() >= next_ui:
                if update_action is None:
                    dialog_res = handle_game_dialog()
                    if isinstance(dialog_res, tuple):
                        update_action = dialog_res
                        update_checked = True
                next_ui = time.time() + 12.0
            time.sleep(min(1.0, max(0.2, need - elapsed)))
            continue
        if pkg != PKG:
            log(f"  游戏期间跳出美团：{pkg}/{act}，退出该 App")
            recover_env()
            last = time.time()
            continue
        if is_ad_activity(act):
            # 广告仍属于本次游戏停留过程，计入停留时间；时间足够就立即准备退出，不再追着关广告
            elapsed += dt
            if elapsed >= need:
                log("  停留时间已足够（含广告），立即退出游戏")
                break
            ads += 1
            log(f"  发现广告页面 {act}（第 {ads} 次）")
            near_end = elapsed >= need - 2.5
            close_ad()
            # 关广告耗时也属于本次游戏停留时间；临近结束时点完“放弃奖励离开”就立刻退出
            consumed = time.time() - last
            if consumed > 0:
                elapsed += consumed
                last = time.time()
            if near_end:
                log("  时间即将足够，处理完广告后立即退出游戏")
                break
            continue
        log(f"  已离开游戏页面：{act}")
        break
    if elapsed < need:
        log(f"  游戏内停留时间 {elapsed:.0f}/{need} 秒（有效游戏时间 {valid:.0f} 秒），结束等待")
    if update_action and elapsed < need:
        pkg0, act0 = focus()
        if pkg0 == PKG and is_game_activity(act0):
            wait = need - elapsed
            log(f"  等待剩余 {wait:.0f} 秒后确认重启更新")
            time.sleep(max(0.0, wait))
            elapsed = need
    if elapsed >= need and update_action:
        tap_update_restart(update_action)
        wait_game_restart()
    pkg, act = focus()
    if pkg != PKG:
        recover_env()
        pkg, act = focus()
    if pkg == PKG and (is_game_activity(act) or is_ad_activity(act)):
        exit_game()
    toast = read_reward_toast()
    if not ensure_game_zone():
        log("  退出后未能回到游戏区")
    if toast:
        return toast
    return ("none", None)


# ------------------------------ 扫描页面 ------------------------------

class ZoneScanner:
    def __init__(self):
        self.current_seconds = None

    def reset(self):
        self.current_seconds = None


def find_next_card(scanner, done, max_steps=30, miss_limit=5):
    """从当前位置向下扫描，返回第一张本轮未处理过的奖励卡；连续 5 次无奖励卡则返回 None。

    done 是本轮内存中已处理完的卡（不读取 JSON 历史记录）。
    """
    misses = 0
    prev_sig = None
    same_confirmed = False
    pending = take_recent_zone_screen(2.0)
    for step in range(max_steps):
        if pending is not None:
            screen, pending = pending, None
        else:
            screen = grab_screen()
        if screen is None:
            log("  截图/OCR 失败，停止扫描")
            return None
        if not is_zone_screen(screen):
            if step > 0:
                # 向下扫描后滑入底部游戏库/推荐流等非奖励区，说明奖励区已扫完；
                # 不要在这里调用 ensure_game_zone（会滑回顶部并反复重扫）。
                log("  已滑出可识别游戏区，停止扫描")
                return None
            log("  当前不在游戏区，尝试回到游戏区")
            if not ensure_game_zone():
                return None
            pending = take_recent_zone_screen(2.0)
            continue
        cards, scanner.current_seconds = parse_reward_cards(screen, scanner.current_seconds)
        eligible = []
        for c in cards:
            if card_seen(done, c):
                log(f"    跳过本轮已处理：{c.title} @{c.seconds}秒")
            else:
                eligible.append(c)
        log(f"  第 {step + 1} 屏：奖励卡 {len(cards)} 个，未领 {len(eligible)} 个")
        if eligible:
            c = eligible[0]
            log(f"    选中「{c.title}」：{c.seconds} 秒 +{c.reward} 币，起点 {c.launch}")
            return c
        sig = screen_signature(screen)
        if signature_same(sig, prev_sig):
            if same_confirmed:
                log("  页面已经到底")
                return None
            # 再滑一次确认，避免网络慢/懒加载/滚动未完成导致误判到底
            same_confirmed = True
            scroll_next(screen)
            time.sleep(1.0)
            continue
        same_confirmed = False
        prev_sig = sig
        # 有徽标但都已处理的屏幕不算“空白滑动”，避免重跑时停在顶部已领区域
        if cards:
            misses = 0
        else:
            misses += 1
        if miss_limit is not None and misses > miss_limit:
            log(f"  连续滑动 {miss_limit} 次没有找到可赚美团币的游戏，停止")
            return None
        scroll_next(screen)
        time.sleep(1.0)
    log("  扫描步数达到上限")
    return None


def scan_all_cards(scanner):
    """--dry-run：回到顶部并扫描整页，返回去重后的所有奖励卡。"""
    scroll_to_top()
    found = []
    misses = 0
    prev_sig = None
    same_confirmed = False
    for step in range(30):
        screen = grab_screen()
        if screen is None:
            break
        if not is_zone_screen(screen):
            if step > 0:
                log("  已滑出可识别游戏区，停止扫描")
                break
            if not ensure_game_zone():
                break
            continue
        cards, scanner.current_seconds = parse_reward_cards(screen, scanner.current_seconds)
        new_count = 0
        for c in cards:
            if not any(same_card(c, f) for f in found):
                found.append(c)
                new_count += 1
        log(f"  第 {step + 1} 屏：本屏奖励卡 {len(cards)} 个，新增 {new_count} 个，累计 {len(found)} 个")
        if new_count == 0:
            misses += 1
        else:
            misses = 0
        if misses > 5:
            log("  连续滑动 5 次没有发现新的奖励游戏，停止")
            break
        sig = screen_signature(screen)
        if signature_same(sig, prev_sig):
            if same_confirmed:
                log("  页面已经到底")
                break
            same_confirmed = True
            scroll_next(screen)
            time.sleep(1.0)
            continue
        same_confirmed = False
        prev_sig = sig
        scroll_next(screen)
        time.sleep(1.0)
    return found


# ------------------------------ 主流程 ------------------------------

def main():
    ap = argparse.ArgumentParser(description="美团游戏区自动玩赚美团币")
    ap.add_argument("--refresh", action="store_true", help="运行前完全重启美团 App")
    ap.add_argument("--dry-run", action="store_true", help="只列出奖励游戏，不启动")
    ap.add_argument("--max-games", type=int, default=100, help="本次最多处理几个游戏")
    args = ap.parse_args()

    ensure_ocr_interpreter()
    backend = app_ocr.backend_name()
    if not backend:
        log("没有可用的 OCR 后端：请先 pip install rapidocr-onnxruntime")
        return 1
    log(f"OCR 后端：{backend}")
    app_ocr.prewarm(False, *screen_size())

    st = load_state()
    if not ensure_game_zone(refresh=args.refresh):
        log("无法进入游戏区，退出")
        return 1
    scanner = ZoneScanner()

    if args.dry_run:
        cards = scan_all_cards(scanner)
        if not cards:
            log("没有找到带奖励徽标的游戏（可能今日已全部领完，或页面未显示 +N 徽标）")
        for c in cards:
            mark = "已领" if is_done(st, c.title, c.seconds) else "可玩"
            log(f"[{mark}] {c.title}  要求{c.seconds}秒  +{c.reward}币")
        return 0

    done = set()          # 本轮内存记录：已完成处理的卡
    failed_once = set()   # 本轮内存记录：第 1 次未领到、已重试过的卡
    start_retries = set()
    processed = 0
    session_count = 0
    session_coins = 0

    def next_card():
        return find_next_card(scanner, done)

    def complete_reward(card, reward):
        nonlocal session_count, session_coins, processed
        record_card(st, card, "rewarded", reward)
        done.add(card_key(card))
        session_count += 1
        session_coins += reward
        processed += 1

    def complete_already(card):
        nonlocal processed
        record_card(st, card, "already", 0)
        done.add(card_key(card))
        processed += 1

    card = next_card()
    while card is not None and processed < args.max_games:
        rtype, rval = play_game(card)
        if rtype == "reward":
            reward = rval or card.reward
            complete_reward(card, reward)
            log(f"  ✔ 到账 +{reward}，已记录「{card.title}」@ {card.seconds}秒")
            card = next_card()
            continue
        if rtype == "already":
            complete_already(card)
            log(f"  - 「{card.title}」提示已达上限/已领取，跳过")
            card = next_card()
            continue
        if rtype == "not_started":
            if mark_retry(start_retries, card):
                log(f"  「{card.title}」20 秒内未进入游戏，重试一次启动")
                if not ensure_game_zone():
                    log("  未能回到游戏区，结束")
                    break
                card = next_card()
                continue
            record_card(st, card, "failed", 0)
            done.add(card_key(card))
            processed += 1
            log(f"  ✘ 「{card.title}」连续未启动，标记跳过")
            card = next_card()
            continue

        # 没看到奖励提示或看到未完成提示：第 1 次未领到先记内存并原地重试，不重启美团
        if not card_seen(failed_once, card):
            if rtype == "not_credited":
                log("  看到未完成/无法领奖提示")
            else:
                log("  未看到奖励提示")
            failed_once.add(card_key(card))
            log(f"  「{card.title}」第 1 次未领到，内存记录并立即重试（不重启美团）")
            if not ensure_game_zone():
                log("  未能回到游戏区，结束")
                break
            rtype, rval = play_game(card)
            if rtype == "reward":
                reward = rval or card.reward
                complete_reward(card, reward)
                log(f"  ✔ 重试到账 +{reward}，已记录「{card.title}」@ {card.seconds}秒")
                card = next_card()
                continue
            if rtype == "already":
                complete_already(card)
                log(f"  - 「{card.title}」重试提示已达上限/已领取，跳过")
                card = next_card()
                continue
            if rtype == "not_started":
                record_card(st, card, "failed", 0)
                done.add(card_key(card))
                processed += 1
                log(f"  ✘ 「{card.title}」重试未启动，标记跳过")
                card = next_card()
                continue

        # 连续 2 次未领到：重启美团进程，之后不再找原卡，直接从顶部照常刷游戏
        record_card(st, card, "skipped", 0)
        done.add(card_key(card))
        processed += 1
        log(f"  「{card.title}」连续 2 次未领到，重启美团进程后从头开始刷游戏")
        if not ensure_game_zone(refresh=True):
            log("  重启后无法进入游戏区，结束")
            break
        scroll_to_top()
        scanner.reset()
        card = next_card()
        continue

    rewarded_today = [v for v in st["games"].values() if v.get("status") == "rewarded"]
    log(f"本次完成 {session_count} 个游戏，本次 +{session_coins} 币；"
        f"今日记录 {len(rewarded_today)} 个，合计 +{sum(int(v.get('reward', 0) or 0) for v in rewarded_today)} 币")
    if AD_APPS:
        log("广告曾打开的外部 App：" + "、".join(sorted(AD_APPS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
