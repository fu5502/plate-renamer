# -*- coding: utf-8 -*-
"""车牌识别改名 · 图形界面（免安装版入口）。

功能：
  1. 识别（OCR）：抽帧 → 车牌定位 → RapidOCR 离线识别 → 输出车牌与置信度
  2. 抽帧（extract）：只出车牌裁剪图，供人工复核
  3. 改名（rename）：按表格里的车牌直接改名，**不做任何备份**

命令行直通（保留原 CLI 能力）：
  plate_gui.exe ocr <目录> [--multi] ...
  不带参数时启动图形界面。
"""
import json
import os
import queue
import sys
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import plate_tool  # noqa: E402

WORK_DIR = os.path.join(tempfile.gettempdir(), "plate_tool_gui")


class App:
    def __init__(self, root):
        self.root = root
        root.title("车牌识别改名 v%s" % plate_tool.__version__)
        root.geometry("980x640")
        root.minsize(820, 520)

        self.engine = None
        self.busy = False
        self.msg = queue.Queue()

        self.path_var = tk.StringVar()
        self.multi_var = tk.BooleanVar(value=False)
        self.crops_var = tk.BooleanVar(value=False)
        self.auto_var = tk.BooleanVar(value=False)
        self.files = []          # 批量添加的视频路径
        self.path_by_name = {}   # 文件名 -> 完整路径
        self.row_by_source = {}  # 原文件名 -> 表格行
        self.results = []

        self._build()
        self.root.after(100, self._poll)
        self.root.after(1500, self._auto_check_update)

    # ---------- 界面 ----------
    def _build(self):
        top = ttk.Frame(self.root, padding=(10, 10, 10, 4))
        top.pack(fill=tk.X)
        ttk.Label(top, text="视频路径：").pack(side=tk.LEFT)
        path_entry = ttk.Entry(top, textvariable=self.path_var)
        path_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        path_entry.bind("<Return>", lambda _e: self._reload_from_path())
        ttk.Button(top, text="选择文件夹", command=self._pick_dir).pack(side=tk.LEFT)
        ttk.Button(top, text="批量添加视频", command=self._pick_files).pack(
            side=tk.LEFT, padx=(6, 0))
        ttk.Button(top, text="清空列表", command=self._clear_files).pack(
            side=tk.LEFT, padx=(6, 0))

        self.count_label = ttk.Label(self.root, text="批量列表：0 个视频（留空则按上面的路径处理）",
                                     padding=(10, 0))
        self.count_label.pack(fill=tk.X)

        opt = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        opt.pack(fill=tk.X)
        ttk.Checkbutton(opt, text="多帧复核（首帧+多位置帧+尾帧投票，更准但更慢）",
                        variable=self.multi_var).pack(side=tk.LEFT)
        ttk.Checkbutton(opt, text="保留车牌裁剪图（供人工复核）",
                        variable=self.crops_var).pack(side=tk.LEFT, padx=16)
        ttk.Checkbutton(opt, text="识别完成后自动改名（覆盖同名，不备份，仅改 OK 项）",
                        variable=self.auto_var).pack(side=tk.LEFT)

        act = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        act.pack(fill=tk.X)
        self.btn_ocr = ttk.Button(act, text="识别车牌", command=self._start_ocr)
        self.btn_ext = ttk.Button(act, text="仅抽帧出图", command=self._start_extract)
        self.btn_ren = ttk.Button(act, text="一键改名（覆盖同名，不备份）", command=self._rename)
        self.btn_clear = ttk.Button(act, text="清空", command=self._clear)
        self.btn_upd = ttk.Button(act, text="检查更新", command=self._manual_check_update)
        for b in (self.btn_ocr, self.btn_ext, self.btn_ren, self.btn_clear, self.btn_upd):
            b.pack(side=tk.LEFT, padx=(0, 6))
        self.progress = ttk.Progressbar(act, mode="indeterminate", length=140)
        self.progress.pack(side=tk.RIGHT)

        cols = ("file", "plate", "conf", "hits", "flag")
        self.table = ttk.Treeview(self.root, columns=cols, show="headings", height=14)
        for key, text, width, anchor in (
                ("file", "文件名", 360, tk.W),
                ("plate", "车牌", 150, tk.CENTER),
                ("conf", "置信度", 90, tk.CENTER),
                ("hits", "命中帧", 90, tk.CENTER),
                ("flag", "判定", 90, tk.CENTER)):
            self.table.heading(key, text=text)
            self.table.column(key, width=width, anchor=anchor)
        self.table.tag_configure("low", foreground="#b34700")
        self.table.tag_configure("ok", foreground="#1a7f37")
        self.table.pack(fill=tk.BOTH, expand=True, padx=10)
        self.table.bind("<Double-1>", self._edit_plate)
        ttk.Label(self.root, text="提示：选文件夹或批量添加后视频直接列出；点“识别车牌”后逐条刷新结果。双击可改车牌，LOW 项建议人工确认。",
                  padding=(10, 2)).pack(fill=tk.X)

        self.log = tk.Text(self.root, height=8, wrap=tk.NONE)
        self.log.pack(fill=tk.X, padx=10, pady=(0, 10))
        self.log.configure(state=tk.DISABLED)

    # ---------- 基础操作 ----------
    def _reload_from_path(self):
        """手动输入路径后按回车：立即把该目录的视频铺进工作区。"""
        path = self.path_var.get().strip().strip('"')
        if not path or not os.path.isdir(path):
            return
        self._clear_rows()
        n = self._load_videos()
        self._log("已加载 %d 个视频到工作区：%s" % (n, path))

    def _pick_dir(self):
        d = filedialog.askdirectory(title="选择视频文件夹")
        if d:
            self.path_var.set(d)
            self._reload_from_path()

    def _pick_files(self):
        """批量添加视频（可多选，支持多次追加）。"""
        picked = filedialog.askopenfilenames(
            title="选择视频（可按住 Ctrl/Shift 多选）",
            filetypes=[("视频", "*.mp4"), ("所有文件", "*.*")])
        if not picked:
            return
        added = 0
        for p in picked:
            if p.lower().endswith(".mp4") and p not in self.files:
                self.files.append(p)
                added += 1
        self._refresh_count()
        n = self._load_videos()
        self._log("批量添加 %d 个视频，列表共 %d 个，工作区共 %d 行" % (
            added, len(self.files), n))

    def _clear_files(self):
        self.files = []
        self.path_by_name = {}
        self._clear_rows()
        self._refresh_count()
        self._log("已清空批量列表和工作区")

    def _load_videos(self):
        """把当前来源的视频直接铺进工作区，先显示文件名，等识别后再逐条填结果。"""
        if self.files:
            paths = list(self.files)
        else:
            path = self.path_var.get().strip().strip('"')
            if not path or not os.path.isdir(path):
                return 0
            paths = plate_tool.list_targets(path, include_named=True)
        if not paths:
            return 0
        self.path_by_name = {os.path.basename(p): p for p in paths}
        for p in paths:
            name = os.path.basename(p)
            if name in self.row_by_source:
                continue
            item = self.table.insert("", tk.END, values=(
                name, "", "-", "0/0", "待识别"))
            self.row_by_source[name] = item
        return len(self.table.get_children())

    def _refresh_count(self):
        self.count_label.configure(
            text="批量列表：%d 个视频%s" % (
                len(self.files),
                "（优先处理列表；留空则按上面的路径处理）" if not self.files
                else "（优先处理列表）"))

    def _log(self, text):
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _set_busy(self, busy):
        self.busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for b in (self.btn_ocr, self.btn_ext, self.btn_ren, self.btn_clear, self.btn_upd):
            b.configure(state=state)
        if busy:
            self.progress.start(12)
        else:
            self.progress.stop()

    # ---------- 版本与更新 ----------
    def _auto_check_update(self):
        """启动后静默检查；有新版才提示。"""
        threading.Thread(target=self._check_update, args=(False,), daemon=True).start()

    def _manual_check_update(self):
        if self.busy:
            return
        self._set_busy(True)
        threading.Thread(target=self._check_update, args=(True,), daemon=True).start()

    def _check_update(self, manual):
        try:
            info = plate_tool.check_update()
        except Exception as e:  # noqa: BLE001
            info = {"ok": False, "newer": False, "message": "检查更新失败：%s" % e,
                    "current": plate_tool.__version__, "latest": None,
                    "page": plate_tool.RELEASE_PAGE, "assets": []}
        self.root.after(0, self._on_update_info, info, manual)

    def _on_update_info(self, info, manual):
        if manual:
            self._set_busy(False)
        if not info["ok"]:
            if manual:
                messagebox.showwarning("检查更新", info["message"])
            return
        if not info["newer"]:
            if manual:
                messagebox.showinfo("检查更新", info["message"])
            return

        assets = info.get("assets") or []
        text = "%s\n\n是否下载新版？" % info["message"]
        if not assets:
            text = "%s\n\n该版本没有可下载的附件，将打开发布页面。" % info["message"]
        if not messagebox.askyesno("发现新版本", text):
            return
        if not assets:
            import webbrowser
            webbrowser.open(info["page"])
            return

        pick = assets[0]
        if len(assets) > 1:
            names = [a["name"] for a in assets]
            choice = simpledialog.askstring(
                "选择下载文件", "可下载文件（输入序号）：\n%s" %
                "\n".join("%d. %s (%.1f MB)" % (i + 1, a["name"], (a["size"] or 0) / 1048576.0)
                          for i, a in enumerate(assets)),
                initialvalue="1")
            if choice is None:
                return
            try:
                pick = assets[int(choice) - 1]
            except (ValueError, IndexError):
                pick = assets[0]

        dest = filedialog.askdirectory(title="选择保存位置")
        if not dest:
            return
        self._set_busy(True)
        threading.Thread(target=self._download_update, args=(pick, dest), daemon=True).start()

    def _download_update(self, asset, dest):
        try:
            self.msg.put(("log", "开始下载：%s" % asset["name"]))

            def progress(done, total):
                if total:
                    self.msg.put(("log", "下载中 %.0f%%" % (done * 100.0 / total)))

            path = plate_tool.download_asset(asset["url"], dest, progress)
            self.msg.put(("log", "下载完成：%s" % path))
            self.msg.put(("update_done", path))
        except Exception as e:  # noqa: BLE001
            self.msg.put(("error", "下载失败：%s" % e))
        finally:
            self.msg.put(("done", None))

    def _poll(self):
        try:
            while True:
                kind, payload = self.msg.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "row":
                    self._add_row(payload)
                elif kind == "done":
                    self._set_busy(False)
                elif kind == "error":
                    self._set_busy(False)
                    messagebox.showerror("出错了", payload)
                elif kind == "update_done":
                    messagebox.showinfo(
                        "下载完成",
                        "新版已下载到：\n%s\n\n请关闭本程序后，用新文件夹替换旧程序目录。" % payload)
                elif kind == "renamed":
                    self._apply_rename_results(payload)
                elif kind == "summary":
                    messagebox.showinfo("自动改名", payload)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    def _targets(self):
        if self.files:
            everything = list(self.files)
        else:
            path = self.path_var.get().strip().strip('"')
            if not path:
                messagebox.showwarning("提示", "请先选择视频文件夹，或用「批量添加视频」加入文件")
                return None
            everything = plate_tool.list_targets(path, include_named=True)
        if not everything:
            messagebox.showwarning("提示", "没有找到 .mp4 视频")
            return None
        self.path_by_name = {os.path.basename(p): p for p in everything}
        targets = [p for p in everything if not plate_tool.is_plate_named(p)]
        skipped = [os.path.basename(p) for p in everything
                   if plate_tool.is_plate_named(p)]
        return targets, skipped

    def _dir_of(self, name):
        """文件所在目录（批量列表可能跨目录）。"""
        p = self.path_by_name.get(name)
        if p:
            return os.path.dirname(os.path.abspath(p))
        return self._src_dir()

    def _src_dir(self):
        path = self.path_var.get().strip().strip('"')
        return path if os.path.isdir(path) else os.path.dirname(os.path.abspath(path))

    # ---------- 识别 / 抽帧 ----------
    def _start_ocr(self):
        got = self._targets()
        if not got or self.busy:
            return
        targets, skipped = got
        if not self.table.get_children():
            self._load_videos()
        for item in self.table.get_children():
            vals = list(self.table.item(item, "values"))
            self.table.item(item, values=(vals[0], "", "-", "0/0", "识别中"),
                            tags=())
        self._set_busy(True)
        multi = self.multi_var.get()
        keep = self.crops_var.get()
        auto = self.auto_var.get()
        src = self._src_dir()
        threading.Thread(target=self._work_ocr,
                         args=(targets, skipped, multi, keep, auto, src),
                         daemon=True).start()

    def _work_ocr(self, targets, skipped, multi, keep, auto, src):
        try:
            if self.engine is None:
                self.msg.put(("log", "正在加载 OCR 模型…"))
                self.engine = plate_tool.load_engine()
            out = os.path.join(WORK_DIR, "ocr")
            os.makedirs(out, exist_ok=True)
            crops_dir = os.path.join(out, "crops") if keep else None
            if crops_dir:
                os.makedirs(crops_dir, exist_ok=True)

            results = []
            for name in skipped:
                r = {"source": name, "plate": None, "confidence": None,
                     "frames_read": 0, "frames_hit": 0, "low_confidence": False,
                     "action": "skip_named", "path": self.path_by_name.get(name),
                     "detail": []}
                results.append(r)
                self.msg.put(("row", r))
                self.msg.put(("log", "跳过（文件名已是车牌）：%s" % name))

            for idx, path in enumerate(targets):
                self.msg.put(("log", "识别中：%s" % os.path.basename(path)))
                r = plate_tool.scan_video(self.engine, path, multi, crops_dir, idx)
                r["action"] = "process"
                r["path"] = path
                results.append(r)
                self.msg.put(("row", r))

            if auto:
                self.msg.put(("log", "已勾选自动改名：识别完成，开始改名（覆盖同名、不备份）…"))
                report = []
                groups = {}
                for r in results:
                    groups.setdefault(self._dir_of(r["source"]), []).append(r)
                for d, rs in groups.items():
                    report += plate_tool.auto_rename(d, rs, include_low=False,
                                                     overwrite=True)
                for old, new, status, msg in report:
                    self.msg.put(("log", "%s: %s → %s%s" % (
                        status, old, new, ("（%s）" % msg) if msg else "")))
                self.msg.put(("renamed", results))
                ok = sum(1 for _, _, s, _ in report if s == "OK")
                covered = sum(1 for _, _, s, msg in report
                              if s == "OK" and msg == "覆盖同名文件")
                self.msg.put(("summary", "自动改名完成：成功 %d 个（其中覆盖同名 %d 个），失败 %d 个" % (
                    ok, covered, len(report) - ok)))

            with open(os.path.join(out, "result.json"), "w", encoding="utf-8") as f:
                json.dump(results, f, ensure_ascii=False, indent=2)
            self.msg.put(("log", "完成，结果已保存：%s" % os.path.join(out, "result.json")))
            if crops_dir:
                self.msg.put(("log", "车牌裁剪图：%s" % crops_dir))
        except Exception as e:  # noqa: BLE001
            self.msg.put(("error", str(e)))
        finally:
            self.msg.put(("done", None))

    def _start_extract(self):
        got = self._targets()
        if not got or self.busy:
            return
        targets, _skipped = got
        self._set_busy(True)
        multi = self.multi_var.get()
        threading.Thread(target=self._work_extract, args=(targets, multi),
                         daemon=True).start()

    def _work_extract(self, targets, multi):
        try:
            out = os.path.join(WORK_DIR, "crops_only")
            self.msg.put(("log", "抽帧中，共 %d 个视频…" % len(targets)))
            manifest = plate_tool.extract_crops(targets, out, multi)
            self.msg.put(("log", "完成，共 %d 张裁剪图：%s" % (
                len(manifest), os.path.join(out, "crops"))))
        except Exception as e:  # noqa: BLE001
            self.msg.put(("error", str(e)))
        finally:
            self.msg.put(("done", None))

    # ---------- 表格 ----------
    def _add_row(self, r):
        """识别结果落到工作区已有行；没有对应行时补一行。"""
        plate = r["plate"] or ""
        conf = "-" if r["confidence"] is None else "%.3f" % r["confidence"]
        if r.get("action") == "skip_named":
            flag = "跳过(已命名)"
        elif not plate:
            flag = "未识别"
        else:
            flag = "LOW" if r["low_confidence"] else "OK"
        values = (r["source"], plate, conf,
                  "%d/%d" % (r["frames_hit"], r["frames_read"]), flag)
        tags = ("low" if flag in ("LOW", "未识别") else "ok",)
        item = self.row_by_source.get(r["source"])
        if item and item in self.table.get_children():
            self.table.item(item, values=values, tags=tags)
        else:
            item = self.table.insert("", tk.END, values=values, tags=tags)
            self.row_by_source[r["source"]] = item

    def _apply_rename_results(self, results):
        """把自动改名的结果刷新到表格。"""
        for r in results:
            item = self.row_by_source.get(r["source"])
            if not item:
                continue
            vals = list(self.table.item(item, "values"))
            status = r.get("rename_status")
            if status == "OK":
                vals[0] = r.get("renamed_to", vals[0])
                vals[4] = "已改名"
                self.row_by_source[vals[0]] = item
            elif status == "HOLD_LOW":
                vals[4] = "LOW(待确认)"
            elif status == "SKIP_NAMED":
                vals[4] = "跳过(已命名)"
            elif status == "NO_PLATE":
                vals[4] = "未识别"
            elif status:
                vals[4] = status
            self.table.item(item, values=vals)

    def _clear_rows(self):
        for i in self.table.get_children():
            self.table.delete(i)
        self.row_by_source = {}

    def _clear(self):
        self._clear_rows()
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)

    def _edit_plate(self, _event):
        item = self.table.focus()
        if not item:
            return
        vals = list(self.table.item(item, "values"))
        new = simpledialog.askstring("修改车牌", "车牌号（不含 .mp4）：",
                                     initialvalue=vals[1])
        if new is None:
            return
        vals[1] = new.strip().upper()
        vals[4] = "人工确认"
        self.table.item(item, values=vals, tags=("ok",))

    # ---------- 改名 ----------
    def _rename(self):
        """一键改名：按表格里的车牌直接改名（不备份、不再弹确认框）。"""
        if self.busy:
            return
        by_dir = {}
        for item in self.table.get_children():
            file, plate = self.table.item(item, "values")[:2]
            plate = (plate or "").strip()
            if not plate:
                continue
            new = plate + ".mp4"
            if new != file:
                by_dir.setdefault(self._dir_of(file), {})[file] = new
        if not by_dir:
            messagebox.showinfo("提示", "没有需要改名的文件（表格为空或车牌未填）")
            return

        done = {}
        total = 0
        for src, mapping in by_dir.items():
            report = plate_tool.do_rename(src, mapping, overwrite=True)
            total += len(report)
            for old, new, status, msg in report:
                done[old] = (status, new)
                self._log("%s: %s → %s%s" % (
                    status, old, new, ("（%s）" % msg) if msg else ""))

        for item in self.table.get_children():
            vals = list(self.table.item(item, "values"))
            got = done.get(vals[0])
            if got:
                status, new = got
                if status == "OK":
                    vals[0] = new
                    vals[4] = "已改名"
                    self.row_by_source[new] = item
                else:
                    vals[4] = status
                self.table.item(item, values=vals)

        ok = sum(1 for status, _ in done.values() if status == "OK")
        messagebox.showinfo("改名完成", "成功 %d 个，失败 %d 个（详见下方日志）" % (
            ok, total - ok))


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ("ocr", "extract", "rename", "update", "--version", "-V"):
        sys.argv[0] = "plate_tool.py"
        plate_tool.main()
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
