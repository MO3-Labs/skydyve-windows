"""Browser event source bridging CDP events into the WorldModel."""

from __future__ import annotations

from typing import Any

from skydyve.context.world import WorldModel


class BrowserSource:
    name = "browser"

    def __init__(self, browser: Any, world: WorldModel) -> None:
        self.browser = browser
        self.world = world
        self._attached = False
        self._started = False

    def start(self) -> None:
        self._started = True
        self._attach()
        self.world.set_source_health(self.name, True, "ready" if self._attached else "idle")
        self.pull()

    def _attach(self) -> None:
        if self._attached:
            return
        client = getattr(self.browser, "event_client", None)
        if client is not None and hasattr(client, "set_callback"):
            client.set_callback(self.on_event)
            self._attached = True

    def stop(self) -> None:
        self._started = False

    def on_event(self, event: dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        etype = str(event.get("type") or "browser.event")
        if not etype.startswith("browser."):
            etype = f"browser.{etype}"
        data = {k: v for k, v in event.items() if k != "type"}
        data.setdefault("topic", etype.split(".", 1)[-1])
        data.setdefault("summary", event.get("summary") or etype)
        # Keep network events compact: method/url/status only.
        if "request" in etype or "response" in etype:
            filtered = {
                "topic": data.get("topic"),
                "summary": data.get("summary"),
                "tabId": data.get("tabId"),
                "url": data.get("url"),
                "method": data.get("method"),
                "status": data.get("status"),
            }
            data = {k: v for k, v in filtered.items() if v is not None}
            data["topic"] = etype.split(".", 1)[-1]
            data["summary"] = event.get("summary") or etype
        # Drop values from password/inputs if present
        if data.get("role") in ("password", "password text"):
            data["value"] = "<redacted>"
        self.world.publish("browser", etype, data)
        if etype in ("browser.tabCreated", "browser.tabClosed", "browser.navigation"):
            tabs = self.world.get_state("browser") or {}
            tabs = dict(tabs) if isinstance(tabs, dict) else {"tabs": []}
            tabs.setdefault("tabs", [])
            tab = event.get("tab")
            tid = (tab.get("id") if isinstance(tab, dict) else None) or event.get("tabId")
            if tid:
                existing = [t for t in tabs["tabs"] if isinstance(t, dict) and t.get("id") != tid]
                if etype != "browser.tabClosed":
                    tab = tab if isinstance(tab, dict) else {}
                    existing.append({"id": tid, "title": tab.get("title", ""), "url": tab.get("url", "")})
                tabs["tabs"] = existing[-50:]
                self.world.update_state(browser=tabs)
        self.world.set_source_health(self.name, True, etype)

    def pull(self) -> None:
        """Drain any buffered events from the browser event client."""
        self._attach()
        client = getattr(self.browser, "event_client", None)
        if client is not None and hasattr(client, "drain_events"):
            for ev in client.drain_events():
                if isinstance(ev, dict):
                    self.on_event(ev)
