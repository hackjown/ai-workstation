"""Encrypted credential store for cloud engines (Cue by Manus).

Stores credentials inside `SecretBox` (AES-256-GCM at rest), never exposing raw tokens/cookies back to the UI.
"""
from __future__ import annotations

import email.utils
import time
import uuid
from typing import Any, Iterable, Optional

CLOUD_BOTS = ("cue", "muse")


def merge_cookie_header(existing: str, set_cookies: Iterable[str] | dict[str, str]) -> tuple[str, bool]:
    """Merge HTTP Set-Cookie header lines (or {name: value} pairs) into an existing `Cookie` header string.
    Returns (merged_cookie_header, changed). Preserves untouched cookies and drops deleted (Max-Age=0/expired) ones.
    """
    jar: dict[str, str] = {}
    for part in (existing or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            jar[k] = v

    before = dict(jar)
    if isinstance(set_cookies, dict):
        for k, v in set_cookies.items():
            ks, vs = str(k or "").strip(), str(v or "").strip()
            if ks and vs:
                jar[ks] = vs
    else:
        for line in set_cookies or []:
            raw = str(line or "").strip()
            if not raw:
                continue
            segs = [s.strip() for s in raw.split(";") if s.strip()]
            if not segs or "=" not in segs[0]:
                continue
            name, val = segs[0].split("=", 1)
            name, val = name.strip(), val.strip()
            if not name:
                continue
            deleted = False
            for attr in segs[1:]:
                low = attr.lower()
                if low.startswith("max-age="):
                    try:
                        if int(low.split("=", 1)[1].strip()) <= 0:
                            deleted = True
                    except ValueError:
                        pass
                elif low.startswith("expires="):
                    try:
                        dt = email.utils.parsedate_to_datetime(attr.split("=", 1)[1].strip())
                        if dt is not None and dt.timestamp() <= time.time():
                            deleted = True
                    except Exception:  # noqa: BLE001
                        pass
            if deleted or val.lower() == "deleted":
                jar.pop(name, None)
            elif val:
                jar[name] = val

    merged = "; ".join(f"{k}={v}" for k, v in jar.items())
    return merged, (jar != before)


def _secret_key(bot: str) -> str:
    return f"oauth_bot_{bot}"   # prefix oauth_ keeps it out of generic SecretBox.list()


def _mask(s: str) -> str:
    s = (s or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "••••"
    return s[:4] + "••••" + s[-4:]


class CloudAuthStore:
    def __init__(self, store, secrets=None):
        self.store = store
        self.secrets = secrets

    def load(self, bot: str) -> dict[str, Any]:
        if bot not in CLOUD_BOTS:
            return {}
        key = _secret_key(bot)
        data = None
        if self.secrets is not None:
            data = self.secrets.get_json(key)
        if data is None and self.store is not None:
            data = self.store.kv_get(key, None)
        return dict(data) if isinstance(data, dict) else {}

    def save(self, bot: str, patch: dict[str, Any], replace: bool = False) -> dict[str, Any]:
        if bot not in CLOUD_BOTS:
            raise ValueError(f"unsupported cloud bot: {bot}")
        cur = {} if replace else self.load(bot)
        for k, v in (patch or {}).items():
            if v is None:
                cur.pop(k, None)
            elif isinstance(v, bool):
                cur[k] = v
            elif isinstance(v, str):
                s = v.strip()
                if s:
                    cur[k] = s
                elif replace or k in ("proxy_url", "agent_id", "base_url", "mode"):
                    cur.pop(k, None)
            else:
                cur[k] = v
        if bot == "muse" and not cur.get("node_id"):
            cur["node_id"] = str(uuid.uuid4())
        if bot == "cue" and not cur.get("device_id"):
            cur["device_id"] = str(uuid.uuid4())
        cur["updated_at"] = time.time()
        key = _secret_key(bot)
        if self.secrets is not None:
            self.secrets.put_json(key, cur)
        elif self.store is not None:
            self.store.kv_set(key, cur)
        return cur

    def clear(self, bot: str) -> None:
        if bot not in CLOUD_BOTS:
            return
        key = _secret_key(bot)
        if self.secrets is not None:
            self.secrets.delete(key)
        if self.store is not None:
            try:
                self.store.kv_set(key, None)
            except Exception:  # noqa: BLE001
                pass

    def public_view(self, bot: str) -> dict[str, Any]:
        if bot not in CLOUD_BOTS:
            return {"bot": bot, "configured": False}
        d = self.load(bot)
        if bot == "muse":
            has_cookie = bool(d.get("cookie_header"))
            src = d.get("source") or ""
            # Default auto_refresh ON when cookies were read from a browser; respect explicit boolean if saved
            auto_ref = d["auto_refresh"] if isinstance(d.get("auto_refresh"), bool) else (src not in ("", "manual"))
            return {
                "bot": "muse",
                "configured": has_cookie,
                "has_cookie": has_cookie,
                "cookie_preview": _mask(d.get("cookie_header", "")),
                "node_id": d.get("node_id") or "",
                "proxy_url": d.get("proxy_url") or "",
                "viewer_id": d.get("viewer_id") or "",
                "source": src,
                "auto_refresh": auto_ref,
                "cookie_refreshed_at": d.get("cookie_refreshed_at") or 0,
                "last_keepalive_at": d.get("last_keepalive_at") or 0,
                "auth_expired_at": d.get("auth_expired_at") or 0,
                "updated_at": d.get("updated_at") or 0,
            }
        has_key = bool(d.get("api_key"))
        has_token = bool(d.get("access_token"))
        has_cookie = bool(d.get("cookie_header"))
        exp_native = bool(d.get("experimental_native"))
        mode = d.get("mode") or ("native" if (exp_native and not has_key and (has_token or has_cookie)) else "openapi")
        configured = has_key or (exp_native and (has_token or has_cookie))
        return {
            "bot": "cue",
            "configured": configured,
            "mode": mode,
            "experimental_native": exp_native,
            "has_api_key": has_key,
            "api_key_preview": _mask(d.get("api_key", "")),
            "has_access_token": has_token,
            "access_token_preview": _mask(d.get("access_token", "")),
            "has_cookie": has_cookie,
            "agent_id": d.get("agent_id") or "",
            "proxy_url": d.get("proxy_url") or "",
            "base_url": d.get("base_url") or "",
            "handle": d.get("handle") or "",
            "display_name": d.get("display_name") or "",
            "source": d.get("source") or "",
            "updated_at": d.get("updated_at") or 0,
        }
