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
"""
import argparse
import glob
import json
import os
import re
import sys

import cv2
import numpy as np


def rd(path):
    """读取图片（兼容中文路径）。"""
    return cv2.imdecode(np.fromfile(path, dtype=np.uint8), cv2.IMREAD_COLOR)


def wr(path, img):
    cv2.imencode(".jpg", img)[1].tofile(path)


def find_plate(img):
    """返回最像车牌的蓝色矩形 (x, y, w, h)，找不到返回 None。"""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, (100, 80, 60), (130, 255, 255))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 25), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    best = None
    for c in contours:
        x, y, w, h = cv2.boundingRect(c)
        if w < 60 or h < 18:
            continue
        ratio = w / float(h)
        if 2.0 < ratio < 6.5 and w * h > 3000 and (best is None or w * h > best[2] * best[3]):
            best = (x, y, w, h)
    return best


def crop_plate(img, scale=3):
    """按检测框裁剪并放大；未检测到时返回 None。"""
    h, w = img.shape[:2]
    box = find_plate(img)
    if box is None:
        return None
    x, y, bw, bh = box
    pad = int(bw * 0.25)
    crop = img[max(0, y - pad):min(h, y + bh + pad), max(0, x - pad):min(w, x + bw + pad)]
    return cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)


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


def list_targets(path):
    if os.path.isdir(path):
        return sorted(glob.glob(os.path.join(path, "*.mp4")))
    if os.path.isfile(path):
        return [path]
    return []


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
    targets = list_targets(args.input)
    if not targets:
        sys.exit("no mp4 found: %s" % args.input)

    out = args.out or os.path.join(os.getcwd(), "_plate_crops")
    manifest = extract_crops(targets, out, args.multi)
    print("manifest: %s (%d crops)" % (os.path.join(out, "manifest.json"), len(manifest)))


PLATE_PAT = re.compile(r"[\u4e00-\u9fa5][A-Z][A-Z0-9]{4,6}")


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


def scan_video(engine, path, multi=False, crops_dir=None, idx=0):
    """对单个视频抽帧识别，返回 {source, plate, confidence, frames_read, frames_hit, low_confidence, detail}。"""
    name = os.path.basename(path)
    cap = cv2.VideoCapture(path)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    detail = []
    for tag, pos in frame_positions(total, multi):
        cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
        ok, frame = cap.read()
        if not ok:
            continue
        crop = crop_plate(frame)
        plate, score = read_plate(engine, crop if crop is not None else frame)
        if crops_dir and crop is not None:
            wr(os.path.join(crops_dir, "%03d_%s.jpg" % (idx, tag)), crop)
        detail.append({
            "frame": tag,
            "mode": "crop" if crop is not None else "full",
            "plate": plate,
            "score": round(score, 4) if plate else None,
        })
    cap.release()

    plate, conf, low = vote(detail)
    return {
        "source": name,
        "plate": plate,
        "confidence": conf,
        "frames_read": len(detail),
        "frames_hit": sum(1 for d in detail if d["plate"]),
        "low_confidence": low,
        "detail": detail,
    }


def cmd_ocr(args):
    targets = list_targets(args.input)
    if not targets:
        sys.exit("no mp4 found: %s" % args.input)

    out = args.out or os.path.join(os.getcwd(), "_plate_ocr")
    os.makedirs(out, exist_ok=True)
    crops_dir = os.path.join(out, "crops") if args.keep_crops else None
    if crops_dir:
        os.makedirs(crops_dir, exist_ok=True)

    engine = load_engine()
    results = []
    for idx, path in enumerate(targets):
        r = scan_video(engine, path, args.multi, crops_dir, idx)
        results.append(r)
        print("%-40s %s  conf=%s  hits=%d/%d  %s" % (
            r["source"], r["plate"] or "未识别",
            r["confidence"] if r["confidence"] is not None else "-",
            r["frames_hit"], r["frames_read"], "LOW" if r["low_confidence"] else "OK"))

    with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print("result: %s" % os.path.join(out, "result.json"))


def do_rename(src, mapping):
    """按 {旧名: 新名} 直接改名（不做备份）。返回 [(旧名, 新名, 状态, 说明)]。"""
    report = []
    for old, new in mapping.items():
        old_p = os.path.join(src, old)
        new_p = os.path.join(src, new)
        if not os.path.exists(old_p):
            report.append((old, new, "MISSING", "源文件不存在"))
        elif os.path.exists(new_p):
            report.append((old, new, "SKIP", "目标已存在"))
        else:
            try:
                os.replace(old_p, new_p)
                report.append((old, new, "OK", ""))
            except OSError as e:
                report.append((old, new, "LOCKED", str(e)))
    return report


def cmd_rename(args):
    with open(args.map, "r", encoding="utf-8-sig") as f:
        mapping = json.load(f)
    for old, new, status, msg in do_rename(args.input, mapping):
        print("%s: %s -> %s%s" % (status, old, new, (" (%s)" % msg) if msg else ""))


def main():
    ap = argparse.ArgumentParser(description="车牌抽帧与改名工具")
    sub = ap.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("extract")
    e.add_argument("input")
    e.add_argument("--multi", action="store_true", help="抽首帧+多位置帧+尾帧")
    e.add_argument("--out")
    e.set_defaults(func=cmd_extract)

    o = sub.add_parser("ocr")
    o.add_argument("input")
    o.add_argument("--multi", action="store_true", help="抽首帧+多位置帧+尾帧并投票")
    o.add_argument("--out")
    o.add_argument("--keep-crops", action="store_true", help="同时保存车牌裁剪图供人工复核")
    o.set_defaults(func=cmd_ocr)

    r = sub.add_parser("rename")
    r.add_argument("input")
    r.add_argument("--map", required=True)
    r.set_defaults(func=cmd_rename)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
