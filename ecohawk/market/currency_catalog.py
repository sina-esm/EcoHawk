"""Arzhaam assets grouped for the currency and crypto sections."""

from ecohawk.valuation import Instrument, Unit


CURRENCY_GROUPS = {
    "fiat": {
        "usd": (Instrument.USD_FREE_MARKET, Unit.USD, "دلار بازار آزاد"),
        "eur": (Instrument.EUR_FREE_MARKET, Unit.EUR, "یورو"),
        "aed": (Instrument.AED_FREE_MARKET, Unit.AED, "درهم امارات"),
        "gbp": (Instrument.GBP_FREE_MARKET, Unit.GBP, "پوند بریتانیا"),
        "try": (Instrument.TRY_FREE_MARKET, Unit.TRY, "لیر ترکیه"),
        "cny": (Instrument.CNY_FREE_MARKET, Unit.CNY, "یوان چین"),
        "cad": (Instrument.CAD_FREE_MARKET, Unit.CAD, "دلار کانادا"),
        "iqd": (Instrument.IQD_FREE_MARKET, Unit.IQD, "دینار عراق"),
    },
    "tether": {"usdt": (Instrument.USDT_IRAN, Unit.USDT, "تتر")},
    "bitcoin": {"btc": (Instrument.BTC_IRAN, Unit.BTC, "بیت‌کوین")},
    "altcoins": {
        "eth": (Instrument.ETH_IRAN, Unit.ETH, "اتریوم"),
        "bnb": (Instrument.BNB_IRAN, Unit.BNB, "بایننس کوین"),
        "xrp": (Instrument.XRP_IRAN, Unit.XRP, "ریپل"),
        "ltc": (Instrument.LTC_IRAN, Unit.LTC, "لایت‌کوین"),
    },
}
CRYPTO_MARKETS = CURRENCY_GROUPS["tether"] | CURRENCY_GROUPS["bitcoin"] | CURRENCY_GROUPS["altcoins"]
