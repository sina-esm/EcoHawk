from pathlib import Path


CREATOR_URL = "https://github.com/sina-esm"
ABOUT_IMAGE = Path(__file__).with_name("media") / "about.png"
TAGLINE = "بازار تکان بخورد، EcoHawk خبر می‌دهد."
SLOGANS = (
    "SCAN · بازار را رصد کن",
    "ANALYZE · حرکت را تحلیل کن",
    "HUNT · نوسان غیرعادی را شکار کن",
)
BOT_DESCRIPTION = (
    f"EcoHawk\n{TAGLINE}\n\n"
    + "\n".join(SLOGANS)
    + f"\n\nنرخ، نمودار و هشدار بازار در تلگرام.\nارتباط با سازنده\n{CREATOR_URL}"
)
BOT_SHORT_DESCRIPTION = f"{TAGLINE}\n{CREATOR_URL}"
