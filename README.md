# 镜剧

把 PDF 折叠成一组可拍的画面。

PDF → docling 解析文字 → Claude Opus 4.5 生成结构化分镜 JSON → 渲染为沉浸式暗色站点 → 即梦 AI 自动配图 → 打包成 zip。

## 技术栈

- **后端**：Flask（Python 3.10+）
- **PDF 解析**：docling
- **LLM**：Anthropic Claude Opus 4.5（structured outputs via JSON schema + effort: high）
- **AI 配图**：Volcengine Ark / 即梦 Seedream 系列
- **前端**：原生 HTML/CSS/JS，无构建步骤
- **生成的静态站点**：自包含暗色页面，Noto Serif SC + Cormorant Garamond + Ma Shan Zheng 三套字体，打字机 + 淡入动画，A/B/C 三种布局轮转

## 目录

```
jubensha-platform/
├── app.py                    Flask 路由 + 所有公开函数
├── requirements.txt          flask · anthropic · docling
├── README.md
├── .gitignore
├── templates/
│   └── index.html            单页 UI（镜剧上传 / 进度 / 结果 / 下载）
├── static/
│   ├── uploads/              上传的 PDF（哈希前缀防冲突）
│   └── output/
│       ├── site/             ← build_website() 写在这里
│       │   ├── index.html
│       │   ├── scene-NN.html
│       │   └── images/       ← auto_generate_images() 写在这里
│       ├── result.zip        ← pack_and_download() 输出
│       └── <project_id>/     ← /build-site 路由的每次产物
└── mock_payload.json         无 API key 也能测试 /build-site 的 fixture
```

## 安装

```powershell
cd D:\Claude\project\dui1.1\jubensha-platform
pip install -r requirements.txt
```

## 环境变量

| 变量 | 何时必需 | 默认 | 说明 |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | 调 `/generate` 或 `generate_storyboard()` 时 | — | https://console.anthropic.com/settings/keys |
| `ANTHROPIC_BASE_URL` | 可选 | 官方端点 | 走代理或第三方兼容端点时填,比如 `https://api.your-proxy.example/v1` |
| `ARK_API_KEY` | 调 `auto_generate_images()` 时 | — | 火山方舟控制台 |
| `JIMENG_MODEL_ID` | 可选 | `doubao-seedream-3-0-t2i-250415` | 在你方舟账号下确认可用的 model id |
| `JIMENG_IMAGE_SIZE` | 可选 | `1024x1024` | 也可 `1024x1536`、`2048x2048` 等 |

### PowerShell（当前会话）

```powershell
$env:ANTHROPIC_API_KEY = "sk-ant-api03-..."
$env:ARK_API_KEY = "..."
python app.py
```

### PowerShell（永久）

```powershell
[Environment]::SetEnvironmentVariable("ANTHROPIC_API_KEY", "sk-ant-api03-...", "User")
[Environment]::SetEnvironmentVariable("ARK_API_KEY", "...", "User")
```

设完后**新开一个 PowerShell** 才生效。

### macOS / Linux

```bash
export ANTHROPIC_API_KEY="sk-ant-api03-..."
export ARK_API_KEY="..."
python app.py
```

## 启动

```powershell
python app.py
```

服务跑在 `http://localhost:5000`。debug 模式开启，代码改动自动重载。

## HTTP 路由（前端用）

| 方法 | 路径 | 作用 |
|---|---|---|
| `GET`  | `/`           | 渲染上传页 |
| `POST` | `/upload`     | 接收 PDF，保存到 `static/uploads/`，返回 `file_id` |
| `POST` | `/generate`   | docling 解析 + Claude 调用，返回分镜 JSON 与 `project_id` |
| `POST` | `/build-site` | 按 `project_id` 渲染静态站点并打 zip，返回下载链接 |

前端按 `/upload → /generate → /build-site` 串行调用，进度条实时更新。

## Python API（脚本里直接用）

| 函数 | 作用 |
|---|---|
| `generate_storyboard(text, scene_count, style)` | 剧本文字 → 分镜数组（5 字段：scene_name / plot / characters / emotion / image_prompt） |
| `auto_generate_images(scenes)` | 调 Ark 文生图 API，把每个 scene 的 `image_prompt` 渲染成图片，存到 `static/output/site/images/scene-NN.<ext>` |
| `build_website(scenes, style)` | 把分镜渲染成多页 HTML 站点到 `static/output/site/`（不会清掉 `images/` 子目录） |
| `pack_and_download(site_folder)` | 把站点目录打包到 `static/output/result.zip`，返回 `/static/output/result.zip` |

### 端到端用法

```python
from app import generate_storyboard, auto_generate_images, build_website, pack_and_download

# 1. 文字 → 分镜
scenes = generate_storyboard(pdf_text, scene_count=12, style="cyberpunk")

# 2. 分镜 → AI 配图（顺序很关键：先生成图，再渲染 HTML）
img_results = auto_generate_images(scenes)
# 失败的会在 result["error"] 里；成功的在 result["path"]

# 3. 渲染站点（会自动检测 images/scene-NN.* 并嵌入 <img>）
site_dir = build_website(scenes, "cyberpunk")

# 4. 打包
print(pack_and_download(site_dir))   # /static/output/result.zip
```

如果想跳过图片只看 HTML，省略第 2 步。`build_website` 会自动渲染 Image Placeholder 占位框。

## 风格选项

`style` 参数支持以下 key（也接受任意字符串当 label 用）：

| key | label | image_prompt 风格描述符 |
|---|---|---|
| `modern_mystery` | 现代悬疑 | cinematic noir, cold steel-blue palette, urban night, 35mm film grain |
| `republican` | 民国风情 | 1930s Shanghai, sepia tones, art deco, period costume |
| `wuxia` | 古风武侠 | ancient Chinese landscape, ink-wash, flowing silk robes, mountain mist |
| `cyberpunk` | 赛博朋克 | neon-soaked dystopia, holographic interfaces, rain-slick streets, Blade Runner |
| `campus` | 校园青春 | warm summer afternoon, sunlit classroom, soft pastel, 90s film stock |
| `noir` | 黑色电影 | high-contrast B&W, venetian blind shadows, smoke, 1940s pulp |

## 输出说明

- `static/output/site/`：`build_website()` 的固定目录。每次重渲染会清空 `*.html` 但**保留 `images/`**，所以图片生成与 HTML 重渲染顺序可以解耦。
- `static/output/site/images/scene-NN.<ext>`：AI 配图。`scene_html` 会自动检测并嵌入 `<img>`，找不到就回退到 placeholder。
- `static/output/result.zip`：`pack_and_download()` 输出。**只打包 `site_folder` 内的内容**（不含上层路径），解压即可独立运行。
- `static/output/<project_id>/`：`/build-site` 路由的产物，每次调用一个新 uuid 目录。前端用的就是这条路径。

## 注意事项

- **PDF 上限 50 MB**。docling 解析过长文本会截断到前 80,000 字符。
- **首次启动较慢**：docling 第一次调用会下载 OCR / layout 模型。
- **成本**：Claude Opus 4.5 input $5/M、output $25/M。一次 12 场景生成约 8K–15K input、3K–8K output。Ark 文生图按图计费，参考火山方舟价目。
- **生成耗时**：分镜 1–3 分钟；配图每张 5–30 秒，20 张约 2–10 分钟（顺序调用，未并发）。
- **`static/uploads/` 和 `static/output/` 已在 `.gitignore`**，不会进版本控制。

## 故障排查

| 现象 | 原因 / 修法 |
|---|---|
| `ModuleNotFoundError: No module named 'anthropic'` | `pip install anthropic` |
| `anthropic.AuthenticationError` | `ANTHROPIC_API_KEY` 没设或拼错。`echo $env:ANTHROPIC_API_KEY` 验证 |
| `RuntimeError: ARK_API_KEY 未设置` | 同上，但是是火山方舟的 key |
| `Ark HTTP 404: model not found` | `JIMENG_MODEL_ID` 默认值不一定匹配你的账号，去方舟控制台拿当前可用 model id |
| 生成的场景数比要求的少 | Claude 偶尔会少一两个；可在 prompt 里强化「严格 N 个，不允许多也不允许少」 |
| docling 启动慢但没报错 | 首次下载模型权重，留点耐心 |
| `mock_payload.json` 测试通不过 | 那个 fixture 用的是赛博朋克 8 场景。可直接 `curl -X POST /build-site -d @mock_payload.json` 测渲染（不需要 API key） |

## 无 API key 也能做的事

- 上传 PDF（`/upload`）—— 纯 IO，不需要 key
- 用 `mock_payload.json` 测试 `/build-site` 渲染管线
- 用 `mock_payload.json` 测试 `build_website()` + `pack_and_download()` Python API
- 看暗色样品站的视觉效果

需要 API key 才能做的事：

- `/generate`（需要 `ANTHROPIC_API_KEY`）
- `auto_generate_images()`（需要 `ARK_API_KEY`）
