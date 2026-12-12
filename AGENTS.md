# EcoHawk development

- Follow the milestones in `ROADMAP.md` and the quote and formula contracts in `ARCHITECTURE.md`.
- Keep valuation logic independent of API handlers, Telegram, persistence, and provider clients.
- Preserve the separation between mock and live data at every application entry point.
- Run `python -m unittest discover -s tests -v` before reporting a change to the valuation core.
- Run `python manage.py test` with the documented database settings for changes to the Django radar.
