"""Pages left open across a server restart: reload them, or ask for it.

After a restart Streamlit reconnects an open page to the new process, but the page
keeps its old widgets and fragments. Each page remembers the dashboard process that
first served it; when another process serves it, the page that asked for the restart
reloads itself and every other one (other devices, other tabs) is prompted, so
nothing being typed there is lost without warning. This also covers the dashboard
being started again after a crash.
"""
from __future__ import annotations

import functools
import json
import os

RELOAD_MARK_MS = 5 * 60 * 1000   # a restart asked for longer ago than this only prompts


@functools.lru_cache(maxsize=1)
def server_id() -> str:
    """Identifies this dashboard process: the same for all its visitors, new after a restart."""
    import psutil

    return f"{os.getpid()}-{psutil.Process().create_time()}"


def watch_html(current: str) -> str:
    """For every page: notices that the process serving it has changed."""
    return """<script>
(() => {
  const current = %s, w = window;
  if (!w.skystackServer) { w.skystackServer = current; return; }
  if (w.skystackServer === current) return;
  if (w.skystackRestartAsked && Date.now() - w.skystackRestartAsked < %d) { w.location.reload(); return; }
  if (document.getElementById("skystack-restarted")) return;
  const font = "font:16px Source Sans,Source Sans Pro,sans-serif;";
  const style = (el, css) => { el.style.cssText = css; return el; };
  const box = style(document.createElement("div"),
    "position:fixed;inset:0;z-index:2147483000;display:flex;align-items:center;justify-content:center;" +
    "padding:16px;background:rgba(0,0,0,.55);" + font);
  box.id = "skystack-restarted";
  const card = style(document.createElement("div"),
    "max-width:420px;padding:20px 24px;border-radius:10px;background:#fff;color:#222;" +
    "box-shadow:0 8px 40px rgba(0,0,0,.4)");
  card.setAttribute("role", "alertdialog");
  card.setAttribute("aria-label", "SkyStack was restarted");
  const text = style(document.createElement("div"), "margin-bottom:16px");
  text.textContent = "SkyStack was restarted. Reload this page before carrying on: until then it may not " +
    "work properly. Anything typed here but not saved will be lost. Running jobs are not affected.";
  const button = (label, css, action) => {
    const b = style(document.createElement("button"),
      "font:inherit;padding:6px 16px;margin-right:8px;border-radius:6px;cursor:pointer;" + css);
    b.type = "button";
    b.textContent = label;
    b.onclick = action;
    return b;
  };
  const reload = button("Reload now", "border:0;background:#c62828;color:#fff", () => w.location.reload());
  const later = button("Not now", "border:1px solid #999;background:transparent;color:inherit", () => {
    // out of the way, but still there until the page is reloaded
    box.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483000;" + font;
    card.style.padding = "12px 16px";
    text.style.marginBottom = "8px";
    text.textContent = "SkyStack was restarted.";
    later.remove();
  });
  card.append(text, reload, later);
  box.append(card);
  document.body.append(box);
  reload.focus();
})();
</script>""" % (json.dumps(current), RELOAD_MARK_MS)


def asked_html() -> str:
    """For the page that asked for the restart: reload once another process answers."""
    return "<script>window.skystackRestartAsked = Date.now();</script>"
