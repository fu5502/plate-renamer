# 车牌识别改名工具（plate-renamer）

从视频中抽帧识别车牌，并把视频重命名为车牌号（如 `鄂A123344.mp4`）。
离线 OCR（RapidOCR），不需要联网、不需要多模态模型。

## 界面预览

![界面预览](docs/preview.png)

> 截图为示例数据，车牌均为虚拟号段。

## 功能

- **识别（ocr）**：抽帧 → 车牌候选框检测（蓝牌/绿牌，阈值按画面自适应）→ 放大裁剪 → RapidOCR 识别 → 多帧投票，输出车牌、置信度、命中帧数；读不出时自动跳帧深扫直到读出
- **抽帧（extract）**：只输出车牌裁剪图，供人工复核
- **改名（rename）**：按车牌直接改名，**不做任何备份**；同名目标文件直接覆盖，不再跳过
- **图形界面**：表格展示结果，双击可手工改车牌，LOW 项提示人工确认；支持批量添加视频、一键改名、识别完成后自动改名
- **版本与更新**：当前版本 `v1.3.1`，启动自动检查 GitHub Release，有新版弹窗提醒并可一键下载

## 目录结构

```
tools/
  plate_tool.py   # 核心：抽帧 / 车牌检测 / OCR / 改名 / 更新检查（CLI）
  plate_gui.py    # tkinter 图形界面，同时保留命令行直通
plate-rename-video.skill   # 千问办公 skill 包（含 SKILL.md + 脚本）
```

## 版本与更新（OTA）

- 版本号定义在 `tools/plate_tool.py` 的 `__version__`，界面标题与 `--version` 均显示它
- 更新源：GitHub Release（`https://github.com/fu5502/plate-renamer/releases`），无需登录
- 图形界面启动 1.5 秒后静默检查，发现新版弹窗提醒，可选择下载文件与保存位置；下载后手动替换程序目录
- 命令行：`python tools/plate_tool.py update` 打印当前版本、最新版本与可下载附件
- 发版流程：改 `__version__` → 提交推送 → 重新打包 → 在 GitHub 发布同名 tag 的 Release 并上传 zip

## 运行环境

- Python 3.12（onnxruntime 目前没有 3.14 的 wheel）
- 依赖：`opencv-python`、`rapidocr-onnxruntime`

```bash
pip install opencv-python rapidocr-onnxruntime
```

## 命令行用法

```bash
# 首帧识别（读不出会自动跳帧深扫，直到读出车牌）
python tools/plate_tool.py ocr <视频目录或文件> [--out <目录>] [--keep-crops]

# 多帧复核（首帧 + 15%/30%/50%/70%/85% + 尾帧投票）
python tools/plate_tool.py ocr <视频目录> --multi --out <目录>

# 已命名的视频也重新识别并替换（默认跳过）
python tools/plate_tool.py ocr <视频目录> --named replace

# 识别完成后自动改名（不备份、覆盖同名；只改判定为 OK 的，LOW/未识别保持原样）
python tools/plate_tool.py ocr <视频目录> --multi --auto-rename

# 同上，但连 LOW 置信度的也一起改（风险更高）
python tools/plate_tool.py ocr <视频目录> --multi --auto-rename-all

# 只抽帧出图
python tools/plate_tool.py extract <视频目录> [--multi] [--out <目录>]

# 按映射改名（不备份）
python tools/plate_tool.py rename <视频目录> --map map.json [--overwrite]
```

`map.json` 形如：

```json
{"原文件名.mp4": "鄂A123344.mp4"}
```

## 图形界面

```bash
python tools/plate_gui.py
```

界面操作：

- **添加视频**：可「选择文件夹」，也可用「批量添加视频」多选文件（支持多次追加，跨目录也可以）；选完立即铺进工作区显示「待识别」，路径输入框回车也能加载；「清空列表」同时清空工作区
- **识别车牌**：不清空已有行，原行逐条刷新为 OK / LOW / 跳过(已命名)，识别一条显示一条；双击某行可手工修改车牌
- **一键改名（覆盖同名，不备份）**：按表格里的车牌直接改名，不再弹确认框；目标文件已存在时直接覆盖（日志标「覆盖同名文件」）
- **识别完成后自动改名**：勾选后，识别结束立即改名（覆盖同名；只改判定为 OK 的，LOW/未识别保持原样并在表格标「LOW(待确认)」）
- 已命名的视频在表格里标「跳过(已命名)」，日志同步注明；当其他视频识别出相同车牌时，会用新视频覆盖该同名文件

识别结果与裁剪图写入系统临时目录 `Temp\plate_tool_gui`，不污染视频目录。

## 识别策略

- 每帧依次尝试多个候选车牌框（蓝牌 + 新能源绿牌，阈值按画面尺寸自适应），框内读不出再回退整帧放大
- 常规位置没读出车牌时**自动跳帧深扫**，直到读出为止；命中不足 4 帧会继续补帧做交叉验证（最多 90 帧）
- 只接受 7 位（普通牌）或 8 位（新能源牌）结果，过滤漏读字符的残缺结果
- `--keep-crops` 会额外保存候选框图片（含识别失败的帧），便于人工复核

## 已命名视频的处理

文件名本身已是车牌号的视频默认**跳过**，并在日志与 `result.json` 中标记 `skip_named`：

```
鄂A05HY3.mp4    跳过（文件名已是车牌）
```

需要重新识别并替换时用 `--named replace`（或 `--all`），日志会标 `[已命名→重识别]`；
改名时若目标文件已存在，图形界面与 `--auto-rename` 会直接覆盖；`rename` 命令需加 `--overwrite` 才会覆盖。

## 置信度判定

出现以下任一情况标为 `LOW`，建议人工确认后再改名：

- 多帧识别出不同车牌
- 命中帧数 < 2
- 平均置信度 < 0.9

易混字符需特别比对：`0/O`、`6/G`、`1/Y`、`8/B`；中国车牌不使用字母 O 与 I。

## 打包为免安装程序

```bash
pip install pyinstaller
# 固定输出到 dist 并直接覆盖旧产物（-y）；若提示目录被占用，先结束 plate-renamer 进程
pyinstaller --noconsole --onedir -y --name plate-renamer \
  --collect-all rapidocr_onnxruntime --collect-all onnxruntime --collect-all cv2 \
  --distpath dist tools/plate_gui.py
```

产物为 `dist/plate-renamer/`，双击 `plate-renamer.exe` 即用，目标机器无需 Python、无需联网。
分发时必须整个文件夹一起发（`_internal` 目录不可缺）。未签名 exe 首次运行会弹 SmartScreen 警告。
发版时把该文件夹压成 zip 作为 GitHub Release 附件，程序即可通过「检查更新」下载到新版。

## 注意事项

- 竖屏远景视频里车牌可能只占画面宽度 10% 左右，候选框阈值已按画面尺寸自适应；仍读不出时会退化为整帧放大 + 跳帧深扫
- 文件被播放器占用时改名失败（报 `LOCKED`），需关闭占用后重试
- 改名不做备份，且同名目标会被直接覆盖，请确认映射无误后再执行
