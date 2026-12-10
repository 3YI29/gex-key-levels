"""Render a shareable board from the currently displayed data."""
def save_board(path, colors, chart, *, title, meta, metrics, headings, summary, footer,
               watchlist_title, watchlist, sentiment, font_family):
    """Compose a 2800px-wide PNG independently of the window size and screen scaling."""
    from matplotlib import font_manager
    from PIL import Image, ImageDraw, ImageFont

    fonts = {}
    for size, bold in ((49, True), (32, True), (26, True), (24, False), (21, False)):
        font_path = font_manager.findfont(
            font_manager.FontProperties(family=[font_family, "DejaVu Sans"], weight="bold" if bold else "normal"))
        fonts[size] = ImageFont.truetype(font_path, size)

    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    width, left, right = 2800, 395, 2746

    def wrap(value, size, available):
        lines = []
        for paragraph in value.split("\n"):
            current = ""
            for char in paragraph:
                if current and probe.textlength(current + char, font=fonts[size]) > available:
                    # Prefer a word boundary, while permitting wrapping in CJK text.
                    first, sep, last = current.rpartition(" ")
                    lines.append(first if sep else current)
                    current = (last if sep else "") + char
                else:
                    current += char
            lines.append(current)
        return lines

    meta_lines = wrap(meta, 24, right - left - 48)
    summary_lines = wrap(summary, 24, right - left - 48)
    footer_lines = wrap(footer, 21, right - left - 48)
    chart.thumbnail((right - left - 22, 1000), Image.Resampling.LANCZOS)
    chart_heading_y = 322 + 32 * (len(meta_lines) + len(summary_lines))
    chart_y = chart_heading_y + 44
    footer_y = chart_y + chart.height + 18
    height = footer_y + 30 * len(footer_lines) + 52
    image = Image.new("RGB", (width, height), colors.ground)
    draw = ImageDraw.Draw(image)

    def text(x, y, value, size, color=None):
        draw.text((x, y), value, font=fonts[size], fill=color or colors.text)

    draw.rectangle((36, 32, left - 20, height - 32), fill=colors.panel, outline=colors.rule, width=2)
    draw.rectangle((left, 32, right, height - 32), fill=colors.panel, outline=colors.rule, width=2)
    text(60, 54, watchlist_title, 26)
    for row, (symbol, price, change) in enumerate(watchlist):
        y = 112 + row * 48
        if y > height - 165:
            break
        text(60, y, symbol, 24)
        draw.text((left - 42, y), "  ".join(filter(None, (price, change))), anchor="rt",
                  font=fonts[21], fill=colors.muted)
    for row, line in enumerate(wrap(sentiment, 21, left - 104)):
        text(60, height - 116 + row * 28, line, 21, colors.muted)

    text(left + 24, 50, title, 49)
    for index, line in enumerate(meta_lines):
        text(left + 24, 120 + index * 32, line, 24, colors.muted)
    metric_y = 144 + 32 * len(meta_lines)
    cell = (right - left - 48) // 3
    for i, (label, value, detail) in enumerate(metrics):
        x = left + 24 + i * cell
        draw.rectangle((x, metric_y, x + cell - 12, metric_y + 128), outline=colors.rule, width=2)
        text(x + 16, metric_y + 10, label, 24, (colors.muted, colors.up_text, colors.down_text)[i])
        text(x + 16, metric_y + 44, value, 32)
        for row, line in enumerate(wrap(detail, 21, cell - 44)[:2]):
            text(x + 16, metric_y + 83 + row * 22, line, 21, colors.muted)
    for index, line in enumerate(summary_lines):
        text(left + 24, metric_y + 144 + index * 32, line, 24)
    for index, label in enumerate(headings):
        text(left + 24 + (right - left) // 2 * index, chart_heading_y, label, 26)
    image.paste(chart, (left + (right - left - chart.width) // 2, chart_y))
    for index, line in enumerate(footer_lines):
        text(left + 24, footer_y + index * 30, line, 21, colors.muted)
    image.save(path, format="PNG", dpi=(240, 240))
