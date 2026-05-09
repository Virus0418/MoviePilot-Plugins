import base64
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageFilter, ImageOps

from app.log import logger
from app.plugins.mediacovergenerator.utils.color_helper import ColorHelper


def _resolve_canvas_size(resolution_config):
    width, height = 1920, 1080
    if resolution_config:
        width = int(getattr(resolution_config, "width", width))
        height = int(getattr(resolution_config, "height", height))
    return (max(1, width), max(1, height))


def _resolve_overlay_alpha(color_ratio):
    try:
        ratio = float(color_ratio)
    except Exception:
        ratio = 0.8
    ratio = max(0.0, min(1.0, ratio))
    # 控制在低透明区间 0.06~0.18，沿用已有 color_ratio 参数作为映射输入
    return 0.06 + ratio * 0.12


def _resolve_overlay_png(library_name: str) -> Path:
    overlay_dir = Path(__file__).resolve().parent / "png" / "picStyle1"
    direct = overlay_dir / f"{library_name}.png"
    if direct.exists():
        return direct
    # 兼容大小写扩展名
    for candidate in overlay_dir.glob("*"):
        if candidate.is_file() and candidate.stem == library_name and candidate.suffix.lower() == ".png":
            return candidate
    return Path("")


def create_style_static_5(
    image_path,
    title,
    font_path,
    font_size=(170, 75),
    font_offset=(0, 40, 40),
    blur_size=50,
    color_ratio=0.8,
    resolution_config=None,
    bg_color_config=None,
    library_name=None,
):
    try:
        # 保持与现有样式统一签名，便于主流程无差异调用
        _ = (title, font_path, font_size, font_offset)

        if not library_name:
            logger.warning("create_style_static_5: library_name 为空，无法匹配 overlay png，跳过生成")
            return False

        canvas_size = _resolve_canvas_size(resolution_config)
        src = Image.open(image_path).convert("RGB")
        bg = ImageOps.fit(src, canvas_size, method=Image.Resampling.LANCZOS)

        scaled_blur = int(max(8, float(blur_size) * (canvas_size[1] / 1080.0)))
        bg = bg.filter(ImageFilter.GaussianBlur(radius=scaled_blur))
        canvas = bg.convert("RGBA")

        tint = ColorHelper.get_background_color(
            src,
            color_mode=(bg_color_config or {}).get("mode", "auto"),
            custom_color=(bg_color_config or {}).get("custom_color"),
            config_color=(bg_color_config or {}).get("config_color"),
        )
        tint = ColorHelper.darken_color(tint, 0.75)
        overlay_alpha = _resolve_overlay_alpha(color_ratio)
        tint_layer = Image.new(
            "RGBA",
            canvas_size,
            (tint[0], tint[1], tint[2], int(255 * overlay_alpha)),
        )
        canvas = Image.alpha_composite(canvas, tint_layer)

        overlay_png = _resolve_overlay_png(str(library_name).strip())
        if not overlay_png:
            logger.warning(f"create_style_static_5: 未找到匹配的 png，已跳过。library={library_name}")
            return False

        top = Image.open(overlay_png).convert("RGBA")
        # 不裁切：仅按比例缩放到可完整容纳画布的尺寸，并居中叠加
        top = ImageOps.contain(top, canvas_size, method=Image.Resampling.LANCZOS)
        top_layer = Image.new("RGBA", canvas_size, (0, 0, 0, 0))
        x = (canvas_size[0] - top.width) // 2
        y = (canvas_size[1] - top.height) // 2
        top_layer.paste(top, (x, y), top)

        merged = Image.alpha_composite(canvas, top_layer)
        buf = BytesIO()
        merged.save(buf, format="PNG", optimize=True)
        return base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception as e:
        logger.error(f"create_style_static_5 failed: {e}", exc_info=True)
        return False
