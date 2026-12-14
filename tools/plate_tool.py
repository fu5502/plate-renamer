# -*- coding: utf-8 -*-
"""车牌抽帧工具：抽帧 -> 蓝色车牌区域检测 -> 放大裁剪 -> 离线 OCR；另含改名（不做备份）。

用法:
  python tools/plate_tool.py extract <视频目录或文件> [--multi] [--out <目录>]
  python tools/plate_tool.py ocr     <视频目录或文件> [--multi] [--out <目录>] [--keep-crops]
  python tools/plate_tool.py rename  <视频目录> --map map.json

extract:
  默认只抽首帧；--multi 时抽取首帧 + 15%/30%/50%/70%/85% + 尾帧（用于低置信度复核）。
  输出到 <out>/crops/（默认 <当前目录>/_plate_crops），并写出 manifest.json：
  [{"index":0,"source":"...mp4","frame":"first","crop":"crops/000_first.jpg"}, ...]
  只出图不识别，裁剪图可交给多模态识别（qwenwork_media_read）人工复核。

ocr:
  抽帧后用 RapidOCR 离线识别车牌，输出每个视频的车牌、置信度与逐帧明细，
  并把结果写到 <out>/result.json。检出不到蓝色车牌框时退化为整帧 OCR。
  低置信度（多帧结果不一致 / 命中帧少 / 平均分低）会在输出里标 LOW，
  此时应改用 --multi 复核，仍不一致则交人工确认。
  依赖：pip install rapidocr-onnxruntime（onnxruntime 目前无 Python 3.14 wheel，需 3.12 等版本）。

rename:
  map.json 形如 {"原文件名.mp4": "鄂A123344.mp4", ...}
  直接改名，不做任何备份（避免占用空间）；已存在同名目标则跳过并报告，文件被占用则报告 LOCKED。

update:
  python tools/plate_tool.py update   # 检查 GitHub Release 是否有新版本
  版本号见 __version__；图形界面启动时会自动检查并支持一键下载新版。
"""
import argparse
import glob
import json
import os
import re
import sys
import urllib.request

import cv2
import numpy as np

__version__ = "1.3.1"
REPO = "fu5502/plate-renamer"
RELEASE_API = "https://api.github.com/repos/%s/releases/latest" % REPO
RELEASE_PAGE = "https://github.com/%s/releases" % REPO


def parse_version(text):
    """把 'v1.2.3' / '1.2.3' 解析成可比较的元组。"""
    nums = re.findall(r"\d+", text or "")
    return tuple(int(n) for n in nums[:3]) or (0,)


def check_update(timeout=10):
    """查询 GitHub 最新 Release。

    返回 {"ok":bool, "current":str, "latest":str, "newer":bool,
          "page":str, "assets":[{"name","url","size"}], "message":str}
    """
    info = {
        "ok": False, "current": __version__, "latest": None, "newer": False,
        "page": RELEASE_PAGE, "assets": [], "message": "",
    }
    req = urllib.request.Request(RELEASE_API, headers={
        "Accept": "application/vnd.github+json", "User-Agent": "plate-renamer"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        info["message"] = "检查更新失败：%s" % e
        return info

    tag = data.get("tag_name") or ""
    info["latest"] = tag.lstrip("v") or None
    info["page"] = data.get("html_url") or RELEASE_PAGE
    info["assets"] = [
        {"name": a.get("name"), "url": a.get("browser_download_url"),
         "size": a.get("size")}
        for a in (data.get("assets") or []) if a.get("browser_download_url")
    ]
    info["ok"] = True
    if info["latest"]:
        info["newer"] = parse_version(info["latest"]) > parse_version(__version__)
        info["message"] = ("发现新版 v%s（当前 v%s）" % (info["latest"], __version__)
                           if info["newer"] else "已是最新版本 v%s" % __version__)
    else:
        info["message"] = "该仓库暂无发布版本"
    return info


def download_asset(url, dest_dir, progress=None, timeout=60):
    """下载文件到 dest_dir，返回本地路径；progress(done, total) 可选回调。"""
    os.makedirs(dest_dir, exist_ok=True)
    name = os.path.basename(url.split("?")[0]) or "update.zip"
    path = os.path.join(dest_dir, name)
    req = urllib.request.Request(url, headers={"User-Agent": "plate-renamer"})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(path, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if progress:
                progress(done, total)
    return path


def rd(path):
    """读取图片（兼容中文路径）。"""
    return cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)


def wr(path, img):
    cv2.imencode(".jpg", img)[1].tofile(path)


PLATE_NAME_PAT = re.compile(r"^[\u4e00-\u9fa5][A-Z][A-Z0-9]{5,6}$")


def is_plate_named(path):
    """文件名（不含扩展名）本身就是一个车牌号。"""
    return bool(PLATE_NAME_PAT.match(os.path.splitext(os.path.basename(path))[0].upper()))


def find_plates(img, top=6):
    """返回最像车牌的候选框列表 [(x, y, w, h), ...]，按面积从大到小；找不到返回空列表。

    阈值按画面尺寸自适应（竖屏视频里车牌可能只占画面宽度 10% 左右），
    同时匹配蓝牌与新能源绿牌。
    """
    H, W = img.shape[:2]
    min_w = max(20, int(W * 0.03))
    min_h = max(8, int(H * 0.008))
    min_area = max(300, int(W * H * 0.0002))
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    blue = cv2.inRange(hsv, (100, 80, 60), (130, 255, 255))
    green = cv2.inRange(hsv, (35, 60, 60), (90, 255, 255))
    mask = cv2.bitwise_or(blue, green)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 15), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if w < min_w or h < min_h or w * h < min_area:
            continue
        ratio = w / float(h)
        if 2.0 < ratio < 7.5:
            boxes.append((x, y, w, h))
    boxes.sort(key=lambda b: -b[2] * b[3])
    return boxes[:top]


def find_plate(img):
    """返回最像车牌的矩形 (x, y, w, h)，找不到返回 None。"""
    boxes = find_plates(img, top=1)
    return boxes[0] if boxes else None


def crop_box(img, box, min_width=320, max_scale=5):
    """按给定框裁剪并放大，保证放大后宽度不小于 min_width。"""
    h, w = img.shape[:2]
    x, y, bw, bh = box
    pad_x = int(bw * 0.25)
    pad_y = int(bh * 0.35)
    crop = img[max(0, y - pad_y):min(h, y + bh + pad_y),
               max(0, x - pad_x):min(w, x + bw + pad_x)]
    if crop.size == 0:
        return None
    scale = min(max_scale, max(1.0, min_width / float(crop.shape[1])))
    return cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)


def crop_plate(img, scale=3):
    """按检测框裁剪并放大；未检测到时返回 None。"""
    box = find_plate(img)
    if box is None:
        return None
    return crop_box(img, box)



def frame_positions(total, multi):
    if not multi:
        return [("first", 0)]
    return [
        ("first", 0),
        ("p15", int(total * 0.15)),
        ("p30", int(total * 0.30)),
        ("p50", int(total * 0.50)),
        ("p70", int(total * 0.70)),
        ("p85", int(total * 0.85)),
        ("last", max(0, total - 2)),
    ]


def list_targets(path, include_named=False):
    """列出待处理的 .mp4。

    默认跳过文件名已经是车牌号的视频（include_named=True 时全部返回）。
    """
    if os.path.isdir(path):
        files = sorted(glob.glob(os.path.join(path, "*.mp4")))
    elif os.path.isfile(path):
        files = [path]
    else:
        return []
    if include_named:
        return files
    return [p for p in files if not is_plate_named(p)]


def extract_crops(targets, out, multi=False):
    """抽帧并保存车牌裁剪图到 <out>/crops，返回 manifest 列表。"""
    crops_dir = os.path.join(out, "crops")
    os.makedirs(crops_dir, exist_ok=True)
    manifest = []
    for idx, path in enumerate(targets):
        cap = cv2.VideoCapture(path)
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        for tag, pos in frame_positions(total, multi):
            cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
            ok, frame = cap.read()
            if not ok:
                print("read fail: %s @%d" % (os.path.basename(path), pos))
                continue
            crop = crop_plate(frame)
            if crop is None:
                print("no plate box: %s @%s" % (os.path.basename(path), tag))
                continue
            name = "%03d_%s.jpg" % (idx, tag)
            wr(os.path.join(crops_dir, name), crop)
            manifest.append({
                "index": idx,
                "source": os.path.basename(path),
                "frame": tag,
                "frame_index": pos,
                "crop": os.path.join("crops", name),
            })
            print("%s %s -> %s" % (os.path.basename(path), tag, name))
        cap.release()

    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return manifest


def cmd_extract(args):
    targets = list_targets(args.input, args.all)
    if not targets:
        sys.exit("no mp4 found: %s（已命名的视频默认跳过，加 --all 可全部处理）" % args.input)

    out = args.out or os.path.join(os.getcwd(), "_plate_crops")
    manifest = extract_crops(targets, out, args.multi)
    print("manifest: %s (%d crops)" % (os.path.join(out, "manifest.json"), len(manifest)))


PLATE_PAT = re.compile(r"[\u4e00-\u9fa5][A-Z][A-Z0-9]{5,6}")  # 7 位普通牌 / 8 位新能源牌


def load_engine():
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as e:
        raise RuntimeError("缺少依赖：pip install rapidocr-onnxruntime"
                           "（onnxruntime 无 Python 3.14 wheel，请用 3.12 等版本）") from e
    return RapidOCR()


def read_plate(engine, img):
    """返回 (车牌, 置信度)；未读出车牌返回 (None, None)。"""
    result, _ = engine(img)
    if not result:
        return None, None
    best = None
    for _box, text, score in result:
        t = text.replace(" ", "").replace("·", "").replace(".", "").upper()
        m = PLATE_PAT.search(t)
        if m and (best is None or score > best[1]):
            best = (m.group(0), float(score))
    return best if best else (None, None)


def vote(detail):
    """按车牌聚合逐帧结果，返回最优车牌、置信度与是否低置信度。"""
    hits = [d for d in detail if d["plate"]]
    if not hits:
        return None, None, True
    stats = {}
    for d in hits:
        s = stats.setdefault(d["plate"], [])
        s.append(d["score"])
    plate = max(stats, key=lambda p: (len(stats[p]), sum(stats[p])))
    scores = stats[plate]
    conf = sum(scores) / len(scores)
    low = len(stats) > 1 or len(scores) < 2 or conf < 0.9
    return plate, round(conf, 4), low


def read_frame(engine, frame, crops_dir=None, crop_name=None):
    """识别一帧：依次尝试各候选车牌框裁剪，最后回退整帧放大。

    返回 (车牌, 置信度, 模式)；都读不出时车牌为 None。
    开启 crops_dir 时，识别失败的帧也会保存最大的候选框，便于人工复核。
    """
    boxes = find_plates(frame)
    first_crop = None
    for box in boxes:
        crop = crop_box(frame, box)
        if crop is None:
            continue
        if first_crop is None:
            first_crop = crop
        plate, score = read_plate(engine, crop)
        if plate:
            if crops_dir and crop_name:
                wr(os.path.join(crops_dir, crop_name), crop)
            return plate, score, "crop"
    # 候选框都没读出：回退整帧放大（竖屏远景车牌很小，整帧放大后更易读出）
    h, w = frame.shape[:2]
    if w < 1600:
        big = cv2.resize(frame, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
        plate, score = read_plate(engine, big)
        if plate:
            return plate, score, "full"
    plate, score = read_plate(engine, frame)
    if not plate and crops_dir and crop_name and first_crop is not None:
        wr(os.path.join(crops_dir, crop_name.replace(".jpg", "_cand.jpg")), first_crop)
    return plate, score, "full"


def scan_video(engine, path, multi=False, crops_dir=None, idx=0, deep=True,
               deep_max=90):
    """对单个视频抽帧识别。

    deep=True 时，若常规位置（首帧或多帧）一个车牌都没读出，会继续按固定步长
    跳帧扫描，直到读出车牌为止（最多 deep_max 帧）。
    """
    name = os.path.basename(path)
    cap = cv2.VideoCapture(path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    detail = []
    tried = set()

    def probe(tag, pos):
        pos = max(0, min(total - 1, pos))
        if pos in tried:
            return
        tried.add(pos)
        cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
        ok, frame = cap.read()
        if not ok:
            return
        plate, score, mode = read_frame(
            engine, frame, crops_dir, "%03d_%s.jpg" % (idx, tag))
        detail.append({
            "frame": tag,
            "frame_index": pos,
            "mode": mode,
            "plate": plate,
            "score": round(score, 4) if plate else None,
        })

    for tag, pos in frame_positions(total, multi):
        probe(tag, pos)

    def hits():
        return sum(1 for d in detail if d["plate"])

    # 跳帧深扫：没读出车牌时一直扫到读出为止；已读出但帧数不足时继续补帧交叉验证。
    # 命中 4 帧即停，最多扫 deep_max 帧。
    if deep and total > 0 and hits() < 4:
        step = max(1, total // 60)
        scanned = 0
        for pos in range(0, total, step):
            if scanned >= deep_max or hits() >= 4:
                break
            probe("deep%d" % pos, pos)
            scanned += 1
    cap.release()

    plate, conf, low = vote(detail)
    return {
        "source": name,
        "plate": plate,
        "confidence": conf,
        "frames_read": len(detail),
        "frames_hit": sum(1 for d in detail if d["plate"]),
        "low_confidence": low,
        "deep_scanned": any(d["frame"].startswith("deep") for d in detail),
        "detail": detail,
    }


def cmd_ocr(args):
    named_mode = getattr(args, "named", "skip")
    include_named = named_mode == "replace" or args.all
    all_files = list_targets(args.input, include_named=True)
    if not all_files:
        sys.exit("no mp4 found: %s" % args.input)

    out = args.out or os.path.join(os.getcwd(), "_plate_ocr")
    os.makedirs(out, exist_ok=True)
    crops_dir = os.path.join(out, "crops") if args.keep_crops else None
    if crops_dir:
        os.makedirs(crops_dir, exist_ok=True)

    engine = load_engine()
    results = []
    for idx, path in enumerate(all_files):
        name = os.path.basename(path)
        named = is_plate_named(path)
        if named and not include_named:
            results.append({
                "source": name, "plate": None, "confidence": None,
                "frames_read": 0, "frames_hit": 0, "low_confidence": False,
                "action": "skip_named", "detail": [],
            })
            print("%-40s 跳过（文件名已是车牌）" % name)
            continue

        r = scan_video(engine, path, args.multi, crops_dir, idx, deep=not args.no_deep)
        r["action"] = "replace" if named else "process"
        results.append(r)
        print("%-40s %s  conf=%s  hits=%d/%d  %s%s%s" % (
            r["source"], r["plate"] or "未识别",
            r["confidence"] if r["confidence"] is not None else "-",
            r["frames_hit"], r["frames_read"],
            "LOW" if r["low_confidence"] else "OK",
            "  [跳帧深扫]" if r.get("deep_scanned") else "",
            "  [已命名→重识别]" if named else ""))

    with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    done = sum(1 for r in results if r["action"] != "skip_named")
    skipped = sum(1 for r in results if r["action"] == "skip_named")
    print("处理 %d 个，跳过（已命名）%d 个；result: %s" % (
        done, skipped, os.path.join(out, "result.json")))

    if args.auto_rename or args.auto_rename_all:
        src = args.input if os.path.isdir(args.input) else os.path.dirname(
            os.path.abspath(args.input))
        report = auto_rename(src, results, include_low=args.auto_rename_all,
                             overwrite=True)
        for old, new, status, msg in report:
            print("%s: %s -> %s%s" % (status, old, new, (" (%s)" % msg) if msg else ""))
        ok = sum(1 for _, _, s, _ in report if s == "OK")
        print("自动改名：成功 %d 个，失败 %d 个（不做备份）" % (ok, len(report) - ok))
        with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=2)


def do_rename(src, mapping, overwrite=False):
    """按 {旧名: 新名} 直接改名（不做备份）。

    overwrite=True 时允许覆盖已存在的同名目标（用于“已命名视频重新识别后替换”）。
    返回 [(旧名, 新名, 状态, 说明)]。
    """
    report = []
    for old, new in mapping.items():
        old_p = os.path.join(src, old)
        new_p = os.path.join(src, new)
        existed = os.path.exists(new_p)
        if not os.path.exists(old_p):
            report.append((old, new, "MISSING", "源文件不存在"))
        elif existed and not overwrite:
            report.append((old, new, "SKIP", "目标已存在"))
        else:
            try:
                os.replace(old_p, new_p)
                report.append((old, new, "OK", "覆盖同名文件" if existed else ""))
            except OSError as e:
                report.append((old, new, "LOCKED", str(e)))
    return report


def auto_rename(src, results, include_low=False, overwrite=False):
    """识别完成后一键改名：把 results 里有车牌的视频直接改名（不做备份）。

    include_low=False 时只改判定为 OK 的，LOW / 未识别 / 已命名的保持原样并标记原因。
    结果写回每个条目的 rename_status 字段，返回 do_rename 的报告。
    """
    mapping = {}
    for r in results:
        plate = (r.get("plate") or "").strip()
        if r.get("action") == "skip_named":
            r["rename_status"] = "SKIP_NAMED"
            continue
        if not plate:
            r["rename_status"] = "NO_PLATE"
            continue
        if r.get("low_confidence") and not include_low:
            r["rename_status"] = "HOLD_LOW"
            continue
        new = plate + ".mp4"
        if new == r["source"]:
            r["rename_status"] = "SAME"
            continue
        mapping[r["source"]] = new

    report = do_rename(src, mapping, overwrite)
    status_by_old = {old: (status, msg) for old, _new, status, msg in report}
    for r in results:
        if r["source"] in status_by_old:
            status, msg = status_by_old[r["source"]]
            r["rename_status"] = status
            if msg:
                r["rename_message"] = msg
            if status == "OK":
                r["renamed_to"] = mapping[r["source"]]
    return report


def cmd_rename(args):
    with open(args.map, "r", encoding="utf-8-sig") as f:
        mapping = json.load(f)
    for old, new, status, msg in do_rename(args.input, mapping, args.overwrite):
        print("%s: %s -> %s%s" % (status, old, new, (" (%s)" % msg) if msg else ""))


def cmd_update(args):
    info = check_update()
    print("当前版本：v%s" % info["current"])
    print(info["message"])
    if info["latest"]:
        print("最新版本：v%s  %s" % (info["latest"], info["page"]))
    for a in info["assets"]:
        print("  可下载：%s (%.1f MB)  %s" % (
            a["name"], (a["size"] or 0) / 1048576.0, a["url"]))
    return 0 if info["ok"] else 1


def main():
    ap = argparse.ArgumentParser(description="车牌抽帧与改名工具")
    ap.add_argument("--version", action="version",
                    version="plate-renamer v%s" % __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("extract")
    e.add_argument("input")
    e.add_argument("--multi", action="store_true", help="抽首帧+多位置帧+尾帧")
    e.add_argument("--out")
    e.add_argument("--all", action="store_true", help="连文件名已是车牌的视频也处理（默认跳过）")
    e.set_defaults(func=cmd_extract)

    o = sub.add_parser("ocr")
    o.add_argument("input")
    o.add_argument("--multi", action="store_true", help="抽首帧+多位置帧+尾帧并投票")
    o.add_argument("--out")
    o.add_argument("--keep-crops", action="store_true", help="同时保存车牌裁剪图供人工复核")
    o.add_argument("--all", action="store_true", help="连文件名已是车牌的视频也处理（等同 --named replace）")
    o.add_argument("--named", choices=("skip", "replace"), default="skip",
                   help="文件名已是车牌的视频：skip=跳过（默认），replace=重新识别并替换")
    o.add_argument("--no-deep", action="store_true",
                   help="常规帧读不出车牌时不做跳帧深扫（默认会一直跳帧直到读出）")
    o.add_argument("--auto-rename", action="store_true",
                   help="识别完成后自动改名（不做备份）；仅改判定为 OK 的，LOW/未识别保持原样")
    o.add_argument("--auto-rename-all", action="store_true",
                   help="识别完成后自动改名，包含 LOW 置信度的结果（风险更高）")
    o.set_defaults(func=cmd_ocr)

    r = sub.add_parser("rename")
    r.add_argument("input")
    r.add_argument("--map", required=True)
    r.add_argument("--overwrite", action="store_true", help="允许覆盖已存在的同名目标文件")
    r.set_defaults(func=cmd_rename)

    u = sub.add_parser("update", help="检查 GitHub Release 是否有新版本")
    u.set_defaults(func=cmd_update)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
