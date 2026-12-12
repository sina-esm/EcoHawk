from django.urls import path

from ecohawk.valuation import Instrument

from .api import ValuationView


urlpatterns = [
    path("gold/valuation/", ValuationView.as_view(instrument=Instrument.GOLD_18_IRAN), name="gold-valuation"),
    path("coins/valuation/", ValuationView.as_view(instrument=Instrument.IMAMI_COIN_IRAN), name="coin-valuation"),
]
