[English](README.md) | [简体中文](README.zh-CN.md)

# ES MinerU Batch

把 PDF / Word / PPT / Excel / 图片 / HTML 拖进窗口，自动转成 Markdown（基于 MinerU 精准解析 API）。

**下载：** 到 [Releases 页面](https://github.com/ReedLiner/ES-MinerU_Batch/releases/latest)，拉本页最下方 **Assets** 里的 `ES.MinerU.Batch-1.3.1.exe`，免安装、双击即用。

> 首次运行如遇蓝色提示「Windows 已保护你的电脑」（因为程序没有做代码签名），点 **更多信息 → 仍要运行** 即可打开。

## 使用者（拿到 exe 的人）

1. 双击 `ES MinerU Batch.exe`（无需安装任何东西）。窗口边缘可自由拖拽缩放；重复启动会提示"已在运行"。
2. 首次打开会要求填 Key：去 https://mineru.net/apiManage 登录并生成 API Key，粘贴保存。
3. 拖入文件或文件夹：
   - 单个文件 → 在同目录生成同名 `.md`。
   - 文件夹 → 在源文件夹旁边自动新建「文件夹名（MinerU）」文件夹（如 `Downloads\香港法律` → `Downloads\香港法律（MinerU）`），在里面生成整批 `.md`（子文件夹结构保留，不支持的文件自动跳过）。
4. 超过 200 页的 PDF 会自动分段转换后合并成一个 `.md`；中途失败重试会从断点续跑。
5. 「排队中」的任务可点「取消」（尚未提交给 MinerU，不消耗额度）；「转换中」的任务可点「放弃」——注意：已提交的部分 MinerU 服务端可能仍会完成转换并消耗额度，已完成的分段会保留、重试可续跑。
   - 想一次性收手，点右下角「**全部停止**」：中断当前转换，其余排队任务一律不再提交。
   - 文件名过长时 MinerU 会拒绝（限制 128 字符），此时程序会自动改为逐个转换，只让该文件失败并提示"请改短文件名"。
   - 转换过程中任务行会显示 MinerU 回传的真实进度（如「已解析 40/120 页」，批量时显示「已完成 1/3 个文件」），长文档不再像卡死。
6. 转换结果随手可达：任务行右侧「打开」按钮、双击任务行可打开输出文件夹；全部完成后会弹系统通知，并可按设置自动打开输出文件夹。
7. 除了拖拽，也可以用「选择文件… / 选择文件夹…」按钮；还支持命令行：`ES MinerU Batch.exe a.pdf D:\资料`。
8. 在「⚙ 设置」里可以调整：
   - **启用 OCR**：扫描版 PDF / 图片文字识别需要勾选（默认关闭）。
   - **文档语言**：中英文（默认）/ 中英文服务版（支持繁体、手写体）/ 英文 / 繁体中文 / 日文 / 韩文 / 拉丁语系 / 西里尔语系 / 东斯拉夫语系 / 阿拉伯语系 / 希腊文 / 泰文。
   - **输出目录**：留空则输出到源文件旁（文件夹 → 同级「同名（MinerU）」目录）；也可指定统一的输出目录。
   - **同名输出自动加序号**：开启后生成 `a.md`、`a(1).md`，不再互相覆盖。
   - **额外输出格式**：除 Markdown 外，同时在 `.md` 旁边生成 Word（`.docx`）、网页（`.html`）、LaTeX（`.tex`）。默认关闭——官方未说明这些格式是否额外占额度。超过 200 页、需要分段转换的 PDF 只出 Markdown（分段产物无法合并成一个 Word）。**若目标位置已有同名文件（很可能是你自己的文件），程序不会覆盖，只会在该任务里提示一句。**
   - **批量提速**：一次最多 50 个文件一起提交（默认开启），速度更快；超过 200 页的 PDF 与 HTML 仍逐个转换。程序会自动避开官方「每分钟最多 50 个」的申请上限，需要等待时任务行会显示「MinerU 限流保护…」。
   - **全部完成后自动打开输出文件夹**。
   - **打开日志**：日志在 `%LOCALAPPDATA%\ES MinerU Batch\app.log`，只记录任务与错误摘要；不记录 API Key，结果链接中的签名参数也会自动脱敏后才会写入。
   - 配置保存在 `%APPDATA%\MinerUBatch\config.json`（Key 经 Windows 加密存储，仅本机当前用户可解密）。

注意：每个人需要自己的 Key；每天有用量额度；单个文件不能超过 200MB。

## 开发者

```bash
python -m venv .venv
source .venv/Scripts/activate   # Windows Git Bash
pip install -r requirements-dev.txt
python -m pytest tests/         # 运行测试
python -m app.main              # 启动程序
```

打包：`packaging\build.bat`（或手动跑其中的 pyinstaller 命令），产物在 `dist\ES MinerU Batch.exe`。

## 设计文档

见 `docs/superpowers/specs/2026-09-08-mineru-batch-design.md`。
