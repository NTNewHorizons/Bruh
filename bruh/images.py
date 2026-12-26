"""Image generation: demotivational posters and 'Make it a Quote' cards."""
import io

from PIL import Image, ImageDraw, ImageFont, ImageOps

FONT_CANDIDATES = {
    "serif-bold": ["/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
                   "/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf", "timesbd.ttf"],
    "serif": ["/usr/share/fonts/truetype/liberation/LiberationSerif-Regular.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf", "times.ttf"],
    "sans": ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
             "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf", "segoeui.ttf", "arial.ttf"],
    "sans-italic": ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Oblique.ttf",
                    "/usr/share/fonts/truetype/noto/NotoSans-Italic.ttf", "segoeuii.ttf", "ariali.ttf"],
}


def load_font(style: str, size: int) -> ImageFont.FreeTypeFont:
    for path in FONT_CANDIDATES[style]:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            pass
    return ImageFont.load_default(size=size)


def wrap_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: float) -> list[str]:
    """Word-wrap text to max_width pixels; words that are too long are split by character."""
    lines = []
    for paragraph in text.splitlines() or [""]:
        line = ""
        for word in paragraph.split():
            candidate = f"{line} {word}".strip()
            if draw.textlength(candidate, font=font) <= max_width:
                line = candidate
                continue
            if line:
                lines.append(line)
            line = ""
            for char in word:
                if draw.textlength(line + char, font=font) > max_width and line:
                    lines.append(line)
                    line = ""
                line += char
        lines.append(line)
    return [line for line in lines if line] or [""]


def draw_centered_lines(draw, lines: list[str], font, center_x: float, y: float,
                        line_height: int, fill) -> float:
    for line in lines:
        draw.text((center_x - draw.textlength(line, font=font) / 2, y), line, font=font, fill=fill)
        y += line_height
    return y


def to_png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def build_demotivator(photo: Image.Image, title: str, subtitle: str = "") -> bytes:
    """Classic demotivational poster: black background, white-framed photo, big serif title."""
    border, pad, max_photo_w = 6, 40, 600
    title_font, sub_font = load_font("serif-bold", 48), load_font("serif", 24)
    title_lh, sub_lh = 56, 30

    if photo.width > max_photo_w:
        ratio = max_photo_w / photo.width
        photo = photo.resize((max_photo_w, int(photo.height * ratio)), Image.LANCZOS)

    width = photo.width + (border + pad) * 2
    measure = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    title_lines = wrap_text(measure, title.upper(), title_font, width - pad * 2)
    sub_lines = wrap_text(measure, subtitle, sub_font, width - pad * 2) if subtitle.strip() else []

    height = (pad + photo.height + border * 2 + 20 + len(title_lines) * title_lh
              + (10 + len(sub_lines) * sub_lh if sub_lines else 0) + 30)
    canvas = Image.new("RGB", (width, height), "black")
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([pad - border, pad - border, pad + photo.width + border, pad + photo.height + border],
                   fill="white")
    canvas.paste(photo.convert("RGB"), (pad, pad))

    y = draw_centered_lines(draw, title_lines, title_font, width / 2,
                            pad + photo.height + border + 20, title_lh, "white")
    if sub_lines:
        draw_centered_lines(draw, sub_lines, sub_font, width / 2, y + 10, sub_lh, (180, 180, 180))
    return to_png(canvas)


def build_sheet(items: list[list[Image.Image]], columns: int, cell: tuple[int, int]) -> bytes:
    """Pictures in a numbered grid, for describing many of them with one vision request.
    An item can have several frames, they are drawn side by side in its cell."""
    label, gap = 22, 8
    width, height = cell
    rows = -(-len(items) // columns)
    sheet = Image.new("RGB", (columns * (width + gap), rows * (height + label + gap)), (49, 51, 56))
    draw, font = ImageDraw.Draw(sheet), load_font("sans", 18)
    for i, frames in enumerate(items):
        x, y = i % columns * (width + gap) + gap // 2, i // columns * (height + label + gap) + gap // 2
        draw.text((x, y), str(i + 1), font=font, fill="white")
        part = width // len(frames)
        for frame in frames:
            frame = ImageOps.contain(frame, (part - 2, height))
            sheet.paste(frame, (x + (part - frame.width) // 2, y + label), frame)
            x += part
    return to_png(sheet)


def build_quote(avatar: Image.Image, text: str, display_name: str, username: str, watermark: str) -> bytes:
    """'Make it a Quote' card: grayscale avatar fading into black on the left, quote on the right."""
    width, height = 1200, 630
    text_left, text_right = 520, 1170
    center_x = (text_left + text_right) / 2
    max_text_w = text_right - text_left

    canvas = Image.new("RGB", (width, height), "black")

    # Avatar: grayscale, full height, faded out towards the right.
    photo = avatar.convert("L").resize((height, height), Image.LANCZOS)
    fade_start = int(height * 0.35)
    fade = [255 if x < fade_start else int(255 * (1 - (x - fade_start) / (height - fade_start)) ** 1.5)
            for x in range(height)]
    mask = Image.new("L", (height, 1))
    mask.putdata(fade)
    canvas.paste(photo.convert("RGB"), (0, 0), mask.resize((height, height)))

    draw = ImageDraw.Draw(canvas)
    if len(text) > 500:
        text = text[:500].rstrip() + "…"

    # Pick the biggest quote font that fits.
    for size in (56, 48, 42, 36, 30, 26, 22):
        quote_font = load_font("sans", size)
        line_height = int(size * 1.25)
        lines = wrap_text(draw, text, quote_font, max_text_w)
        if len(lines) * line_height <= 380:
            break
    else:
        max_lines = 380 // line_height
        lines = lines[:max_lines - 1] + [lines[max_lines - 1].rstrip() + "…"]

    name_font, user_font = load_font("sans-italic", 30), load_font("sans", 20)
    block_h = len(lines) * line_height + 20 + 38 + 26
    y = (height - block_h) / 2
    y = draw_centered_lines(draw, lines, quote_font, center_x, y, line_height, "white")
    y = draw_centered_lines(draw, wrap_text(draw, f"- {display_name}", name_font, max_text_w)[:1],
                            name_font, center_x, y + 20, 38, "white")
    draw_centered_lines(draw, [f"@{username}"], user_font, center_x, y, 26, (140, 140, 140))

    footer_font = load_font("sans", 18)
    draw.text((width - 12 - draw.textlength(watermark, font=footer_font), height - 32),
              watermark, font=footer_font, fill=(120, 120, 120))
    return to_png(canvas)

