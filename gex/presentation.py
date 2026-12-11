"""GEX board projection, charts and broadcast text."""

from io import BytesIO
import math

from . import model as g
from .i18n import Translator
from .providers import PROVIDER_LABELS

from .theme import DARK

UP = "#63cb9c"
DOWN = "#ff8192"
INK = "#f1f3f5"
MUTED = "#a6acb4"
PANEL = "#15171a"


def board_data(snapshot, analysis, full=False, previous=None):
    day = snapshot.captured.astimezone(g.NY).date()
    expiry = snapshot.expirations[0] if snapshot.expirations else None
    if expiry is None:
        front = {"title_key": "chart.near", "expiry": None, "levels": [], "valid": 0, "expected": 0}
    else:
        title = "chart.0dte" if expiry == day else "chart.nearest"
        front = g.scope(snapshot, title, expiry)
    front["put_call"] = g.put_call_activity(snapshot, expiry)
    if full:
        label = "chart.all" if snapshot.loaded == snapshot.expirations else "chart.loaded"
        whole = g.scope(snapshot, label) | {"captured": snapshot.captured.isoformat(),
                                          "loaded": len(snapshot.loaded), "total": len(snapshot.expirations),
                                          "put_call": g.put_call_activity(snapshot)}
    else:
        same_provider = previous and previous["provider"] == snapshot.provider
        same_day = same_provider and previous["session"] == day.isoformat()
        whole = previous.get("all") if same_day else None
    return {"symbol": snapshot.symbol, "spot": snapshot.spot, "kind": snapshot.quote_label,
            "change_pct": snapshot.change_pct,
            "provider": snapshot.provider, "source": PROVIDER_LABELS.get(snapshot.provider, snapshot.provider),
            "session": day.isoformat(), "captured": snapshot.captured.isoformat(),
            "quote_at": snapshot.quote_at.isoformat() if snapshot.quote_at else None,
            "front": front, "all": whole, "view": analysis["view_pct"] / 100,
            "near": analysis["near_pct"] / 100, "warnings": snapshot.warnings}


def near_levels(levels, spot, near):
    positive = [(k, v) for k, v in levels if spot <= k <= spot * (1 + near) and v > g.ZERO]
    negative = [(k, v) for k, v in levels if spot * (1 - near) <= k <= spot and v < -g.ZERO]
    return (sorted(positive, key=lambda item: (-item[1], item[0]))[:2],
            sorted(negative, key=lambda item: (item[1], -item[0]))[:2])


def far_walls(levels, spot, near):
    far_positive = [(k, v) for k, v in levels if k > spot * (1 + near) and v > g.ZERO]
    far_negative = [(k, v) for k, v in levels if k < spot * (1 - near) and v < -g.ZERO]
    return (max(far_positive, key=lambda item: item[1], default=None),
            min(far_negative, key=lambda item: item[1], default=None))


def display_level(k):
    return f"{k:,.2f}".rstrip("0").rstrip(".")


def display_price(price):
    return f"{price:,.2f}"


def level_text(item):
    k, value = item
    return f"{display_level(k)} ({value:+,.1f}M)"


def scope_title(scope, translate):
    key = scope["title_key"]
    if key == "chart.nearest":
        return translate(key, date=f"{scope['expiry']:%m-%d}")
    if key == "chart.loaded":
        return translate(key, loaded=scope["loaded"], total=scope["total"])
    return translate(key)


def read_view(card, colors=DARK):
    spot, front = card["spot"], card["front"]
    levels = dict(front["levels"])
    flip = g.flip_nearby(levels, spot)
    if flip:
        side = flip_side(spot, flip)
        direction = {"above": 1, "below": -1, "at": 0}[side]
    else:
        total = math.fsum(levels.values())
        direction = 1 if total > g.ZERO else -1 if total < -g.ZERO else 0
    if not levels:
        state, color = "state.unconfirmed", colors.muted
    elif direction > 0:
        state, color = "state.positive", colors.up_text
    elif direction < 0:
        state, color = "state.negative", colors.down_text
    else:
        state, color = "state.neutral", colors.muted
    return flip, state, color, *near_levels(front["levels"], spot, card["near"])


def flip_side(spot, flip):
    if spot == flip.estimate:
        return "at"
    return "above" if spot > flip.estimate else "below"


def trader_summary(card, mode="overview", translate=None):
    t = translate or Translator()
    spot = card["spot"]
    flip, state, _, positive, negative = read_view(card)
    fields = {"quote": t(card["kind"]), "price": display_price(spot), "state": t(state)}
    if flip:
        first = t(f"summary.{flip_side(spot, flip)}", flip=display_price(flip.estimate), **fields)
    else:
        first = t("summary.no_flip" if card["front"]["levels"] else "summary.wait", **fields)
    conditions = []
    if positive:
        up = [display_level(point[0]) for point in sorted(positive)]
        conditions.append(t("summary.up_pair", level=up[0], next=up[1]) if len(up) == 2
                          else t("summary.up_one", level=up[0]))
    if negative and mode == "overview":
        down = [display_level(point[0]) for point in sorted(negative, reverse=True)]
        conditions.append(t("summary.down_pair", level=down[0], next=down[1]) if len(down) == 2
                          else t("summary.down_one", level=down[0]))
    if len(conditions) == 2:
        second = t("summary.both", up=conditions[0], down=conditions[1])
    elif conditions:
        second = t("summary.one", condition=conditions[0])
    else:
        second = t("summary.none_long" if mode == "long" else "summary.none", percent=f"{card['near']:.0%}")
    return first, second


def distance_pct(spot, flip):
    return (spot / flip.estimate - 1) * 100 if flip and flip.estimate > 0 else None


def clipboard_report(card, mode="overview", translate=None, *, crowding=None):
    t = translate or Translator()
    flip, state, _, positive, negative = read_view(card)
    distance = distance_pct(card["spot"], flip)
    if distance is None:
        flip_text = t("level.no_flip")
    else:
        flip_text = f"{display_price(flip.estimate)} · {t('level.distance', distance=f'{distance:+.2f}%')}"
    lines = [
        t("copy.header", symbol=card["symbol"], expiry=scope_title(card["front"], t),
          quote=t(card["kind"]), price=display_price(card["spot"]), source=t(card["source"])),
        f"Flip {flip_text} · {t(state)}",
        f"{t('level.positive')}  " + (" / ".join(map(level_text, positive)) or t("copy.none")),
    ]
    if mode == "overview":
        lines.append(f"{t('level.negative')}  " + (" / ".join(map(level_text, negative)) or t("copy.none")))
    lines.extend(trader_summary(card, mode, t))
    if crowding is not None:
        pieces = []
        volume = crowding["volume"]
        if volume.get("average") is not None:
            pieces.append(t("crowd.copy_short", etf=crowding["equity"], date=volume["date"],
                            value=f'{volume["average"]:.1f}%'))
        ratio = (card["front"].get("put_call") or {}).get("oi")
        if ratio is not None:
            pieces.append(t("crowd.copy_pc", value=f"{ratio:.2f}"))
        cot = crowding["cot"]
        rank = cot.get("leveraged", {}).get("percentile")
        if rank is not None:
            pieces.append(t("crowd.copy_cot", future=crowding["future"], date=cot["date"], value=f"{rank:.1f}%"))
        if pieces:
            lines.append(t("crowd.copy", values=" · ".join(pieces)))
    return "\n".join(lines)


def axis_bounds(card):
    spot = card["spot"]
    low, high = spot * (1 - card["view"]), spot * (1 + card["view"])
    for panel in (card["front"], card.get("all")):
        if not panel:
            continue
        up, down = near_levels(panel["levels"], spot, card["near"])
        for strike, _ in (*up, *down):
            padding = spot * .003
            low, high = min(low, strike - padding), max(high, strike + padding)
    return low, high


def label_heights(points, low, high, reference_lines):
    span = high - low
    lower, upper = low + span * .025, high - span * .025
    blocked = [(line, span * .029) for line in reference_lines if low <= line <= high]
    label_gap = span * .052
    epsilon = span * 1e-9
    for point in sorted(points, key=lambda item: (-abs(item[1]), item[0])):
        strike, _ = point
        edges = [edge for center, radius in blocked for edge in (center - radius, center + radius)]
        candidates = [min(upper, max(lower, strike)), lower, upper, *edges]
        safe = [y for y in candidates if lower <= y <= upper
                and all(abs(y - center) >= radius - epsilon for center, radius in blocked)]
        if safe:
            y = min(safe, key=lambda candidate: abs(candidate - strike))
            blocked.append((y, label_gap))
            yield point, y


def dashboard_chart(card, colors=DARK, dpi=145):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FuncFormatter, MaxNLocator
    from PIL import Image

    fig = Figure(figsize=(11.2, 4.05), dpi=dpi, facecolor=colors.panel)
    FigureCanvasAgg(fig)
    left, right = fig.subplots(1, 2, sharey=True)
    low, high = axis_bounds(card)
    spot = card["spot"]
    for ax, panel in zip((left, right), (card["front"], card.get("all"))):
        ax.set_facecolor(colors.panel)
        ax.set_ylim(low, high)
        ax.axvline(0, color=colors.border, linewidth=.75)
        ax.yaxis.set_major_locator(MaxNLocator(7))
        ax.yaxis.set_major_formatter(FuncFormatter(lambda x, _: display_level(x)))
        ax.xaxis.set_major_locator(MaxNLocator(5))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda x, _: f"{x:,.0f}M" if x else "0"))
        ax.tick_params(colors=colors.muted, labelsize=8, length=0, pad=6)
        ax.grid(axis="x", color=colors.grid, alpha=.9, linewidth=.75, zorder=0)
        for spine in ax.spines.values():
            spine.set_visible(False)
        ax.axhline(spot, color=colors.blue, linestyle="--", linewidth=1.0, zorder=4)
        if not panel or not panel["levels"]:
            ax.set_xticks([])
            ax.set_axisbelow(True)
            continue
        visible = [(k, v) for k, v in panel["levels"] if low <= k <= high and abs(v) > g.ZERO]
        if visible:
            xs, vals = zip(*visible)
            bar_height = (high - low) * .014
            heights = [min([bar_height, *[abs(x - xs[j]) * .72 for j in (i - 1, i + 1)
                                           if 0 <= j < len(xs)]]) for i, x in enumerate(xs)]
            ax.barh(xs, vals, height=heights, color=[colors.up if v > 0 else colors.down for v in vals], zorder=2)
            vmin, vmax = min(0, *vals), max(0, *vals)
            width = vmax - vmin or 1
            ax.set_xlim(vmin - width * .60, vmax + width * .60)
        flip = g.flip_nearby(dict(panel["levels"]), spot)
        reference_lines = [spot]
        if flip and low <= flip.estimate <= high:
            reference_lines.append(flip.estimate)
            ax.axhline(flip.estimate, color=colors.gold, linestyle=":", linewidth=1.2, zorder=4)
        for sign, points in zip((1, -1), near_levels(panel["levels"], spot, card["near"])):
            peak = max((pair for pair in visible if sign * pair[1] > 0),
                       key=lambda pair: abs(pair[1]), default=None)
            if peak and peak not in points:
                points = [*points, peak]
            for (strike, value), y in label_heights(points, low, high, reference_lines):
                ax.annotate(level_text((strike, value)), (value, strike), xytext=(value, y),
                            textcoords="data", ha="left" if sign > 0 else "right", va="center",
                            color=colors.up_text if sign > 0 else colors.down_text, fontsize=9, zorder=5,
                            bbox={"facecolor": colors.label_bg, "alpha": .85, "edgecolor": "none", "pad": 1.8},
                            arrowprops={"arrowstyle": "-", "color": colors.muted, "lw": .55, "shrinkA": 0})
    fig.subplots_adjust(left=.092, right=.987, bottom=.09, top=.975, wspace=.23)
    memory = BytesIO()
    fig.savefig(memory, format="png", facecolor=colors.panel)
    memory.seek(0)
    with Image.open(memory) as image:
        return image.copy()
