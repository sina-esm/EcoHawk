from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from ecohawk.valuation import Instrument, Quote, ValuationUnavailable

from .services import load_radar


class ValuationView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    instrument: Instrument = Instrument.GOLD_18_IRAN

    @method_decorator(never_cache)
    def get(self, request):
        snapshot = load_radar()
        try:
            result = snapshot.value(self.instrument)
        except ValuationUnavailable as exc:
            payload = {
                "code": exc.code,
                "detail": str(exc),
                "is_mock": snapshot.is_mock,
                "as_of": snapshot.as_of.isoformat(),
            }
            last_quote = snapshot.quotes.get(self.instrument)
            if last_quote is not None:
                payload["last_quote"] = _quote_payload(last_quote)
            return Response(payload, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        payload = {
            "instrument": result.instrument.value,
            "currency": "toman",
            "unit": result.unit.value,
            "intrinsic_value": format(result.intrinsic_toman, "f"),
            "market_price": format(result.market_toman, "f"),
            "premium": format(result.premium_toman, "f"),
            "premium_percent": format(result.premium_percent, "f"),
            "as_of": result.as_of.isoformat(),
            "is_mock": result.is_mock,
            "formula_version": result.formula_version,
            "valuation_basis": result.basis.value,
            "quotes": [_quote_payload(quote) for quote in result.quotes],
        }
        if result.coin_spec is not None:
            payload["coin_spec"] = {
                "weight_grams": format(result.coin_spec.weight_grams, "f"),
                "fineness": format(result.coin_spec.fineness, "f"),
                "reference": result.coin_spec.reference,
                "is_mock": result.coin_spec.is_mock,
            }
        return Response(payload)


def _quote_payload(quote: Quote) -> dict[str, str]:
    return {
        "instrument": quote.instrument.value,
        "price": format(quote.price, "f"),
        "currency": quote.currency.value,
        "unit": quote.unit.value,
        "kind": quote.kind.value,
        "provider": quote.provider,
        "observed_at": quote.observed_at.isoformat(),
        "retrieved_at": quote.retrieved_at.isoformat(),
    }
