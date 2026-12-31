"""Find a login form inside a cross-origin frame of a tab (the half of the supervisor the vault uses).

A frameset or embedded login serves the form from another origin than the top page, so a top-page fill
refuses it. ``focus_frame`` finds the frame by its OWN ``location.origin``, read inside the frame.
"""
from __future__ import annotations

import contextlib
import logging
from typing import Any, Optional

from browser.supervisor_frames import FRAME_TREE_MAX_ENTRIES, FRAME_TREE_MAX_OOPIF_DEPTH, FrameInfo

logger = logging.getLogger("browser.supervisor")

# Isolated world the vault probes / fills in-process cross-origin frames in (own globals, shared DOM).
VAULT_WORLD_NAME = "hermes-vault"


class FrameLoginMixin:
    def focus_frame(self, origins: list[str], *, accept: Optional[str] = None, timeout: float = 10.0) -> dict[str, Any]:
        """Find the frames (out-of-process iframes, and cross-origin frames in the tab's own process via
        an isolated world) whose own ``location.origin`` (read inside the frame) is exactly one of
        ``origins`` and where ``accept`` is truthy inside that frame: for a login form that lives in a
        cross-origin frame of a frameset/embedding page. Frames of the focused tab are
        checked first; if none match, every open http(s) tab is attached (as :meth:`focus_page` does)
        and its frames checked. When exactly one frame matches, its tab becomes the page session.
        Returns ``{"ok": True, "frames": [{frame_id, session_id, context_id, origin, url}, ...]}`` (more than one
        means ambiguous; focus then stays as it was) or ``{"ok": False, "error"}``."""
        from browser.supervisor import _err, _fail, _schedule

        loop = self._loop
        if loop is None or not loop.is_running():
            return _fail("supervisor loop is not running")
        wanted = {o for o in origins if o}
        if not wanted:
            return _fail("no origin to match a frame against")

        async def _find() -> dict[str, Any]:
            with self._state_lock:
                current = self._page_session_id
            if current and (found := await self._frames_matching(current, wanted, accept, timeout=timeout)):
                return {"ok": True, "frames": found}
            # The focused tab was just checked; re-attaching it would re-key its tracked frames to a session
            # that is detached again below, breaking browser_cdp(frame_id=) routing for that tab.
            current_target = None
            if current:
                with contextlib.suppress(Exception):
                    current_target = (await self._cdp("Target.getTargetInfo", session_id=current, timeout=timeout)
                                      ).get("result", {}).get("targetInfo", {}).get("targetId")
            per_tab: list[tuple[str, list[dict[str, Any]]]] = []
            for target_id, _url in await self._http_page_targets(("",), timeout=timeout):
                if target_id == current_target:
                    continue
                sid = await self._attach_page_target(target_id, timeout=timeout)
                found = await self._frames_matching(sid, wanted, accept, timeout=timeout)
                if found:
                    per_tab.append((sid, found))
                else:
                    await self._cdp("Target.detachFromTarget", {"sessionId": sid}, timeout=timeout)
            frames = [f for _, tab in per_tab for f in tab]
            if len(frames) == 1:
                with self._state_lock:
                    self._page_session_id = per_tab[0][0]
            else:  # ambiguous: nothing gets focused, so none of the fresh sessions is kept
                for sid, _ in per_tab:
                    await self._cdp("Target.detachFromTarget", {"sessionId": sid}, timeout=timeout)
            if frames:
                return {"ok": True, "frames": frames}
            return _fail(f"no frame on {', '.join(sorted(wanted))}" + (" with the expected form" if accept else ""))

        try:
            # Each tab costs an attach plus one probe per frame; the whole search gets a few call budgets.
            return _schedule(_find(), loop, timeout=timeout * 3 + 1)
        except Exception as exc:
            return _err(exc)

    async def _http_page_targets(self, wanted: tuple[str, ...], *, timeout: float) -> list[tuple[str, str]]:
        """(target_id, url) of open http(s) tabs on one of the ``wanted`` origins ("" matches any)."""
        from agent.vault_store import VaultError, normalize_origin
        targets = (await self._cdp("Target.getTargets", timeout=timeout)).get("result", {}).get("targetInfos", [])
        candidates = []
        for t in targets:
            url = str(t.get("url") or "")
            try:
                # "" = any http(s) page (used to FIND the login tab before its origin is known)
                if t.get("type") == "page" and url.startswith(("http://", "https://")) \
                        and ("" in wanted or normalize_origin(url) in wanted):
                    candidates.append((t["targetId"], url))
            except (KeyError, ValueError, VaultError):
                continue
        return candidates

    async def _attach_page_target(self, target_id: str, *, timeout: float) -> str:
        """Attach a fresh flattened session to a tab; its OOPIFs auto-attach (and are tracked) on it."""
        attach = await self._cdp("Target.attachToTarget", {"targetId": target_id, "flatten": True}, timeout=timeout)
        sid = attach["result"]["sessionId"]
        await self._enable_page_domains(sid, timeout=timeout)
        await self._install_dialog_bridge(sid)
        return sid

    def _oopifs_on_page_locked(self, page_session_id: str) -> list[FrameInfo]:
        """OOPIFs with a live session that belong to the tab behind ``page_session_id`` (must hold
        state lock): their auto-attach chain leads back to that page session within
        FRAME_TREE_MAX_OOPIF_DEPTH hops. Frames of other tabs, or of sessions since replaced, are left out."""
        live = {f.cdp_session_id: f for f in self._frames.values() if f.is_oopif and f.cdp_session_id}
        out = []
        for frame in live.values():
            sid, depth = frame.parent_session_id, 1
            while sid and sid != page_session_id and depth < FRAME_TREE_MAX_OOPIF_DEPTH:
                sid = live[sid].parent_session_id if sid in live else None
                depth += 1
            if sid and sid == page_session_id:
                out.append(frame)
        return out

    async def _frames_matching(self, page_session_id: str, origins: set[str], accept: Optional[str], *,
                               timeout: float) -> list[dict[str, Any]]:
        """Frames of that tab whose IN-FRAME ``location.origin`` is exactly one of ``origins`` and where
        ``accept`` (a JS expression) is truthy inside the frame: out-of-process iframes (own session,
        ``context_id`` None) and cross-origin frames running in the tab's own process (same-site, e.g.
        ``secure`` vs ``secure20`` of one domain), reached through an isolated world on the page session
        (``context_id`` set). Tracked urls are not trusted for the origin: the frame itself answers."""
        probe = "({origin: window.location.origin, form: !!(%s)})" % (accept or "true")
        with self._state_lock:
            oopifs = self._oopifs_on_page_locked(page_session_id)
            oopif_ids = {fid for fid, f in self._frames.items() if f.is_oopif}
        candidates = [(f.frame_id, f.cdp_session_id, None, f.url) for f in oopifs]
        for frame in await self._in_process_child_frames(page_session_id, timeout=timeout):
            if frame["id"] in oopif_ids:
                continue
            try:
                world = await self._cdp("Page.createIsolatedWorld", {"frameId": frame["id"], "worldName": VAULT_WORLD_NAME},
                                        session_id=page_session_id, timeout=timeout)
            except Exception as exc:
                logger.debug("isolated world for frame %s failed: %s", str(frame["id"])[:16], exc)
                continue
            context_id = (world.get("result") or {}).get("executionContextId")
            if context_id:
                candidates.append((frame["id"], page_session_id, context_id, str(frame.get("url") or "")))
        found: list[dict[str, Any]] = []
        for frame_id, session_id, context_id, url in candidates:
            params: dict[str, Any] = {"expression": probe, "returnByValue": True}
            if context_id:
                params["contextId"] = context_id
            try:
                reply = await self._cdp("Runtime.evaluate", params, session_id=session_id, timeout=timeout)
            except Exception as exc:
                logger.debug("frame probe on %s failed: %s", str(frame_id)[:16], exc)
                continue
            seen = ((reply.get("result") or {}).get("result") or {}).get("value")
            if isinstance(seen, dict) and seen.get("form") is True and seen.get("origin") in origins:
                found.append({"frame_id": frame_id, "session_id": session_id, "context_id": context_id,
                              "origin": seen["origin"], "url": url})
        return found

    async def _in_process_child_frames(self, page_session_id: str, *, timeout: float) -> list[dict[str, Any]]:
        """Child frames in the tab's own frame tree (``Page.getFrameTree``; the top frame excluded), breadth
        first, at most FRAME_TREE_MAX_OOPIF_DEPTH levels deep and FRAME_TREE_MAX_ENTRIES frames."""
        try:
            reply = await self._cdp("Page.getFrameTree", session_id=page_session_id, timeout=timeout)
        except Exception as exc:
            logger.debug("frame tree on %s failed: %s", str(page_session_id)[:16], exc)
            return []
        root = (reply.get("result") or {}).get("frameTree") or {}
        queue = [(child, 1) for child in root.get("childFrames") or []]
        frames: list[dict[str, Any]] = []
        while queue and len(frames) < FRAME_TREE_MAX_ENTRIES:
            node, depth = queue.pop(0)
            frame = node.get("frame") or {}
            if frame.get("id"):
                frames.append(frame)
            if depth < FRAME_TREE_MAX_OOPIF_DEPTH:
                queue.extend((child, depth + 1) for child in node.get("childFrames") or [])
        return frames
