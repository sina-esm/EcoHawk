"""Versioned specifications for the instruments shown in the live radar."""

from decimal import Decimal

from ecohawk.valuation import CoinSpec


# KM 1264, corroborated by the Iran Center of Exchange spokesperson on 2024-04-28.
IMAMI_COIN_SPEC = CoinSpec(
    weight_grams=Decimal("8.136"),
    fineness=Decimal("0.900"),
    reference="https://www.ngccoin.com/price-guide/world/iran-azadi-km-1264-1370-1375-cuid-1202582-duid-1477685",
    is_mock=False,
)
