from django.contrib import admin

from .models import IngestionRun, MarketInstrument, Provider, QuoteObservation, TelegramUser


class ReadOnlyMarketAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(QuoteObservation)
class QuoteObservationAdmin(ReadOnlyMarketAdmin):
    list_display = ("instrument", "provider", "price", "currency", "unit", "observed_at", "retrieved_at")
    list_filter = ("provider", "instrument", "currency")
    list_select_related = ("instrument", "provider")
    ordering = ("-observed_at", "-pk")


@admin.register(MarketInstrument)
class MarketInstrumentAdmin(ReadOnlyMarketAdmin):
    list_display = ("code", "name")


@admin.register(Provider)
class ProviderAdmin(ReadOnlyMarketAdmin):
    list_display = ("code", "name", "is_mock")


@admin.register(TelegramUser)
class TelegramUserAdmin(ReadOnlyMarketAdmin):
    list_display = ("telegram_user_id", "username", "first_started_at", "is_mock")
    search_fields = ("username", "=telegram_user_id")
    list_filter = ("is_mock", "first_started_at")
    ordering = ("-first_started_at", "-pk")

    def get_search_results(self, request, queryset, search_term):
        return super().get_search_results(request, queryset, search_term.removeprefix("@"))


@admin.register(IngestionRun)
class IngestionRunAdmin(ReadOnlyMarketAdmin):
    list_display = ("provider", "feed", "status", "fallback_source", "started_at", "completed_at", "next_attempt_at", "new_quotes")
    list_filter = ("provider", "feed", "status")
    list_select_related = ("provider", "fallback_ounce")
    ordering = ("-started_at", "-pk")

    @admin.display(description="XAU fallback")
    def fallback_source(self, run: IngestionRun) -> str | None:
        return run.fallback_ounce.provider_id if run.fallback_ounce is not None else None
