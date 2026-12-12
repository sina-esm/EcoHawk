"""Render observations to a Telegram-ready PNG without a GUI backend."""

from datetime import datetime
from io import BytesIO
from zoneinfo import ZoneInfo

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.dates import AutoDateLocator, DateFormatter
from matplotlib.figure import Figure
from matplotlib.ticker import FuncFormatter, MaxNLocator

from ecohawk.valuation import Currency, Quote

from .services import CHART_WINDOW


TEHRAN = ZoneInfo("Asia/Tehran")
LABELS = {Currency.TOMAN: "Toman", Currency.IRR: "IRR", Currency.USD: "USD"}


def render_price_chart(quotes: tuple[Quote, ...], *, symbol: str, as_of: datetime) -> bytes:
    figure = Figure(figsize=(8, 4.2), dpi=140, facecolor="#141419", layout="constrained")
    axis = figure.subplots()
    axis.set_facecolor("#1c1c23")
    latest = quotes[-1]
    axis.set_title(f"{symbol.upper()} · 24h", loc="left", color="#f3f3f6", pad=12)
    axis.set_ylabel(f"{LABELS[latest.currency]} per {latest.unit.value}", color="#d1d1dc")
    axis.set_xlabel("Tehran time", color="#d1d1dc")
    axis.tick_params(colors="#d1d1dc", labelsize=9)
    for spine in axis.spines.values():
        spine.set_color("#43434f")
    axis.grid(axis="y", color="#43434f", alpha=0.65)
    axis.set_axisbelow(True)
    axis.xaxis.set_major_locator(AutoDateLocator(tz=TEHRAN, minticks=4, maxticks=7))
    axis.xaxis.set_major_formatter(DateFormatter("%H:%M", tz=TEHRAN))
    axis.yaxis.set_major_locator(MaxNLocator(nbins=5))
    axis.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.8f}".rstrip("0").rstrip(".")))
    axis.set_xlim(as_of - CHART_WINDOW, as_of)
    axis.scatter([quote.observed_at for quote in quotes], [float(quote.price) for quote in quotes], s=23, color="#ff565f")
    with BytesIO() as output:
        FigureCanvasAgg(figure).print_png(output)
        return output.getvalue()
