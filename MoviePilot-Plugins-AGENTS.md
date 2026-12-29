# MoviePilot plugins — agent notes

Plugins render through MoviePilot's host UI renderer, not a browser you
control. Read the host renderer's actual rules from its source before
building or changing any plugin page; do not guess renderer behaviour.
Simple non-linkage UI bugs (selection not updating the panel, buttons
misdisplayed, missing remove controls, switching items changing nothing)
must not recur.

## UI rules

- The config page is a static form. Anything that must take effect on
  click (add/remove/enable, toggles, steppers) lives on the data/view
  page with click-to-apply and auto-refresh.
- Regression-test every linkage point: list↔panel pairing, button schema,
  remove controls, switching selection driving the panel.
- Free-text configuration stays on the config page; structured items are
  managed graphically, never as hand-written JSON.

## 综艺资源管理器 rules

- Handles variety-show extras （加更/花絮/预告 etc.) that subscriptions miss.
  Match by subtitle episode number + type against TMDB Season 0 by
  description only. Never guess sequentially; unmatched items go to
  pending manual mapping. Naming is always S00E.
- Preserve the existing scraping logic; do not rewrite it while fixing
  unrelated things.
- Site cookies/passkeys are never persisted, logged, or sent to the
  frontend.

## Delivery

- State plainly what could not be verified without a real MoviePilot
  instance instead of presenting host-rendered UI as working.
- After pushing a new version, remind the maintainer that the plugin
  market index caches for about 30 minutes before updating in the market.
