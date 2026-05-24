import html
import json
import logging
import os
import re
import shutil
import uuid
import zipfile

from flask import Flask, jsonify, render_template, request, url_for
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50 MB
logging.basicConfig(level=logging.INFO)
app.logger.setLevel(logging.INFO)


@app.errorhandler(413)
def _too_large(_):
    # Flask's default handler returns HTML; the frontend expects JSON.
    return jsonify({"ok": False, "error": "文件超过 50MB 上限"}), 413


@app.errorhandler(404)
def _not_found(e):
    if request.path.startswith("/api") or request.is_json:
        return jsonify({"ok": False, "error": "路径不存在"}), 404
    return e, 404

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "static", "uploads")
OUTPUT_DIR = os.path.join(BASE_DIR, "static", "output")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)


# Lazy singletons
_anthropic_client = None
_docling_converter = None


def get_anthropic_client():
    global _anthropic_client
    if _anthropic_client is None:
        try:
            import anthropic
        except ImportError as exc:
            raise RuntimeError("anthropic package is not installed") from exc
        api_key = os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not configured")
        base_url = os.environ.get("ANTHROPIC_BASE_URL")
        if base_url:
            _anthropic_client = anthropic.Anthropic(api_key=api_key, base_url=base_url)
        else:
            _anthropic_client = anthropic.Anthropic(api_key=api_key)
    return _anthropic_client


def get_docling_converter():
    global _docling_converter
    if _docling_converter is None:
        from docling.document_converter import DocumentConverter
        _docling_converter = DocumentConverter()
    return _docling_converter


def _load_demo_scenes():
    mock_path = os.path.join(BASE_DIR, "mock_payload.json")
    with open(mock_path, "r", encoding="utf-8") as f:
        payload = json.load(f)
    scenes = payload.get("data", {}).get("scenes")
    if not isinstance(scenes, list) or not scenes:
        raise RuntimeError("mock_payload.json is missing data.scenes")
    return scenes


def _save_generation_payload(scenes, style, demo):
    style_label = STYLE_NAMES.get(style, style)
    project_id = uuid.uuid4().hex
    project_dir = os.path.join(OUTPUT_DIR, project_id)
    os.makedirs(project_dir, exist_ok=True)

    payload = {
        "scenes": scenes,
        "style": style,
        "style_label": style_label,
        "demo": demo,
    }
    scenes_path = os.path.join(project_dir, "scenes.json")
    with open(scenes_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    app.logger.info(
        "/generate project_id=%s demo=%s scenes=%s scenes_json=%s",
        project_id,
        demo,
        len(scenes),
        scenes_path,
    )
    return project_id, style_label


def _generate_success_response(scenes, style, demo=False):
    project_id, style_label = _save_generation_payload(scenes, style, demo)
    return jsonify({
        "ok": True,
        "project_id": project_id,
        "scenes": scenes,
        "style": style,
        "style_label": style_label,
        "demo": demo,
    })


def _generate_fallback_response(style, reason):
    app.logger.warning("/generate fallback=true reason=%s", reason)
    try:
        scenes = _load_demo_scenes()
        scenes = _normalize_scenes_for_response(scenes, style)
    except Exception:
        app.logger.exception("/generate fallback failed while reading mock_payload.json")
        return jsonify({"ok": False, "error": "Demo payload is unavailable"}), 500
    return _generate_success_response(scenes, style, demo=True)


STYLE_NAMES = {
    "modern_mystery": "现代悬疑",
    "republican":     "民国风情",
    "wuxia":          "古风武侠",
    "cyberpunk":      "赛博朋克",
    "campus":         "校园青春",
    "noir":           "黑色电影",
}


IMAGE_STYLE_DESCRIPTORS = {
    "modern_mystery": "cinematic noir, cold steel-blue palette, urban night, shallow depth of field, 35mm film grain",
    "republican":     "1930s Shanghai, sepia tones, art deco interiors, period costume, soft tungsten lighting",
    "wuxia":          "ancient Chinese landscape, ink-wash aesthetic, flowing silk robes, mountain mist, golden hour",
    "cyberpunk":      "neon-soaked dystopia, holographic interfaces, rain-slick streets, magenta and cyan, Blade Runner aesthetic",
    "campus":         "warm summer afternoon, sunlit classroom, soft pastel palette, 90s film stock",
    "noir":           "high-contrast black and white, venetian blind shadows, cigarette smoke, fedora silhouettes, 1940s pulp",
}


# ---------- Storyboard helper (Opus 4.5) -----------------------------------

STORYBOARD_SCHEMA = {
    "type": "object",
    "properties": {
        "scenes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title":        {"type": "string", "description": "5-12 个汉字的场景标题"},
                    "characters":   {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "本场出现的角色姓名列表",
                    },
                    "mood":         {"type": "string", "description": "一个词或短语描述情绪/氛围"},
                    "summary":      {"type": "string", "description": "80-160 字的这一幕剧情简介"},
                    "interactions": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string"},
                                "type": {"type": "string", "enum": ["inner_monologue", "atmosphere", "choice"]},
                                "content": {"type": "string"},
                            },
                            "required": ["label", "type", "content"],
                            "additionalProperties": False,
                        },
                        "description": "2-3 个当前页展开的轻量互动项",
                    },
                    "image_prompt": {"type": "string", "description": "可选，纯英文视觉提示词"},
                },
                "required": ["title", "characters", "mood", "summary", "interactions"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["scenes"],
    "additionalProperties": False,
}


STYLE_GENERATION_GUIDES = {
    "modern_mystery": "悬疑、紧张、冷峻，强调隐秘关系、压力、危险感与克制的推进。",
    "campus": "明亮、暧昧、成长、青春感，强调关系变化、未说出口的话与日常里的转折。",
    "wuxia": "江湖、师门、抉择、侠义，强调门派关系、恩义冲突、个人信念与行动代价。",
    "republican": "旧时代、家族、报馆、雨巷、命运感，强调时代压力、家族牵连与人物选择。",
    "noir": "雨夜、阴影、侦探感，强调暧昧动机、冷硬对白、城市夜色和道德灰度。",
    "cyberpunk": "霓虹、公司、义体、数据、底层城市，强调技术压迫、身份裂缝与都市边缘感。",
}


STORYBOARD_SYSTEM_PROMPT = """你是一位专业互动剧本结构师。你的任务是把用户提供的 PDF 文本改写为可交互网页使用的 scenes JSON。

硬性输出规则：
1. 只输出 JSON，不要输出 Markdown，不要输出解释，不要使用 ``` 包裹。
2. 输出必须是一个 JSON 对象，顶层只有 scenes 字段。
3. scenes 数组长度必须严格等于用户指定的 scene_count。
4. 每个 scene 必须包含：
   - title: 场景标题，5-12 个汉字
   - characters: 本场出现的角色名数组
   - mood: 情绪/氛围，短词或短语
   - summary: 这一幕剧情简介，80-160 个汉字
   - interactions: 2-3 个互动项
5. 每个 interaction 必须包含：
   - label: 适合按钮显示的短文案
   - type: 只能是 inner_monologue / atmosphere / choice
   - content: 点击后展开的内容，40-100 个汉字
6. 如果原文信息不足，可以合理二创，但必须围绕 PDF 内容，不要生成和 PDF 完全无关的内容。
7. 不要使用“线索、调查、真相、嫌疑人”等悬疑专属词，除非用户选择的是悬疑/黑色电影风格或 PDF 内容本身明确是悬疑。"""


def generate_storyboard(text, scene_count, style):
    """Convert uploaded PDF text into normalized interactive scenes via Claude."""
    client = get_anthropic_client()

    style_label = STYLE_NAMES.get(style, style)
    image_style = IMAGE_STYLE_DESCRIPTORS.get(style, "cinematic, photorealistic")
    style_guide = STYLE_GENERATION_GUIDES.get(style, "通用剧情风格，强调人物关系、情绪推进和场景转折。")
    model = os.environ.get("ANTHROPIC_MODEL", "claude-opus-4-5")

    user_content = (
        f"【风格】{style_label}\n"
        f"【风格执行方向】{style_guide}\n"
        f"【场景数量】严格生成 {scene_count} 个 scenes\n"
        f"【可选视觉提示词方向】{image_style}\n\n"
        "【JSON 格式示例】\n"
        '{"scenes":[{"title":"场景标题","characters":["角色1"],"mood":"情绪氛围","summary":"这一幕剧情简介","interactions":[{"label":"查看角色内心","type":"inner_monologue","content":"点击后展开的内容"},{"label":"观察此刻氛围","type":"atmosphere","content":"点击后展开的内容"},{"label":"推进下一步","type":"choice","content":"点击后展开的内容"}]}]}\n\n'
        f"【PDF 提取文本】\n{text}"
    )

    app.logger.info("/generate real_ai_call=true model=%s style=%s scene_count=%s", model, style, scene_count)
    response = client.messages.create(
        model=model,
        max_tokens=12000,
        temperature=0.35,
        system=STORYBOARD_SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_content}],
    )

    raw = _anthropic_response_text(response)
    app.logger.info("/generate ai_response_success=true chars=%s", len(raw))
    payload = _parse_storyboard_json(raw)
    app.logger.info("/generate json_parse_success=true")
    return _normalize_generated_scenes(payload, scene_count, style)


def _anthropic_response_text(response):
    parts = []
    for block in getattr(response, "content", []) or []:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
        elif isinstance(block, dict) and block.get("text"):
            parts.append(block["text"])
    raw = "\n".join(parts).strip()
    if not raw:
        raise ValueError("Anthropic response contained no text")
    return raw


def _parse_storyboard_json(raw):
    cleaned = _strip_json_fences(raw)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        extracted = _extract_first_json_object(cleaned)
        return json.loads(extracted)


def _strip_json_fences(text):
    text = str(text or "").strip()
    text = re.sub(r"^\s*```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```\s*$", "", text)
    return text.strip()


def _extract_first_json_object(text):
    start = text.find("{")
    if start < 0:
        raise json.JSONDecodeError("No JSON object found", text, 0)

    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]

    raise json.JSONDecodeError("Unclosed JSON object", text, start)


def _normalize_generated_scenes(payload, scene_count, style):
    if isinstance(payload, list):
        scenes = payload
    elif isinstance(payload, dict):
        scenes = payload.get("scenes")
    else:
        scenes = None

    if not isinstance(scenes, list):
        raise ValueError("Generated JSON missing scenes array")
    if len(scenes) != scene_count:
        raise ValueError(f"Generated scene count mismatch: expected {scene_count}, got {len(scenes)}")

    theme_class = _theme_class(STYLE_NAMES.get(style, style))
    normalized = [
        _normalize_scene(scene, i, style, theme_class)
        for i, scene in enumerate(scenes, start=1)
    ]
    app.logger.info("/generate normalized_scenes=%s", len(normalized))
    return normalized


def _normalize_scenes_for_response(scenes, style):
    if not isinstance(scenes, list):
        raise ValueError("Scenes must be a list")
    theme_class = _theme_class(STYLE_NAMES.get(style, style))
    return [
        _normalize_scene(scene, i, style, theme_class)
        for i, scene in enumerate(scenes, start=1)
    ]


def _normalize_scene(scene, index, style, theme_class):
    if not isinstance(scene, dict):
        raise ValueError(f"Scene {index} is not an object")

    title = str(scene.get("title") or scene.get("scene_name") or f"第{index}幕").strip()
    summary = str(scene.get("summary") or scene.get("plot") or "").strip()
    mood = str(scene.get("mood") or scene.get("emotion") or "微妙").strip()
    characters = scene.get("characters") or []
    if isinstance(characters, str):
        characters = [characters]
    if not isinstance(characters, list):
        characters = []
    characters = [str(c).strip() for c in characters if str(c).strip()]

    if not title or not summary:
        raise ValueError(f"Scene {index} missing title or summary")

    normalized = {
        "title": title,
        "scene_name": title,
        "characters": characters,
        "mood": mood,
        "emotion": mood,
        "summary": summary,
        "plot": summary,
        "interactions": _normalize_interactions(scene.get("interactions")),
        "image_prompt": str(scene.get("image_prompt") or _default_image_prompt(title, style)).strip(),
    }
    if not normalized["interactions"]:
        normalized["interactions"] = _default_interactions(normalized, theme_class)
    return normalized


def _normalize_interactions(interactions):
    if not isinstance(interactions, list):
        return []
    normalized = []
    allowed_types = {"inner_monologue", "atmosphere", "choice"}
    for item in interactions[:3]:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        content = str(item.get("content") or "").strip()
        item_type = str(item.get("type") or "choice").strip()
        if item_type not in allowed_types:
            item_type = "choice"
        if label and content:
            normalized.append({"label": label, "type": item_type, "content": content})
    return normalized


def _default_image_prompt(title, style):
    descriptor = IMAGE_STYLE_DESCRIPTORS.get(style, "cinematic, photorealistic")
    return f"{title}, cinematic scene, atmospheric composition, expressive characters, {descriptor}"


# ---------- Routes ---------------------------------------------------------


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/upload", methods=["POST"])
def upload():
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "请选择一个 PDF 文件"}), 400

    file = request.files["file"]
    if not file.filename or not file.filename.lower().endswith(".pdf"):
        return jsonify({"ok": False, "error": "只接受 PDF 格式"}), 400

    file_id = uuid.uuid4().hex
    safe_name = secure_filename(file.filename) or "upload.pdf"
    stored_name = f"{file_id}_{safe_name}"
    save_path = os.path.join(UPLOAD_DIR, stored_name)
    file.save(save_path)
    app.logger.info("/upload success file_id=%s filename=%s path=%s", stored_name, safe_name, save_path)

    return jsonify({
        "ok": True,
        "file_id": stored_name,
        "filename": safe_name,
        "url": url_for("static", filename=f"uploads/{stored_name}"),
    })


@app.route("/generate", methods=["POST"])
def generate():
    data = request.get_json(silent=True) or request.form
    file_id = data.get("file_id")
    style = data.get("style", "modern_mystery")
    try:
        scene_count = int(data.get("scenes", 12))
    except (TypeError, ValueError):
        scene_count = 12
    scene_count = max(8, min(20, scene_count))

    if not file_id:
        return jsonify({"ok": False, "error": "请先上传文件"}), 400

    pdf_path = os.path.join(UPLOAD_DIR, file_id)
    demo_mode = os.environ.get("JINGJU_DEMO_MODE") == "1"
    api_key_set = bool(os.environ.get("ANTHROPIC_API_KEY"))
    app.logger.info(
        "/generate start file_id=%s style=%s scene_count=%s demo_mode=%s api_key_set=%s",
        file_id,
        style,
        scene_count,
        demo_mode,
        api_key_set,
    )

    if demo_mode:
        app.logger.info("/generate demo mode active; skipping docling and Anthropic")
        return _generate_fallback_response(style, "JINGJU_DEMO_MODE=1")

    if not api_key_set:
        app.logger.info("/generate demo mode active because ANTHROPIC_API_KEY is missing")
        return _generate_fallback_response(style, "ANTHROPIC_API_KEY missing")
    if not os.path.exists(pdf_path):
        return jsonify({"ok": False, "error": "上传的文件已失效,请重新上传"}), 404

    try:
        converter = get_docling_converter()
        result = converter.convert(pdf_path)
        text = result.document.export_to_markdown() or ""
    except Exception as e:
        app.logger.exception("PDF parse failed")
        app.logger.warning("/generate fallback=true reason=docling parse failed file_id=%s", file_id)
        return _generate_fallback_response(style, "docling parse failed")

    app.logger.info("/generate pdf_text_length=%s file_id=%s", len(text), file_id)
    if not text.strip():
        app.logger.warning("/generate fallback=true reason=empty pdf text file_id=%s", file_id)
        return _generate_fallback_response(style, "empty PDF text")

    MAX_CHARS = 80000
    if len(text) > MAX_CHARS:
        app.logger.info("/generate pdf_text_truncated from=%s to=%s file_id=%s", len(text), MAX_CHARS, file_id)
        text = text[:MAX_CHARS]

    try:
        import anthropic  # noqa: F401 - verifies the optional SDK inside the guarded path.
        app.logger.info("/generate calling_real_ai=true file_id=%s", file_id)
        scenes = generate_storyboard(text, scene_count, style)
    except json.JSONDecodeError as e:
        app.logger.exception("/generate json_parse_success=false file_id=%s", file_id)
        return _generate_fallback_response(style, f"storyboard JSON parse failed: {type(e).__name__}")
    except Exception as e:
        app.logger.exception("/generate Anthropic/storyboard failed; using fallback file_id=%s", file_id)
        return _generate_fallback_response(style, f"storyboard generation failed: {type(e).__name__}")

    app.logger.info("/generate fallback=false file_id=%s", file_id)
    return _generate_success_response(scenes, style, demo=False)


@app.route("/build-site", methods=["POST"])
def build_site():
    body = request.get_json(silent=True) or {}
    project_id = body.get("project_id")
    data = body.get("data")

    project_dir = None
    if project_id:
        candidate = os.path.join(OUTPUT_DIR, project_id)
        scenes_path = os.path.join(candidate, "scenes.json")
        if os.path.exists(scenes_path):
            with open(scenes_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            project_dir = candidate

    if not project_dir and data:
        project_id = uuid.uuid4().hex
        project_dir = os.path.join(OUTPUT_DIR, project_id)
        os.makedirs(project_dir, exist_ok=True)
        with open(os.path.join(project_dir, "scenes.json"), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)

    if not data or not project_dir:
        return jsonify({"ok": False, "error": "请先完成生成步骤"}), 400

    if isinstance(data, list):
        scenes = data
        style_label = ""
    else:
        scenes = data.get("scenes", [])
        style_label = data.get("style_label") or STYLE_NAMES.get(data.get("style", ""), "")

    site_dir = os.path.join(project_dir, "site")
    os.makedirs(site_dir, exist_ok=True)
    _render_site(scenes, style_label, site_dir)

    zip_path = os.path.join(project_dir, f"{project_id}.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(site_dir):
            for name in files:
                full = os.path.join(root, name)
                rel = os.path.relpath(full, site_dir)
                zf.write(full, rel)

    return jsonify({
        "ok": True,
        "project_id":   project_id,
        "download_url": url_for("static", filename=f"output/{project_id}/{project_id}.zip"),
        "preview_url":  url_for("static", filename=f"output/{project_id}/site/index.html"),
    })


# ---------- Static-site renderer -------------------------------------------


def _h(text):
    return html.escape(str(text or ""), quote=True)


def _render_site(scenes, style_label, site_dir):
    theme_class = _theme_class(style_label)
    total_interactions = sum(len(_scene_interactions(scene, theme_class)) for scene in scenes)

    with open(os.path.join(site_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(_build_index_html(scenes, style_label, theme_class))

    for i, scene in enumerate(scenes, start=1):
        path = os.path.join(site_dir, f"scene-{i:02d}.html")
        with open(path, "w", encoding="utf-8") as f:
            f.write(_build_scene_html(i, scene, style_label, len(scenes), site_dir, total_interactions, theme_class))


def _aggregate_characters(scenes):
    """Map character name -> list of 1-indexed scene numbers where they appear,
    ordered by appearance count desc, then first-appearance asc."""
    char_map = {}
    for i, scene in enumerate(scenes, start=1):
        for c in scene.get("characters", []):
            char_map.setdefault(c, []).append(i)
    return sorted(char_map.items(), key=lambda kv: (-len(kv[1]), kv[1][0]))


def _scene_title(scene):
    return scene.get("scene_name") or scene.get("title") or "这一幕"


def _scene_summary(scene):
    return scene.get("plot") or scene.get("summary") or scene.get("description") or ""


def _scene_mood(scene):
    return scene.get("emotion") or scene.get("mood") or "微妙"


def _scene_characters(scene):
    characters = scene.get("characters", [])
    if isinstance(characters, str):
        characters = [characters]
    if not isinstance(characters, list):
        return []
    return [str(c) for c in characters if str(c).strip()]


def _short_text(text, limit=88):
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


def _theme_class(style_label):
    text = str(style_label or "").lower()
    if any(key in text for key in ("cyberpunk", "赛博朋克", "赛博", "cyber")):
        return "theme-cyberpunk"
    if any(key in text for key in ("noir", "黑色电影", "黑色")):
        return "theme-noir"
    if any(key in text for key in ("modern", "mystery", "suspense", "现代悬疑", "悬疑", "犯罪", "权谋")):
        return "theme-suspense"
    if any(key in text for key in ("romance", "青春恋爱", "恋爱", "校园", "campus", "青春", "治愈")):
        return "theme-romance"
    if any(key in text for key in ("wuxia", "古风武侠", "古风", "武侠", "江湖", "仙侠")):
        return "theme-wuxia"
    if any(key in text for key in ("republic", "republican", "民国风情", "民国", "旧上海")):
        return "theme-republic"
    if any(key in text for key in ("comedy", "喜剧", "轻喜剧", "搞笑")):
        return "theme-comedy"
    return "theme-neutral"


def _default_interaction_labels(theme_class):
    labels = {
        "theme-romance": ("查看没说出口的话", "靠近这一刻", "回忆刚刚的眼神"),
        "theme-suspense": ("观察异常细节", "追问角色反应", "推进下一步"),
        "theme-noir": ("观察光影变化", "听见沉默对白", "走向下一场"),
        "theme-cyberpunk": ("读取内心噪声", "观察数据氛围", "继续连接"),
        "theme-wuxia": ("听见心中执念", "观察江湖局势", "作出抉择"),
        "theme-republic": ("查看旧日回声", "观察时代氛围", "继续这一幕"),
        "theme-comedy": ("触发尴尬瞬间", "看看角色反应", "让场面继续失控"),
        "theme-neutral": ("查看角色内心", "观察此刻氛围", "推进下一步"),
    }
    return labels.get(theme_class, labels["theme-neutral"])


def _default_interactions(scene, theme_class="theme-neutral"):
    title = _scene_title(scene)
    summary = _scene_summary(scene)
    mood = _scene_mood(scene)
    characters = _scene_characters(scene)
    character_text = "、".join(characters[:3]) if characters else "场中的人物"
    summary_hint = _short_text(summary, 74) or f"{title}正在把故事推向新的节奏。"
    label_inner, label_atmosphere, label_next = _default_interaction_labels(theme_class)

    return [
        {
            "label": label_inner,
            "type": "角色感受",
            "content": f"{character_text}在这一刻都有没有说出口的念头。表面动作很轻，但选择、关系和期待正在悄悄改变。",
        },
        {
            "label": label_atmosphere,
            "type": "场景氛围",
            "content": f"这一幕的基调是“{mood}”。留意人物之间的距离、停顿和环境细节，它们让故事的情绪慢慢聚拢。",
        },
        {
            "label": label_next,
            "type": "故事推进",
            "content": f"带着“{summary_hint}”继续往前，下一幕会承接这里的情绪、关系或未完成的动作。",
        },
    ]


def _scene_interactions(scene, theme_class="theme-neutral"):
    interactions = scene.get("interactions")
    normalized = []
    if isinstance(interactions, list):
        for item in interactions:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            content = str(item.get("content") or "").strip()
            if not label or not content:
                continue
            normalized.append({
                "label": label,
                "type": str(item.get("type") or "互动选择").strip() or "互动选择",
                "content": content,
            })
    return normalized or _default_interactions(scene, theme_class)


def _json_attr(data):
    return _h(json.dumps(data, ensure_ascii=False))


def _build_index_html(scenes, style_label, theme_class):
    # Story outline: each scene as a clickable row with name + plot preview
    outline_rows = ""
    for i, s in enumerate(scenes, start=1):
        delay = min((i - 1) * 0.06, 1.0)
        plot_preview = s.get("plot", "")
        if len(plot_preview) > 78:
            plot_preview = plot_preview[:78] + "…"
        outline_rows += f"""
          <a class="outline-row fade-up" href="scene-{i:02d}.html" style="animation-delay: {delay:.2f}s">
            <div class="outline-num">{i:02d}</div>
            <div class="outline-body">
              <div class="outline-title">{_h(s.get("scene_name"))}</div>
              <div class="outline-plot">{_h(plot_preview)}</div>
            </div>
            <div class="outline-arrow">→</div>
          </a>
        """

    # Cast list: characters across all scenes, with clickable scene refs
    cast_cards = ""
    for k, (name, appearances) in enumerate(_aggregate_characters(scenes)):
        delay = min(k * 0.07, 0.9)
        refs = "".join(
            f'<a class="scene-ref" href="scene-{idx:02d}.html">{idx:02d}</a>'
            for idx in appearances
        )
        cast_cards += f"""
          <div class="cast-card fade-up" style="animation-delay: {delay:.2f}s">
            <div class="cast-name">{_h(name)}</div>
            <div class="cast-meta">出现 {len(appearances)} 场</div>
            <div class="cast-refs">{refs}</div>
          </div>
        """

    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_h(style_label)} · 镜剧</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Noto+Serif+SC:wght@400;500;600;700&family=Cormorant+Garamond:ital,wght@0,400;0,500;0,600;1,400;1,500&family=Ma+Shan+Zheng&display=swap" rel="stylesheet">
<style>{_SITE_CSS}</style></head>
<body class="{theme_class}">
<div class="grain"></div>
<main class="wrap">
  <header class="brand-bar fade-in">
    <div class="brand-mark">
      <span class="brand-glyph" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round">
          <rect x="3" y="3" width="18" height="18" rx="2"/>
          <rect x="9" y="9" width="6" height="6" rx="0.5"/>
        </svg>
      </span>
      <span class="brand-cn">镜剧</span>
    </div>
    <div class="meta-pill"><span class="meta-dot"></span>{_h(style_label)} · {len(scenes)} 个场景</div>
  </header>

  <section class="hero">
    <div class="chapter fade-in delay-1">Chapter 00 · Cover</div>
    <h1 class="fade-in delay-2">{_h(style_label)}<span class="hero-sub">分镜</span></h1>
    <p class="quote fade-in delay-3">「{len(scenes)} 个画面，拼成一个故事。」</p>
  </section>

  <section class="progress-panel fade-in delay-4" data-total-scenes="{len(scenes)}">
    <div class="progress-item">
      <div class="progress-label">已体验场景数</div>
      <div class="progress-value" id="progressScenes">0 / {len(scenes)}</div>
    </div>
    <div class="progress-item">
      <div class="progress-label">已触发互动数</div>
      <div class="progress-value" id="progressInteractions">0</div>
    </div>
    <div class="progress-item progress-wide">
      <div class="progress-label">当前故事进度</div>
      <div class="progress-track"><span id="progressBar"></span></div>
      <div class="progress-note" id="progressNote">尚未开始</div>
    </div>
  </section>

  <section class="content-section">
    <div class="section-header fade-in">
      <div class="section-label">Story</div>
      <div class="section-title">剧情介绍</div>
      <div class="section-rule"></div>
    </div>
    <div class="story-outline">{outline_rows}</div>
  </section>

  <section class="content-section">
    <div class="section-header fade-in">
      <div class="section-label">Cast</div>
      <div class="section-title">人物列表</div>
      <div class="section-rule"></div>
    </div>
    <div class="cast-grid">{cast_cards}</div>
  </section>

  <div class="enter-cta fade-in">
    <a class="enter-btn" href="scene-01.html">
      <span class="enter-label">Enter</span>
      <span class="enter-cn">进入剧本</span>
      <span class="enter-arrow">→</span>
    </a>
  </div>

  <footer class="footer fade-in">
    <span>镜剧</span>
    <span class="sep">·</span>
    <span>Mirror · Play · Storyboard</span>
  </footer>
</main>
<script>{_INDEX_JS}</script>
</body></html>"""


def _build_scene_html(idx, scene, style_label, total, site_dir=None, total_interactions=0, theme_class="theme-neutral"):
    layout_variant = ["A", "B", "C"][(idx - 1) % 3]

    chars_html = "".join(
        f'<span class="chip">{_h(c)}</span>'
        for c in _scene_characters(scene)
    )

    prev_link = (
        f'<a class="nav-link" href="scene-{idx-1:02d}.html"><span class="nav-arrow">←</span> Prev · 上一场</a>'
        if idx > 1 else '<span></span>'
    )
    next_link = (
        f'<a class="nav-link" href="scene-{idx+1:02d}.html">下一场 · Next <span class="nav-arrow">→</span></a>'
        if idx < total else '<span></span>'
    )

    plot_text = _scene_summary(scene)
    image_prompt = scene.get("image_prompt", "")
    emotion = _scene_mood(scene)
    scene_name = _scene_title(scene)
    interactions = _scene_interactions(scene, theme_class)
    interactions_json = _json_attr(interactions)
    interaction_buttons = "".join(
        f"""
          <button class="choice-btn interaction-btn" type="button" data-interaction-index="{i}">
            <span>{_h(item.get("label"))}</span>
            <em>{_h(item.get("type"))}</em>
          </button>
        """
        for i, item in enumerate(interactions)
    )
    finale_block = ""
    if idx == total:
        finale_block = f"""
        <div class="finale-panel fade-in delay-5">
          <button class="choice-btn finale-btn" id="finaleBtn" type="button" data-total-interactions="{total_interactions}">
            <span>查看故事余韵</span>
            <em>Ending Echo</em>
          </button>
          <div class="finale-result" id="finaleResult" aria-live="polite"></div>
        </div>
        """

    # Look up an auto-generated image for this scene, if it exists
    image_src = None
    if site_dir:
        for ext in ("png", "webp", "jpg", "jpeg"):
            candidate = os.path.join(site_dir, "images", f"scene-{idx:02d}.{ext}")
            if os.path.exists(candidate):
                image_src = f"images/scene-{idx:02d}.{ext}"
                break

    if image_src:
        image_slot = f"""
        <div class="image-slot has-image">
          <img class="image-slot-photo" src="{image_src}" alt="Scene {idx:02d} {_h(scene_name)}" loading="lazy">
        </div>
        """
    else:
        image_slot = f"""
        <div class="image-slot">
          <div class="image-slot-inner">
            <div class="image-slot-frame"></div>
            <div class="image-slot-label">Image Placeholder</div>
            <div class="image-slot-sub">Scene {idx:02d} · {_h(style_label)}</div>
          </div>
        </div>
        """

    copy_block = f"""
      <div class="copy-col">
        <div class="chapter fade-in delay-1">Scene {idx:02d} / {total:02d}</div>
        <h1 class="fade-in delay-2">{_h(scene_name)}</h1>
        <div class="meta-row fade-in delay-3">
          <div class="meta-chips">{chars_html}</div>
          <div class="meta-emotion">「{_h(emotion)}」</div>
        </div>
        <div class="scene-entry fade-in delay-4">
          <button class="scene-enter-btn" id="enterSceneBtn" type="button">进入这一幕</button>
          <span class="scene-entry-note">让这一幕的正文慢慢展开</span>
        </div>
        <div class="scene-reading" id="sceneReading" hidden>
          <p class="plot-text typed-target" data-text="{_h(plot_text)}"></p>
        </div>
        <section class="interaction-panel fade-in delay-5" data-scene-index="{idx}" data-total-scenes="{total}" data-interactions="{interactions_json}">
          <div class="interaction-head">
            <div>
              <div class="section-label">Interactive</div>
              <div class="interaction-title">互动选择</div>
            </div>
            <div class="interaction-count">{len(interactions)} 项</div>
          </div>
          <div class="choice-grid">{interaction_buttons}</div>
          <div class="interaction-output" id="interactionOutput" aria-live="polite"></div>
        </section>
        {finale_block}
      </div>
    """

    image_block = f'<div class="image-col fade-in delay-2">{image_slot}</div>'

    if layout_variant == "A":
        page_html = f'<div class="scene-page layout-A">{copy_block}{image_block}</div>'
    elif layout_variant == "B":
        page_html = f'<div class="scene-page layout-B">{image_block}{copy_block}</div>'
    else:  # C: hero banner
        page_html = f"""
        <div class="scene-page layout-C">
          <div class="banner-image fade-in delay-1">{image_slot}</div>
          {copy_block}
        </div>
        """

    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_h(scene_name)} · 镜剧</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Noto+Serif+SC:wght@400;500;600;700&family=Cormorant+Garamond:ital,wght@0,400;0,500;0,600;1,400;1,500&family=Ma+Shan+Zheng&display=swap" rel="stylesheet">
<style>{_SITE_CSS}</style></head>
<body class="{theme_class}">
<div class="grain"></div>
<main class="wrap">
  <header class="brand-bar fade-in">
    <a class="back" href="index.html"><span class="nav-arrow">←</span> 返回目录</a>
    <div class="brand-mark">
      <span class="brand-glyph" aria-hidden="true">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round">
          <rect x="3" y="3" width="18" height="18" rx="2"/>
          <rect x="9" y="9" width="6" height="6" rx="0.5"/>
        </svg>
      </span>
      <span class="brand-cn">镜剧</span>
    </div>
  </header>

  {page_html}

  <nav class="scene-nav fade-in delay-6">
    {prev_link}
    <span class="scene-counter">{idx:02d} / {total:02d}</span>
    {next_link}
  </nav>
</main>

<script>{_SCENE_JS}</script>
</body></html>"""


_SCENE_JS = """
(function() {
  const panel = document.querySelector('.interaction-panel');
  const target = document.querySelector('.typed-target');
  const reading = document.getElementById('sceneReading');
  const enterBtn = document.getElementById('enterSceneBtn');
  const output = document.getElementById('interactionOutput');
  const sceneIndex = panel ? String(panel.dataset.sceneIndex || '') : '';
  const text = target ? (target.getAttribute('data-text') || '') : '';
  let typingStarted = false;

  function storageKey() {
    const marker = '/site/';
    const path = window.location.pathname;
    const base = path.includes(marker) ? path.slice(0, path.indexOf(marker) + marker.length) : path;
    return 'jingju:story-progress:' + base;
  }

  function readState() {
    try {
      const parsed = JSON.parse(localStorage.getItem(storageKey()) || '{}');
      return {
        scenes: parsed.scenes && typeof parsed.scenes === 'object' ? parsed.scenes : {},
        interactions: parsed.interactions && typeof parsed.interactions === 'object' ? parsed.interactions : {}
      };
    } catch (_) {
      return { scenes: {}, interactions: {} };
    }
  }

  function writeState(state) {
    localStorage.setItem(storageKey(), JSON.stringify(state));
  }

  function markScene() {
    if (!sceneIndex) return;
    const state = readState();
    state.scenes[sceneIndex] = true;
    writeState(state);
  }

  function markInteraction(index) {
    if (!sceneIndex) return;
    const state = readState();
    state.interactions[sceneIndex + '-' + index] = true;
    writeState(state);
  }

  function escapeHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function(c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }

  function revealFullText() {
    if (!target || !reading) return;
    reading.hidden = false;
    target.textContent = text;
    target.classList.add('typed', 'done');
    if (enterBtn) {
      enterBtn.textContent = '这一幕已开启';
      enterBtn.disabled = true;
    }
  }

  function typeText() {
    if (!target || !reading || typingStarted) return;
    typingStarted = true;
    reading.hidden = false;
    target.textContent = '';
    target.classList.add('typed');
    target.classList.remove('done');
    let i = 0;
    const speed = 32;
    function type() {
      if (i < text.length) {
        target.textContent = text.slice(0, i + 1);
        i++;
        setTimeout(type, speed);
      } else {
        target.classList.add('done');
      }
    }
    type();
  }

  if (sceneIndex && readState().scenes[sceneIndex]) {
    revealFullText();
  } else if (enterBtn) {
    enterBtn.addEventListener('click', function() {
      markScene();
      enterBtn.textContent = '这一幕已开启';
      enterBtn.disabled = true;
      typeText();
    });
  }

  let interactions = [];
  if (panel) {
    try {
      interactions = JSON.parse(panel.getAttribute('data-interactions') || '[]');
    } catch (_) {
      interactions = [];
    }
  }

  const state = readState();
  document.querySelectorAll('.interaction-btn').forEach(function(btn) {
    const index = btn.getAttribute('data-interaction-index');
    if (state.interactions[sceneIndex + '-' + index]) {
      btn.classList.add('is-used');
    }
    btn.addEventListener('click', function() {
      const item = interactions[Number(index)] || {};
      markInteraction(index);
      btn.classList.add('is-used');
      if (output) {
        output.innerHTML =
          '<div class="interaction-card is-visible">' +
            '<div class="interaction-type">' + escapeHtml(item.type || '互动选择') + '</div>' +
            '<p>' + escapeHtml(item.content || '') + '</p>' +
          '</div>';
      }
    });
  });

  const finaleBtn = document.getElementById('finaleBtn');
  const finaleResult = document.getElementById('finaleResult');
  if (finaleBtn && finaleResult) {
    finaleBtn.addEventListener('click', function() {
      const state = readState();
      const clicked = Object.keys(state.interactions || {}).length;
      const total = Math.max(1, Number(finaleBtn.dataset.totalInteractions || 0));
      let message = '你只是快速浏览了这个故事。';
      if (clicked >= Math.ceil(total * 0.65)) {
        message = '你完整走过了这个剧本的情绪轨迹。';
      } else if (clicked >= Math.max(2, Math.ceil(total * 0.30))) {
        message = '你进入了部分角色与场景。';
      }
      finaleResult.textContent = message;
      finaleResult.classList.add('is-visible');
    });
  }
})();
"""


_INDEX_JS = """
(function() {
  const panel = document.querySelector('.progress-panel');
  if (!panel) return;
  const totalScenes = Math.max(1, Number(panel.dataset.totalScenes || 0));

  function storageKey() {
    const marker = '/site/';
    const path = window.location.pathname;
    const base = path.includes(marker) ? path.slice(0, path.indexOf(marker) + marker.length) : path;
    return 'jingju:story-progress:' + base;
  }

  function readState() {
    try {
      const parsed = JSON.parse(localStorage.getItem(storageKey()) || '{}');
      return {
        scenes: parsed.scenes && typeof parsed.scenes === 'object' ? parsed.scenes : {},
        interactions: parsed.interactions && typeof parsed.interactions === 'object' ? parsed.interactions : {}
      };
    } catch (_) {
      return { scenes: {}, interactions: {} };
    }
  }

  const state = readState();
  const sceneCount = Object.keys(state.scenes || {}).length;
  const interactionCount = Object.keys(state.interactions || {}).length;
  const pct = Math.min(100, Math.round((sceneCount / totalScenes) * 100));

  const sceneNode = document.getElementById('progressScenes');
  const interactionNode = document.getElementById('progressInteractions');
  const barNode = document.getElementById('progressBar');
  const noteNode = document.getElementById('progressNote');

  if (sceneNode) sceneNode.textContent = sceneCount + ' / ' + totalScenes;
  if (interactionNode) interactionNode.textContent = String(interactionCount);
  if (barNode) barNode.style.width = pct + '%';
  if (noteNode) {
    noteNode.textContent = pct === 0 ? '尚未开始' : (pct >= 100 ? '已走完整个故事' : pct + '%');
  }
})();
"""


_SITE_CSS = """
:root {
  --bg: #080506;
  --bg-soft: #12090b;
  --text: #eee6dc;
  --accent: #d7ad58;
  --accent-soft: rgba(215,173,88,0.16);
  --card: rgba(8,5,6,0.58);
  --border: rgba(238,230,220,0.18);
  --border-soft: rgba(238,230,220,0.10);
  --shadow: 0 22px 80px rgba(0,0,0,0.55);
  --font-title: "Noto Serif SC","Songti SC","SimSun",serif;
  --radius: 18px;
  --ambient-1: rgba(199,120,134,0.16);
  --ambient-2: rgba(215,173,88,0.10);
  --grid-line: rgba(255,255,255,0.026);
  --slot-bg: radial-gradient(circle at 50% 42%, rgba(199,120,134,0.18), transparent 45%), linear-gradient(160deg, #170a07 0%, #050304 55%, #0f0608 100%);
  --bg-deep: #050304;
  --wine: #4b0f1c;
  --deep: #7d1d2d;
  --rose: #c17886;
  --orange: #c86623;
  --gold: var(--accent);
  --white: var(--text);
  --muted: #b8aaa0;
  --line: var(--border);
  --line-soft: var(--border-soft);
  --serif: "Noto Serif SC","Songti SC","SimSun",serif;
  --hand: "Ma Shan Zheng","KaiTi","STKaiti",cursive;
  --latin: "Cormorant Garamond","Times New Roman",serif;
  --mono: "JetBrains Mono","SF Mono",Consolas,monospace;
}
body.theme-suspense {
  --bg: #111316;
  --bg-soft: #171a1f;
  --text: #f2f3f1;
  --muted: #b8bec3;
  --accent: #c8a96b;
  --accent-soft: rgba(135,170,190,0.14);
  --card: rgba(22,25,30,0.70);
  --border: rgba(224,229,230,0.16);
  --border-soft: rgba(224,229,230,0.09);
  --shadow: 0 18px 54px rgba(0,0,0,0.34);
  --font-title: "Noto Serif SC","Songti SC","SimSun",serif;
  --radius: 14px;
  --ambient-1: rgba(123,153,172,0.16);
  --ambient-2: rgba(200,169,107,0.09);
  --grid-line: rgba(232,238,239,0.022);
  --slot-bg: radial-gradient(circle at 52% 35%, rgba(135,170,190,0.16), transparent 36%), linear-gradient(160deg, #191d23 0%, #101317 58%, #15181d 100%);
}
body.theme-romance {
  --bg: #fff8f8;
  --bg-soft: #fff0f2;
  --text: #332427;
  --muted: #8a6f75;
  --accent: #d56f8d;
  --accent-soft: rgba(213,111,141,0.16);
  --card: rgba(255,255,255,0.72);
  --border: rgba(142,91,106,0.18);
  --border-soft: rgba(142,91,106,0.10);
  --shadow: 0 24px 70px rgba(207,147,165,0.18);
  --font-title: "Noto Serif SC","Songti SC","SimSun",serif;
  --radius: 20px;
  --ambient-1: rgba(244,178,198,0.30);
  --ambient-2: rgba(255,218,180,0.28);
  --grid-line: rgba(213,111,141,0.06);
  --slot-bg: radial-gradient(circle at 34% 26%, rgba(255,255,255,0.92), transparent 28%), radial-gradient(circle at 72% 68%, rgba(244,178,198,0.30), transparent 42%), linear-gradient(145deg, #fffdfb 0%, #ffecef 52%, #fff7e8 100%);
}
body.theme-wuxia {
  --bg: #f8f3e8;
  --bg-soft: #eee6d5;
  --text: #28231c;
  --muted: #625849;
  --accent: #9d6b3d;
  --accent-soft: rgba(124,74,38,0.12);
  --card: rgba(255,252,243,0.72);
  --border: rgba(64,51,35,0.16);
  --border-soft: rgba(64,51,35,0.085);
  --shadow: 0 18px 48px rgba(72,56,36,0.10);
  --font-title: "Noto Serif SC","Songti SC","SimSun",serif;
  --radius: 10px;
  --ambient-1: rgba(48,67,54,0.10);
  --ambient-2: rgba(154,78,48,0.08);
  --grid-line: rgba(64,51,35,0.045);
  --slot-bg: radial-gradient(ellipse at 28% 38%, rgba(37,55,45,0.12), transparent 34%), radial-gradient(ellipse at 72% 24%, rgba(157,107,61,0.10), transparent 28%), linear-gradient(135deg, #fcf8ed 0%, #eee5d1 100%);
}
body.theme-republic {
  --bg: #f3ead7;
  --bg-soft: #e7d8bd;
  --text: #33271f;
  --muted: #725d49;
  --accent: #9b3f32;
  --accent-soft: rgba(155,63,50,0.13);
  --card: rgba(255,248,231,0.70);
  --border: rgba(79,54,36,0.18);
  --border-soft: rgba(79,54,36,0.085);
  --shadow: 0 18px 48px rgba(94,65,42,0.12);
  --font-title: "Noto Serif SC","Songti SC","SimSun",serif;
  --radius: 9px;
  --ambient-1: rgba(155,63,50,0.10);
  --ambient-2: rgba(143,101,58,0.12);
  --grid-line: rgba(79,54,36,0.050);
  --slot-bg: radial-gradient(circle at 30% 28%, rgba(255,248,231,0.42), transparent 25%), linear-gradient(145deg, #f8edd5 0%, #dec7a7 100%);
}
body.theme-noir {
  --bg: #111111;
  --bg-soft: #1d1d1d;
  --text: #f0eee8;
  --muted: #b8b5ad;
  --accent: #d8d2c2;
  --accent-soft: rgba(216,210,194,0.12);
  --card: rgba(31,31,31,0.76);
  --border: rgba(240,238,232,0.18);
  --border-soft: rgba(240,238,232,0.095);
  --shadow: 0 20px 60px rgba(0,0,0,0.42);
  --font-title: "Noto Serif SC","Songti SC","SimSun",serif;
  --radius: 8px;
  --ambient-1: rgba(255,255,255,0.08);
  --ambient-2: rgba(255,255,255,0.04);
  --grid-line: rgba(255,255,255,0.020);
  --slot-bg: linear-gradient(112deg, #f4f0e8 0 14%, #171717 14% 45%, #0e0e0e 45% 100%);
}
body.theme-cyberpunk {
  --bg: #090d1b;
  --bg-soft: #111832;
  --text: #edf5ff;
  --muted: #a9b7ce;
  --accent: #50d7ff;
  --accent-soft: rgba(80,215,255,0.13);
  --card: rgba(14,21,42,0.72);
  --border: rgba(111,210,255,0.18);
  --border-soft: rgba(255,81,191,0.09);
  --shadow: 0 20px 60px rgba(5,9,24,0.40);
  --font-title: "Noto Serif SC","Songti SC","SimSun",serif;
  --radius: 12px;
  --ambient-1: rgba(80,215,255,0.16);
  --ambient-2: rgba(255,81,191,0.12);
  --grid-line: rgba(104,195,255,0.035);
  --slot-bg: radial-gradient(circle at 26% 28%, rgba(80,215,255,0.16), transparent 28%), radial-gradient(circle at 76% 70%, rgba(255,81,191,0.13), transparent 32%), linear-gradient(145deg, #111a36 0%, #070b18 100%);
}
body.theme-comedy {
  --bg: #fffaf0;
  --bg-soft: #f5edda;
  --text: #2d2922;
  --muted: #6c6357;
  --accent: #d1842a;
  --accent-soft: rgba(209,132,42,0.14);
  --card: rgba(255,255,249,0.78);
  --border: rgba(101,81,45,0.14);
  --border-soft: rgba(101,81,45,0.075);
  --shadow: 0 18px 46px rgba(209,160,63,0.12);
  --font-title: "Noto Serif SC","Songti SC","SimSun",serif;
  --radius: 20px;
  --ambient-1: rgba(249,194,92,0.18);
  --ambient-2: rgba(110,172,194,0.12);
  --grid-line: rgba(209,132,42,0.040);
  --slot-bg: radial-gradient(circle at 28% 36%, rgba(249,194,92,0.22), transparent 27%), radial-gradient(circle at 78% 64%, rgba(110,172,194,0.12), transparent 31%), linear-gradient(135deg, #fffdf3 0%, #f7e7bd 52%, #f3f8f7 100%);
}
body.theme-neutral {
  --bg: #f8f7f4;
  --bg-soft: #ebe9e3;
  --text: #242321;
  --muted: #64615b;
  --accent: #70776c;
  --accent-soft: rgba(112,119,108,0.115);
  --card: rgba(255,255,255,0.76);
  --border: rgba(57,55,50,0.13);
  --border-soft: rgba(57,55,50,0.070);
  --shadow: 0 18px 48px rgba(45,44,40,0.10);
  --font-title: "Noto Serif SC","Songti SC","SimSun",serif;
  --radius: 18px;
  --ambient-1: rgba(112,119,108,0.09);
  --ambient-2: rgba(188,181,165,0.18);
  --grid-line: rgba(57,55,50,0.035);
  --slot-bg: radial-gradient(circle at 32% 30%, rgba(255,255,255,0.55), transparent 28%), linear-gradient(135deg, #fdfcf8 0%, #e8e6df 100%);
}
* { box-sizing: border-box; margin: 0; padding: 0; }
html, body {
  background: var(--bg);
  color: var(--text);
  font-family: var(--font-title);
  min-height: 100vh;
  line-height: 1.65;
  -webkit-font-smoothing: antialiased;
  overflow-x: hidden;
}
body::before {
  content: "";
  position: fixed;
  inset: 0;
  z-index: 0;
  pointer-events: none;
  background:
    radial-gradient(circle at 18% 8%, var(--ambient-1), transparent 32%),
    radial-gradient(circle at 88% 78%, var(--ambient-2), transparent 30%),
    linear-gradient(90deg, var(--grid-line) 1px, transparent 1px),
    linear-gradient(var(--grid-line) 1px, transparent 1px);
  background-size: auto, auto, 68px 68px, 68px 68px;
  mix-blend-mode: screen;
  opacity: 0.7;
}
.grain {
  position: fixed;
  inset: 0;
  z-index: 1;
  pointer-events: none;
  background-image: url('data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160" viewBox="0 0 160 160"><filter id="n"><feTurbulence type="fractalNoise" baseFrequency="0.9" numOctaves="3" stitchTiles="stitch"/></filter><rect width="160" height="160" filter="url(%23n)" opacity="0.18"/></svg>');
  opacity: 0.13;
  mix-blend-mode: overlay;
}
.wrap {
  position: relative;
  z-index: 2;
  max-width: 1180px;
  margin: 0 auto;
  padding: 56px 48px 100px;
}
@media (max-width: 720px) {
  .wrap { padding: 36px 22px 80px; }
}

/* BRAND BAR */
.brand-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 80px;
  flex-wrap: wrap;
  gap: 16px;
}
.brand-mark {
  display: flex;
  align-items: center;
  gap: 10px;
}
.brand-glyph {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  color: var(--gold);
  opacity: 0.85;
}
.brand-glyph svg { width: 24px; height: 24px; }
.brand-cn {
  font-family: var(--serif);
  font-weight: 600;
  font-size: 22px;
  letter-spacing: 0.18em;
  color: var(--white);
}
.meta-pill {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  padding: 7px 16px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: rgba(8,5,6,0.45);
  font-family: var(--latin);
  font-size: 12px;
  letter-spacing: 0.16em;
  color: rgba(238,230,220,0.7);
  text-transform: uppercase;
  backdrop-filter: blur(12px);
}
.meta-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--gold);
  box-shadow: 0 0 12px rgba(215,173,88,0.6);
}

/* HERO (index) */
.hero { margin-bottom: 72px; max-width: 760px; }
.chapter {
  font-family: var(--latin);
  font-size: 12px;
  letter-spacing: 0.32em;
  color: rgba(215,173,88,0.85);
  text-transform: uppercase;
  margin-bottom: 22px;
}
h1 {
  font-family: var(--serif);
  font-weight: 500;
  font-size: 64px;
  line-height: 1.08;
  letter-spacing: 0.025em;
  margin-bottom: 28px;
  text-shadow: 0 12px 60px rgba(0,0,0,0.7);
}
@media (max-width: 720px) {
  h1 { font-size: 44px; }
}
.quote {
  font-family: var(--hand);
  font-size: 30px;
  line-height: 1.55;
  color: #fff;
  margin: 22px 0;
  text-shadow: 0 0 30px rgba(199,120,134,0.4);
}
.logline {
  font-size: 16px;
  line-height: 1.85;
  color: rgba(238,230,220,0.78);
  letter-spacing: 0.04em;
  max-width: 560px;
}

/* EXPERIENCE PROGRESS (index) */
.progress-panel {
  display: grid;
  grid-template-columns: minmax(160px, 0.8fr) minmax(160px, 0.8fr) minmax(260px, 1.4fr);
  gap: 1px;
  border: 1px solid var(--line);
  background: var(--line-soft);
  margin: -28px 0 76px;
  overflow: hidden;
}
.progress-item {
  min-height: 112px;
  padding: 24px 26px;
  background: linear-gradient(180deg, rgba(8,5,6,0.72), rgba(8,5,6,0.46));
}
.progress-label {
  font-family: var(--latin);
  font-size: 12px;
  font-style: italic;
  letter-spacing: 0.22em;
  text-transform: uppercase;
  color: rgba(215,173,88,0.70);
  margin-bottom: 12px;
}
.progress-value {
  font-family: var(--serif);
  font-size: 30px;
  line-height: 1;
  color: var(--white);
  font-variant-numeric: tabular-nums;
}
.progress-track {
  width: 100%;
  height: 4px;
  border-radius: 999px;
  background: rgba(238,230,220,0.10);
  overflow: hidden;
  margin: 20px 0 12px;
}
.progress-track span {
  display: block;
  width: 0%;
  height: 100%;
  border-radius: inherit;
  background: linear-gradient(90deg, rgba(215,173,88,0.45), var(--gold));
  transition: width 0.45s ease;
}
.progress-note {
  font-size: 13px;
  color: rgba(238,230,220,0.58);
}
@media (max-width: 780px) {
  .progress-panel { grid-template-columns: 1fr; margin-top: -18px; }
}

/* SCENE GRID (index) */
.scene-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 16px;
}
.scene-card {
  display: block;
  padding: 30px 28px 26px;
  background: linear-gradient(180deg, rgba(8,5,6,0.62), rgba(8,5,6,0.34));
  border: 1px solid var(--line);
  border-radius: 22px;
  text-decoration: none;
  color: var(--white);
  position: relative;
  overflow: hidden;
  transition: transform 0.35s ease, border-color 0.35s ease, box-shadow 0.35s ease;
  backdrop-filter: blur(12px);
}
.scene-card::before {
  content: "";
  position: absolute;
  inset: 0;
  background:
    radial-gradient(circle at 12% 0%, rgba(199,120,134,0.18), transparent 40%),
    radial-gradient(circle at 100% 100%, rgba(215,173,88,0.08), transparent 38%);
  pointer-events: none;
  opacity: 0.7;
  transition: opacity 0.35s ease;
}
.scene-card:hover {
  transform: translateY(-3px);
  border-color: rgba(215,173,88,0.55);
  box-shadow: 0 22px 60px rgba(0,0,0,0.5), 0 0 0 1px rgba(215,173,88,0.18);
}
.scene-card:hover::before { opacity: 1; }
.scene-card > * { position: relative; z-index: 1; }
.card-num {
  font-family: var(--latin);
  font-style: italic;
  font-weight: 500;
  font-size: 40px;
  color: rgba(215,173,88,0.75);
  line-height: 1;
  margin-bottom: 14px;
  text-shadow: 0 0 24px rgba(215,173,88,0.18);
}
.card-title {
  font-family: var(--serif);
  font-weight: 500;
  font-size: 21px;
  line-height: 1.35;
  letter-spacing: 0.015em;
  margin-bottom: 16px;
}
.card-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.card-arrow {
  position: absolute;
  right: 22px;
  bottom: 20px;
  font-family: var(--latin);
  color: rgba(215,173,88,0.55);
  font-size: 20px;
  transition: transform 0.3s ease, color 0.3s ease;
  z-index: 2;
}
.scene-card:hover .card-arrow {
  color: var(--gold);
  transform: translateX(4px);
}

.chip {
  display: inline-block;
  padding: 4px 11px;
  font-size: 11px;
  font-family: var(--serif);
  letter-spacing: 0.04em;
  color: rgba(238,230,220,0.82);
  background: rgba(238,230,220,0.06);
  border: 1px solid rgba(238,230,220,0.14);
  border-radius: 999px;
}
.chip-emotion {
  background: rgba(125,29,45,0.42);
  border-color: rgba(199,120,134,0.45);
  color: #f1c0c8;
  font-family: var(--latin);
  font-style: italic;
  letter-spacing: 0.1em;
}

/* FOOTER */
.footer {
  margin-top: 80px;
  padding-top: 32px;
  border-top: 1px solid var(--line-soft);
  font-family: var(--latin);
  font-size: 12px;
  letter-spacing: 0.2em;
  text-transform: uppercase;
  color: rgba(238,230,220,0.45);
  display: flex;
  gap: 14px;
  justify-content: center;
}
.footer .sep { opacity: 0.5; }

/* SCENE PAGE LAYOUTS */
.back {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-family: var(--latin);
  font-size: 12px;
  letter-spacing: 0.22em;
  text-transform: uppercase;
  color: rgba(238,230,220,0.6);
  text-decoration: none;
  transition: color 0.25s ease;
}
.back:hover { color: var(--gold); }

.scene-page {
  display: grid;
  gap: 48px;
  align-items: start;
  margin-bottom: 48px;
}
.scene-page.layout-A {
  grid-template-columns: minmax(0, 1fr) minmax(0, 1.05fr);
}
.scene-page.layout-B {
  grid-template-columns: minmax(0, 1.05fr) minmax(0, 1fr);
}
.scene-page.layout-C {
  grid-template-columns: 1fr;
  gap: 36px;
}
@media (max-width: 880px) {
  .scene-page, .scene-page.layout-A, .scene-page.layout-B, .scene-page.layout-C {
    grid-template-columns: 1fr;
    gap: 32px;
  }
}

.copy-col h1 { font-size: 52px; margin-bottom: 24px; }
@media (max-width: 720px) {
  .copy-col h1 { font-size: 38px; }
}

/* IMAGE SLOT */
.image-slot {
  width: 100%;
  height: 460px;
  border-radius: 22px;
  border: 1px solid var(--line);
  background:
    radial-gradient(circle at 50% 42%, rgba(199,120,134,0.18), transparent 45%),
    linear-gradient(160deg, #170a07 0%, #050304 55%, #0f0608 100%);
  display: grid;
  place-items: center;
  position: relative;
  overflow: hidden;
  box-shadow: 0 22px 80px rgba(0,0,0,0.55);
}
.layout-C .image-slot { height: 360px; }
@media (max-width: 720px) {
  .image-slot, .layout-C .image-slot { height: 320px; }
}
.image-slot-inner {
  text-align: center;
  position: relative;
  z-index: 2;
}
.image-slot-frame {
  position: absolute;
  inset: 22px;
  border: 1px dashed rgba(238,230,220,0.18);
  border-radius: 18px;
  pointer-events: none;
  z-index: 0;
}
.image-slot-label {
  font-family: var(--latin);
  font-size: 13px;
  letter-spacing: 0.32em;
  text-transform: uppercase;
  color: rgba(238,230,220,0.34);
  margin-bottom: 8px;
}
.image-slot-sub {
  font-family: var(--latin);
  font-style: italic;
  font-size: 12px;
  letter-spacing: 0.18em;
  color: rgba(215,173,88,0.55);
}
.image-slot.has-image {
  background: #050304;
  border-color: rgba(215,173,88,0.40);
  box-shadow: 0 22px 80px rgba(0,0,0,0.65), 0 0 0 1px rgba(215,173,88,0.14);
}
.image-slot-photo {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
  border-radius: 22px;
  opacity: 0;
  animation: fadeIn 1.2s cubic-bezier(.4,0,.2,1) forwards;
  animation-delay: 0.25s;
}

/* META ROW (chars + emotion) */
.meta-row {
  display: flex;
  align-items: center;
  gap: 18px;
  flex-wrap: wrap;
  margin: 4px 0 30px;
  padding-bottom: 22px;
  border-bottom: 1px solid var(--line-soft);
}
.meta-chips { display: flex; flex-wrap: wrap; gap: 6px; flex: 1; min-width: 0; }
.meta-emotion {
  font-family: var(--hand);
  font-size: 28px;
  color: var(--gold);
  text-shadow: 0 0 24px rgba(215,173,88,0.35);
  line-height: 1.2;
  white-space: nowrap;
}

/* PLOT TYPEWRITER */
.plot-text {
  font-family: var(--serif);
  font-size: 17px;
  line-height: 1.95;
  color: rgba(238,230,220,0.88);
  letter-spacing: 0.03em;
  min-height: 200px;
  white-space: pre-line;
}
.typed::after {
  content: "▋";
  display: inline-block;
  color: var(--gold);
  margin-left: 2px;
  animation: blink 1s steps(2) infinite;
}
.typed.done::after { display: none; }
@keyframes blink { 50% { opacity: 0; } }

.scene-entry {
  display: flex;
  align-items: center;
  gap: 16px;
  flex-wrap: wrap;
  margin: 8px 0 28px;
}
.scene-enter-btn,
.choice-btn {
  font-family: var(--serif);
  color: var(--white);
  background: linear-gradient(135deg, rgba(125,29,45,0.34), rgba(8,5,6,0.64));
  border: 1px solid rgba(215,173,88,0.42);
  border-radius: 999px;
  cursor: pointer;
  transition: border-color 0.25s ease, transform 0.25s ease, box-shadow 0.25s ease, color 0.25s ease;
}
.scene-enter-btn {
  padding: 14px 26px;
  font-size: 15px;
  letter-spacing: 0.08em;
}
.scene-enter-btn:hover:not(:disabled),
.choice-btn:hover {
  border-color: var(--gold);
  transform: translateY(-1px);
  box-shadow: 0 14px 42px rgba(0,0,0,0.32), 0 0 0 1px rgba(215,173,88,0.15);
}
.scene-enter-btn:disabled {
  cursor: default;
  color: rgba(238,230,220,0.58);
  border-color: rgba(238,230,220,0.16);
  transform: none;
  box-shadow: none;
}
.scene-entry-note {
  font-size: 13px;
  color: rgba(238,230,220,0.48);
  letter-spacing: 0.04em;
}
.scene-reading[hidden] { display: none; }
.interaction-panel {
  margin-top: 36px;
  padding-top: 28px;
  border-top: 1px solid var(--line-soft);
}
.interaction-head {
  display: flex;
  justify-content: space-between;
  align-items: end;
  gap: 18px;
  margin-bottom: 18px;
}
.interaction-title {
  font-family: var(--serif);
  font-size: 20px;
  letter-spacing: 0.12em;
}
.interaction-count {
  font-family: var(--latin);
  font-style: italic;
  font-size: 13px;
  color: rgba(238,230,220,0.42);
}
.choice-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 10px;
}
.choice-btn {
  min-height: 74px;
  padding: 15px 16px;
  text-align: left;
  border-radius: 14px;
}
.choice-btn span,
.choice-btn em {
  display: block;
  position: relative;
  z-index: 1;
}
.choice-btn span {
  font-size: 15px;
  letter-spacing: 0.04em;
}
.choice-btn em {
  margin-top: 6px;
  font-family: var(--latin);
  font-size: 12px;
  font-style: italic;
  letter-spacing: 0.16em;
  color: rgba(215,173,88,0.68);
}
.choice-btn.is-used {
  border-color: rgba(215,173,88,0.70);
  background: linear-gradient(135deg, rgba(125,29,45,0.48), rgba(8,5,6,0.72));
}
.interaction-output {
  min-height: 0;
  margin-top: 18px;
}
.interaction-card {
  padding: 20px 22px;
  border: 1px solid var(--line);
  background: rgba(8,5,6,0.46);
  opacity: 0;
  transform: translateY(8px);
}
.interaction-card.is-visible {
  animation: fadeIn 0.55s cubic-bezier(.4,0,.2,1) forwards;
}
.interaction-type {
  font-family: var(--latin);
  font-style: italic;
  font-size: 12px;
  letter-spacing: 0.22em;
  text-transform: uppercase;
  color: rgba(215,173,88,0.72);
  margin-bottom: 8px;
}
.interaction-card p,
.finale-result {
  font-size: 15px;
  line-height: 1.85;
  color: rgba(238,230,220,0.78);
}
.finale-panel {
  margin-top: 34px;
  padding-top: 26px;
  border-top: 1px solid var(--line-soft);
}
.finale-btn {
  width: 100%;
  border-radius: 14px;
}
.finale-result {
  margin-top: 16px;
  padding: 18px 20px;
  border-left: 1px solid rgba(215,173,88,0.48);
  background: rgba(215,173,88,0.06);
  display: none;
}
.finale-result.is-visible { display: block; animation: fadeIn 0.55s cubic-bezier(.4,0,.2,1) forwards; }

/* SCENE NAV */
.scene-nav {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-top: 64px;
  padding-top: 32px;
  border-top: 1px solid var(--line-soft);
  gap: 16px;
}
.nav-link {
  font-family: var(--latin);
  font-size: 13px;
  letter-spacing: 0.18em;
  text-transform: uppercase;
  color: rgba(238,230,220,0.55);
  text-decoration: none;
  transition: color 0.25s ease;
  display: inline-flex;
  align-items: center;
  gap: 10px;
}
.nav-link:hover { color: var(--gold); }
.nav-arrow {
  font-family: var(--latin);
  font-style: italic;
  color: rgba(215,173,88,0.7);
}
.scene-counter {
  font-family: var(--latin);
  font-size: 13px;
  letter-spacing: 0.22em;
  color: rgba(238,230,220,0.35);
  font-variant-numeric: tabular-nums;
}

/* ANIMATIONS */
@keyframes fadeIn {
  from { opacity: 0; transform: translateY(16px); }
  to   { opacity: 1; transform: translateY(0); }
}
.fade-in {
  opacity: 0;
  animation: fadeIn 0.85s cubic-bezier(.4,0,.2,1) forwards;
}
.delay-1 { animation-delay: 0.10s; }
.delay-2 { animation-delay: 0.22s; }
.delay-3 { animation-delay: 0.36s; }
.delay-4 { animation-delay: 0.50s; }
.delay-5 { animation-delay: 0.66s; }
.delay-6 { animation-delay: 0.82s; }

@keyframes fadeUp {
  from { opacity: 0; transform: translateY(22px); }
  to   { opacity: 1; transform: translateY(0); }
}
.fade-up {
  opacity: 0;
  animation: fadeUp 0.7s cubic-bezier(.4,0,.2,1) forwards;
}

/* HERO SUB-LABEL (cover-style title) */
.hero-sub {
  font-family: var(--hand);
  font-size: 0.5em;
  font-weight: 400;
  color: var(--gold);
  display: inline-block;
  margin-left: 18px;
  vertical-align: middle;
  text-shadow: 0 0 30px rgba(215,173,88,0.4);
}
.hero-meta {
  font-family: var(--latin);
  font-style: italic;
  font-size: 13px;
  letter-spacing: 0.18em;
  color: rgba(238,230,220,0.45);
  text-transform: uppercase;
  margin-top: 4px;
}

/* CONTENT SECTIONS */
.content-section { margin: 72px 0 60px; }
.section-header {
  display: flex;
  align-items: baseline;
  gap: 18px;
  margin-bottom: 30px;
  padding-bottom: 18px;
  border-bottom: 1px solid var(--line-soft);
}
.section-label {
  font-family: var(--latin);
  font-style: italic;
  font-size: 12px;
  letter-spacing: 0.32em;
  text-transform: uppercase;
  color: rgba(215,173,88,0.78);
}
.section-title {
  font-family: var(--serif);
  font-weight: 500;
  font-size: 20px;
  letter-spacing: 0.14em;
  color: var(--white);
}
.section-rule {
  flex: 1;
  height: 1px;
  background: linear-gradient(90deg, var(--line), transparent);
  align-self: center;
}

/* STORY OUTLINE */
.story-outline { display: flex; flex-direction: column; gap: 2px; }
.outline-row {
  display: grid;
  grid-template-columns: 72px 1fr 32px;
  gap: 24px;
  padding: 22px 26px;
  text-decoration: none;
  color: var(--white);
  border-radius: 16px;
  border: 1px solid transparent;
  transition: background 0.3s ease, border-color 0.3s ease, transform 0.3s ease;
  align-items: center;
}
.outline-row:hover {
  background: rgba(199,120,134,0.06);
  border-color: rgba(215,173,88,0.28);
  transform: translateX(4px);
}
.outline-num {
  font-family: var(--latin);
  font-style: italic;
  font-weight: 500;
  font-size: 34px;
  color: rgba(215,173,88,0.7);
  line-height: 1;
  text-shadow: 0 0 18px rgba(215,173,88,0.15);
}
.outline-title {
  font-family: var(--serif);
  font-weight: 500;
  font-size: 19px;
  letter-spacing: 0.02em;
  margin-bottom: 6px;
}
.outline-plot {
  font-size: 13px;
  color: rgba(238,230,220,0.6);
  line-height: 1.7;
}
.outline-arrow {
  font-family: var(--latin);
  font-style: italic;
  font-size: 22px;
  color: rgba(215,173,88,0.45);
  transition: color 0.3s ease, transform 0.3s ease;
  text-align: right;
}
.outline-row:hover .outline-arrow {
  color: var(--gold);
  transform: translateX(4px);
}

/* CAST GRID */
.cast-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 14px;
}
.cast-card {
  padding: 22px 24px;
  background: linear-gradient(180deg, rgba(8,5,6,0.55), rgba(8,5,6,0.30));
  border: 1px solid var(--line);
  border-radius: 18px;
  transition: border-color 0.3s ease, transform 0.3s ease;
}
.cast-card:hover {
  border-color: rgba(215,173,88,0.45);
  transform: translateY(-2px);
}
.cast-name {
  font-family: var(--serif);
  font-weight: 600;
  font-size: 22px;
  letter-spacing: 0.04em;
  margin-bottom: 6px;
}
.cast-meta {
  font-family: var(--latin);
  font-style: italic;
  font-size: 11px;
  letter-spacing: 0.18em;
  color: rgba(215,173,88,0.65);
  text-transform: uppercase;
  margin-bottom: 14px;
}
.cast-refs { display: flex; flex-wrap: wrap; gap: 6px; }
.scene-ref {
  display: inline-block;
  padding: 4px 11px;
  font-family: var(--latin);
  font-size: 12px;
  letter-spacing: 0.1em;
  color: rgba(238,230,220,0.72);
  background: rgba(238,230,220,0.05);
  border: 1px solid var(--line-soft);
  border-radius: 6px;
  text-decoration: none;
  transition: all 0.2s ease;
  font-variant-numeric: tabular-nums;
}
.scene-ref:hover {
  background: rgba(215,173,88,0.15);
  border-color: rgba(215,173,88,0.5);
  color: var(--gold);
}

/* ENTER CTA */
.enter-cta {
  display: flex;
  justify-content: center;
  margin: 88px 0 12px;
}
.enter-btn {
  display: inline-flex;
  align-items: center;
  gap: 18px;
  padding: 22px 42px;
  background: linear-gradient(135deg, rgba(125,29,45,0.42), rgba(8,5,6,0.62));
  border: 1px solid rgba(215,173,88,0.5);
  border-radius: 999px;
  text-decoration: none;
  color: var(--white);
  transition: all 0.35s ease;
  position: relative;
  overflow: hidden;
}
.enter-btn::before {
  content: "";
  position: absolute;
  inset: 0;
  background: radial-gradient(circle at 30% 50%, rgba(215,173,88,0.22), transparent 70%);
  opacity: 0;
  transition: opacity 0.4s ease;
}
.enter-btn:hover {
  border-color: var(--gold);
  transform: translateY(-2px);
  box-shadow: 0 20px 56px rgba(0,0,0,0.5), 0 0 0 1px rgba(215,173,88,0.22);
}
.enter-btn:hover::before { opacity: 1; }
.enter-btn > * { position: relative; z-index: 1; }
.enter-label {
  font-family: var(--latin);
  font-style: italic;
  font-size: 13px;
  letter-spacing: 0.32em;
  text-transform: uppercase;
  color: rgba(215,173,88,0.8);
}
.enter-cn {
  font-family: var(--serif);
  font-size: 18px;
  letter-spacing: 0.12em;
  font-weight: 500;
}
.enter-arrow {
  font-family: var(--latin);
  color: var(--gold);
  font-size: 22px;
  transition: transform 0.3s ease;
}
.enter-btn:hover .enter-arrow { transform: translateX(6px); }

/* THEME SURFACE OVERRIDES */
body {
  background: var(--bg);
  color: var(--text);
}
body:not(.theme-suspense) .grain {
  opacity: 0.055;
  mix-blend-mode: multiply;
}
body.theme-noir .grain,
body.theme-cyberpunk .grain {
  opacity: 0.12;
  mix-blend-mode: overlay;
}
body.theme-republic .grain {
  opacity: 0.09;
  mix-blend-mode: multiply;
}
.brand-cn,
h1,
.section-title,
.outline-row,
.cast-name,
.enter-btn,
.copy-col h1,
.interaction-title {
  color: var(--text);
}
h1 {
  font-family: var(--font-title);
}
body:not(.theme-suspense) h1,
body:not(.theme-suspense) .copy-col h1 {
  text-shadow: 0 14px 48px rgba(72,52,42,0.12);
}
body.theme-suspense h1,
body.theme-suspense .copy-col h1 {
  text-shadow: 0 18px 58px rgba(0,0,0,0.42), 0 0 28px rgba(135,170,190,0.08);
}
body.theme-noir h1,
body.theme-noir .copy-col h1 {
  text-shadow: 0 18px 56px rgba(0,0,0,0.62), 0 0 1px rgba(255,255,255,0.24);
}
body.theme-cyberpunk h1,
body.theme-cyberpunk .copy-col h1 {
  text-shadow: 0 18px 58px rgba(0,0,0,0.52), 0 0 22px rgba(80,215,255,0.12);
}
.brand-glyph,
.chapter,
.section-label,
.hero-sub,
.meta-dot,
.outline-num,
.outline-arrow,
.nav-arrow,
.enter-arrow,
.meta-emotion,
.typed::after,
.progress-label,
.enter-label,
.choice-btn em,
.interaction-type {
  color: var(--accent);
}
.meta-dot {
  background: var(--accent);
  box-shadow: 0 0 14px var(--accent-soft);
}
.quote {
  color: var(--text);
  text-shadow: 0 0 30px var(--accent-soft);
}
.meta-pill,
.progress-item,
.cast-card,
.scene-card,
.interaction-card,
.finale-result {
  background: var(--card);
  border-color: var(--border);
  box-shadow: var(--shadow);
}
.meta-pill {
  color: var(--text);
}
.progress-panel {
  border-color: var(--border);
  background: var(--border-soft);
  border-radius: var(--radius);
}
.progress-value {
  color: var(--text);
}
.progress-track {
  background: var(--border-soft);
}
.progress-track span {
  background: linear-gradient(90deg, var(--accent-soft), var(--accent));
}
.progress-note,
.outline-plot,
.logline,
.footer,
.back,
.nav-link,
.scene-counter,
.interaction-count,
.scene-entry-note,
.interaction-card p,
.finale-result {
  color: var(--muted);
}
.section-header,
.meta-row,
.interaction-panel,
.finale-panel,
.scene-nav,
.footer {
  border-color: var(--border-soft);
}
.outline-row {
  border-radius: var(--radius);
}
.outline-row:hover {
  background: var(--accent-soft);
  border-color: var(--border);
}
.cast-card,
.scene-ref,
.choice-btn,
.interaction-card,
.finale-result {
  border-color: var(--border);
  border-radius: var(--radius);
}
.chip,
.scene-ref {
  color: var(--text);
  background: var(--accent-soft);
  border-color: var(--border);
}
.scene-ref:hover,
.back:hover,
.nav-link:hover {
  color: var(--accent);
  border-color: var(--accent);
}
.image-slot {
  background: var(--slot-bg);
  border-color: var(--border);
  border-radius: var(--radius);
  box-shadow: var(--shadow);
}
.image-slot::before {
  content: "";
  position: absolute;
  inset: 0;
  pointer-events: none;
  background:
    linear-gradient(90deg, transparent 0 48%, var(--grid-line) 49% 51%, transparent 52% 100%),
    radial-gradient(circle at 24% 28%, var(--accent-soft), transparent 24%);
  opacity: 0.55;
}
.image-slot-inner {
  color: var(--text);
}
.image-slot-frame {
  border-color: var(--border);
  border-radius: calc(var(--radius) - 2px);
}
.image-slot-label,
.image-slot-sub {
  color: var(--muted);
}
.image-slot-sub {
  color: var(--accent);
}
.plot-text {
  color: var(--text);
}
.scene-enter-btn,
.choice-btn,
.enter-btn {
  color: var(--text);
  background: linear-gradient(135deg, var(--accent-soft), var(--card));
  border-color: var(--border);
  border-radius: 999px;
}
.choice-btn {
  border-radius: var(--radius);
}
.scene-enter-btn:hover:not(:disabled),
.choice-btn:hover,
.enter-btn:hover {
  border-color: var(--accent);
  box-shadow: var(--shadow);
}
.choice-btn.is-used {
  background: linear-gradient(135deg, var(--accent-soft), var(--card));
  border-color: var(--accent);
}
.finale-result {
  background: var(--accent-soft);
  border-left-color: var(--accent);
}

/* THEME-SPECIFIC TEXTURE DETAILS */
body.theme-wuxia::before {
  background:
    radial-gradient(ellipse at 16% 10%, rgba(38,55,45,0.08), transparent 32%),
    radial-gradient(ellipse at 82% 82%, rgba(157,107,61,0.08), transparent 28%),
    linear-gradient(90deg, rgba(64,51,35,0.028) 1px, transparent 1px),
    linear-gradient(rgba(64,51,35,0.024) 1px, transparent 1px);
  background-size: auto, auto, 72px 72px, 72px 72px;
  opacity: 0.72;
}
body.theme-republic::before {
  background:
    radial-gradient(ellipse at 12% 4%, rgba(155,63,50,0.08), transparent 30%),
    radial-gradient(ellipse at 88% 74%, rgba(143,101,58,0.10), transparent 34%),
    repeating-linear-gradient(0deg, rgba(79,54,36,0.030) 0 1px, transparent 1px 12px),
    linear-gradient(90deg, rgba(79,54,36,0.035) 1px, transparent 1px);
  background-size: auto, auto, auto, 84px 84px;
  opacity: 0.74;
}
body.theme-noir::before {
  background:
    linear-gradient(108deg, rgba(255,255,255,0.12) 0 10%, transparent 10% 34%, rgba(255,255,255,0.035) 34% 42%, transparent 42% 100%),
    repeating-linear-gradient(90deg, rgba(255,255,255,0.018) 0 1px, transparent 1px 18px),
    radial-gradient(circle at 82% 18%, rgba(255,255,255,0.08), transparent 28%);
  opacity: 0.72;
}
body.theme-cyberpunk::before {
  background:
    radial-gradient(circle at 16% 10%, rgba(80,215,255,0.14), transparent 32%),
    radial-gradient(circle at 88% 78%, rgba(255,81,191,0.11), transparent 30%),
    linear-gradient(90deg, rgba(104,195,255,0.035) 1px, transparent 1px),
    linear-gradient(rgba(255,81,191,0.020) 1px, transparent 1px);
  background-size: auto, auto, 72px 72px, 72px 72px;
  opacity: 0.82;
}
body.theme-suspense .image-slot::before {
  background:
    repeating-linear-gradient(90deg, rgba(255,255,255,0.026) 0 1px, transparent 1px 12px),
    radial-gradient(circle at 54% 38%, rgba(135,170,190,0.14), transparent 34%),
    linear-gradient(180deg, rgba(255,255,255,0.05), transparent 32%);
  opacity: 0.62;
}
body.theme-romance .image-slot::before {
  background:
    radial-gradient(circle at 38% 30%, rgba(255,255,255,0.88), transparent 18%),
    linear-gradient(135deg, rgba(255,255,255,0.25), transparent 45%);
  opacity: 0.8;
}
body.theme-wuxia .image-slot::before {
  background:
    radial-gradient(ellipse at 28% 40%, rgba(31,48,39,0.13), transparent 31%),
    radial-gradient(ellipse at 70% 30%, rgba(157,107,61,0.10), transparent 27%),
    repeating-linear-gradient(0deg, rgba(64,51,35,0.030) 0 1px, transparent 1px 7px);
  opacity: 0.76;
}
body.theme-republic .image-slot::before {
  background:
    radial-gradient(circle at 28% 28%, rgba(255,248,231,0.34), transparent 22%),
    repeating-linear-gradient(0deg, rgba(79,54,36,0.030) 0 1px, transparent 1px 7px),
    repeating-linear-gradient(90deg, rgba(79,54,36,0.045) 0 1px, transparent 1px 22px);
  opacity: 0.66;
}
body.theme-noir .image-slot::before {
  background:
    linear-gradient(108deg, rgba(255,255,255,0.24) 0 11%, transparent 11% 38%, rgba(255,255,255,0.08) 38% 46%, transparent 46% 100%),
    repeating-linear-gradient(90deg, rgba(255,255,255,0.035) 0 1px, transparent 1px 10px);
  opacity: 0.72;
}
body.theme-cyberpunk .image-slot::before {
  background:
    radial-gradient(circle at 28% 30%, rgba(80,215,255,0.18), transparent 27%),
    radial-gradient(circle at 74% 66%, rgba(255,81,191,0.14), transparent 30%),
    linear-gradient(90deg, transparent 0 48%, rgba(80,215,255,0.16) 49% 51%, transparent 52% 100%);
  opacity: 0.72;
}
body.theme-comedy .image-slot::before {
  background:
    radial-gradient(circle at 30% 36%, rgba(255,203,92,0.24), transparent 24%),
    radial-gradient(circle at 76% 64%, rgba(82,162,154,0.14), transparent 28%);
  opacity: 0.78;
}
body.theme-neutral .image-slot::before {
  background:
    radial-gradient(circle at 34% 32%, rgba(255,255,255,0.45), transparent 26%),
    linear-gradient(135deg, rgba(111,116,104,0.08), transparent 44%);
  opacity: 0.72;
}

body.theme-romance .meta-emotion,
body.theme-comedy .meta-emotion,
body.theme-neutral .meta-emotion {
  font-family: var(--serif);
  font-size: 22px;
}
body.theme-wuxia .meta-emotion {
  font-size: 30px;
}
body.theme-noir .meta-emotion,
body.theme-cyberpunk .meta-emotion,
body.theme-suspense .meta-emotion {
  font-family: var(--serif);
  font-size: 22px;
}
body.theme-republic .outline-row,
body.theme-republic .cast-card,
body.theme-republic .progress-panel {
  box-shadow: inset 0 0 0 1px rgba(79,54,36,0.045), var(--shadow);
}
body.theme-wuxia .outline-row,
body.theme-wuxia .cast-card,
body.theme-wuxia .progress-panel {
  box-shadow: inset 0 0 0 1px rgba(255,255,255,0.28), var(--shadow);
}
body.theme-noir .outline-row,
body.theme-noir .cast-card,
body.theme-noir .progress-panel {
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.05), var(--shadow);
}
body.theme-cyberpunk .outline-row,
body.theme-cyberpunk .cast-card,
body.theme-cyberpunk .progress-panel,
body.theme-cyberpunk .choice-btn {
  box-shadow: inset 0 0 0 1px rgba(80,215,255,0.035), var(--shadow);
}
"""


# ---------- Public site API ------------------------------------------------


def build_website(scenes, style):
    """Render an immersive multi-page HTML site for a storyboard.

    Output layout (overwrites previous run):
        static/output/site/
            index.html          — intro (剧情介绍 + 人物列表) + ENTER button
            scene-01.html       — background placeholder, scene name, plot, nav
            scene-02.html
            ...

    Args:
        scenes: list of dicts with keys
                scene_name, plot, characters, emotion, image_prompt
        style:  style key (e.g. "cyberpunk") or a label string

    Returns the absolute path to the site directory.
    """
    style_label = STYLE_NAMES.get(style, style)
    site_dir = os.path.join(OUTPUT_DIR, "site")

    if os.path.exists(site_dir):
        # Clear HTML files at the root but preserve subdirs (e.g. images/)
        # so auto_generate_images output survives a re-render.
        for name in os.listdir(site_dir):
            path = os.path.join(site_dir, name)
            if os.path.isfile(path):
                os.remove(path)
    else:
        os.makedirs(site_dir, exist_ok=True)

    _render_site(scenes, style_label, site_dir)
    return site_dir


def pack_and_download(site_folder):
    """Zip everything under site_folder into static/output/result.zip.

    Returns the download URL (relative to Flask's static route).
    Safe to call inside or outside a request context.
    """
    zip_path = os.path.join(OUTPUT_DIR, "result.zip")
    if os.path.exists(zip_path):
        os.remove(zip_path)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _, files in os.walk(site_folder):
            for name in files:
                full = os.path.join(root, name)
                rel = os.path.relpath(full, site_folder)
                zf.write(full, rel)

    try:
        return url_for("static", filename="output/result.zip")
    except RuntimeError:
        return "/static/output/result.zip"


# ---------- AI image generation (Volcengine Ark / 即梦 Seedream) -----------


def auto_generate_images(scenes):
    """Generate one AI image per scene via Volcengine Ark (即梦 Seedream).

    For each scene with a non-empty image_prompt, calls the Ark text-to-image
    endpoint and saves the result under static/output/site/images/scene-NN.<ext>.

    Required env: ARK_API_KEY (Bearer token from the Volcengine console).
    Optional env:
      JIMENG_MODEL_ID    - Ark model id, default "doubao-seedream-3-0-t2i-250415"
      JIMENG_IMAGE_SIZE  - "1024x1024" (default) / "1024x1536" / "2048x2048"

    Sequential calls. Per-scene errors are captured so one bad prompt does not
    abort the batch (Ark may reject prompts that hit content moderation).

    Returns a list of dicts: {"index": int, "path": str|None, "error": str|None}
    """
    api_key = os.environ.get("ARK_API_KEY")
    if not api_key:
        raise RuntimeError("ARK_API_KEY 未设置 (请填入火山方舟 API key)")

    model_id = os.environ.get("JIMENG_MODEL_ID", "doubao-seedream-3-0-t2i-250415")
    size = os.environ.get("JIMENG_IMAGE_SIZE", "1024x1024")

    images_dir = os.path.join(OUTPUT_DIR, "site", "images")
    os.makedirs(images_dir, exist_ok=True)

    results = []
    for i, scene in enumerate(scenes, start=1):
        prompt = (scene.get("image_prompt") or "").strip()
        if not prompt:
            results.append({"index": i, "path": None, "error": "image_prompt 为空"})
            continue

        try:
            content, ext = _call_jimeng_api(api_key, model_id, prompt, size)
            filename = f"scene-{i:02d}.{ext}"
            filepath = os.path.join(images_dir, filename)
            with open(filepath, "wb") as f:
                f.write(content)
            results.append({"index": i, "path": filepath, "error": None})
        except Exception as e:
            results.append({"index": i, "path": None, "error": str(e)})

    return results


def _call_jimeng_api(api_key, model_id, prompt, size):
    """POST to Ark images endpoint. Return (image_bytes, file_extension)."""
    import base64
    import urllib.error
    import urllib.request

    endpoint = "https://ark.cn-beijing.volces.com/api/v3/images/generations"
    body = json.dumps({
        "model": model_id,
        "prompt": prompt,
        "size": size,
        "n": 1,
        "response_format": "url",
    }).encode("utf-8")

    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Ark HTTP {e.code}: {detail}")

    items = payload.get("data") or []
    if not items:
        raise RuntimeError(f"Ark 响应无 data: {payload}")
    first = items[0]

    if first.get("url"):
        return _download_url(first["url"])
    if first.get("b64_json"):
        return base64.b64decode(first["b64_json"]), "png"

    raise RuntimeError(f"Ark 响应无 url/b64_json: {first}")


def _download_url(url):
    """Download an image URL. Return (bytes, inferred_extension)."""
    import urllib.request

    with urllib.request.urlopen(url, timeout=60) as resp:
        content = resp.read()
        ctype = (resp.headers.get("Content-Type") or "").lower()

    if "png" in ctype:
        ext = "png"
    elif "webp" in ctype:
        ext = "webp"
    elif "jpeg" in ctype or "jpg" in ctype:
        ext = "jpg"
    else:
        lower = url.split("?")[0].lower()
        if lower.endswith(".png"):
            ext = "png"
        elif lower.endswith(".webp"):
            ext = "webp"
        else:
            ext = "jpg"

    return content, ext


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
