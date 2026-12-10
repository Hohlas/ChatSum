"""Never-raising journal writers (`ui._rec` / `ui._nav`).

A journal failure must not break the user flow, so both swallow their errors
after one log line. Shared by `service.ui` and `service.share`.
"""

from __future__ import annotations

from service.log import ev


async def _rec(db, tg_user_id, kind: str, detail: str = None) -> None:
    """Writes a semantic event to the journal (admin panel). Never raises."""
    try:
        await db.log_event(tg_user_id, kind, detail)
    except Exception as exc:  # journal must not break the user flow
        ev(f"journal write failed kind={kind}: {exc}")


async def _nav(db, tg_user_id: int, screen: str) -> None:
    """Writes one screen-trail row for a path that has no callback button."""
    try:
        await db.log_nav(tg_user_id, screen)
    except Exception as exc:  # diagnostics must not break the flow
        ev(f"screen trail write failed screen={screen}: {type(exc).__name__}")
