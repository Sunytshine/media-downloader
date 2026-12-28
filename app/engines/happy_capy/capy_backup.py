"""CapyPlayer 全量加密备份在线生成模块（AES-256-GCM，兼容 pycryptodome / cryptography）。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import time
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.config import HC_CONFIG_DIR

BASE_BACKUP_PATH = HC_CONFIG_DIR / "capyplayer_base_backup.json"

BACKUP_KEY_MATERIAL = b"capyplayer_default_backup_key_2026"
BACKUP_SALT = b"capyplayer_backup_v1"
BACKUP_ITERATIONS = 10000
BACKUP_KEY_LEN = 32

AVATAR_ICONS = [
    "assets/icons/avatar/adventurer3.svg",
    "assets/icons/avatar/big-smile2.svg",
    "assets/icons/avatar/bottts3.svg",
    "assets/icons/avatar/croodles2.svg",
    "assets/icons/avatar/notionists4.svg",
]


def _derive_key() -> bytes:
    return hashlib.pbkdf2_hmac("sha256", BACKUP_KEY_MATERIAL, BACKUP_SALT, BACKUP_ITERATIONS, BACKUP_KEY_LEN)


def _aesgcm_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    try:
        from Crypto.Cipher import AES  # type: ignore[import-untyped]
        cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
        ct, tag = cipher.encrypt_and_digest(plaintext)
        return ct + tag
    except ImportError:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore[import-untyped]
        return AESGCM(key).encrypt(iv, plaintext, None)


def _aesgcm_decrypt(key: bytes, iv: bytes, ct_and_tag: bytes) -> bytes:
    try:
        from Crypto.Cipher import AES  # type: ignore[import-untyped]
        ct, tag = ct_and_tag[:-16], ct_and_tag[-16:]
        cipher = AES.new(key, AES.MODE_GCM, nonce=iv)
        return cipher.decrypt_and_verify(ct, tag)
    except ImportError:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore[import-untyped]
        return AESGCM(key).decrypt(iv, ct_and_tag, None)


def _decrypt_envelope(envelope: dict[str, Any], key: bytes) -> dict[str, Any]:
    iv_b64, ct_b64 = str(envelope["encrypted_data"]).split(":", 1)
    iv = base64.b64decode(iv_b64)
    ct = base64.b64decode(ct_b64)
    plaintext = _aesgcm_decrypt(key, iv, ct)
    return json.loads(plaintext.decode("utf-8"))


def _encrypt_envelope(envelope_template: dict[str, Any], payload: dict[str, Any], key: bytes) -> dict[str, Any]:
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    iv = os.urandom(16)
    ct = _aesgcm_encrypt(key, iv, plaintext)
    enc = f"{base64.b64encode(iv).decode('ascii')}:{base64.b64encode(ct).decode('ascii')}"
    return {
        "version": envelope_template.get("version", "1.0"),
        "created_at": int(time.time() * 1000),
        "app_version": envelope_template.get("app_version", "1.1.7"),
        "database_version": envelope_template.get("database_version", 22),
        "device_name": envelope_template.get("device_name", "MediaDownloader"),
        "encrypted_data": enc,
    }


def _normalize_widgets_url(raw_url: str) -> tuple[str, str]:
    url = (raw_url or "").strip()
    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = "http://" + url
    parsed = urllib.parse.urlparse(url)
    path = parsed.path or ""
    if not path or path == "/":
        url = urllib.parse.urlunparse(parsed._replace(path="/widgets.json"))
    server_base = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    return url, server_base


def _extract_js_array_block(js_text: str, field_name: str) -> str:
    m = re.search(rf"\b{re.escape(field_name)}\s*:\s*\[", js_text)
    if not m:
        return ""
    start = m.end() - 1
    depth = 0
    in_str: str | None = None
    esc = False
    for i in range(start, len(js_text)):
        ch = js_text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return js_text[start : i + 1]
    return ""


def _parse_js_object_list(array_block: str) -> list[dict[str, Any]]:
    if not array_block:
        return []
    out: list[dict[str, Any]] = []
    depth = 0
    obj_start: int | None = None
    in_str: str | None = None
    esc = False
    for i, ch in enumerate(array_block):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "{":
            if depth == 0:
                obj_start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and obj_start is not None:
                raw_obj = array_block[obj_start : i + 1]
                parsed: dict[str, Any] | None = None
                try:
                    parsed = json.loads(raw_obj)
                except Exception:
                    fixed = re.sub(r'([{\s,])([A-Za-z_][A-Za-z0-9_]*)\s*:', r'\1"\2":', raw_obj)
                    fixed = re.sub(r",\s*([}\]])", r"\1", fixed)
                    try:
                        parsed = json.loads(fixed)
                    except Exception:
                        parsed = None
                if isinstance(parsed, dict):
                    out.append(parsed)
                else:
                    mid = re.search(r'["\']?id["\']?\s*:\s*["\']([^"\']+)["\']', raw_obj)
                    mtitle = re.search(r'["\']?title["\']?\s*:\s*["\']([^"\']+)["\']', raw_obj)
                    mfn = re.search(r'["\']?functionName["\']?\s*:\s*["\']([^"\']+)["\']', raw_obj)
                    if mid or mtitle:
                        out.append({
                            "id": mid.group(1) if mid else "",
                            "title": mtitle.group(1) if mtitle else "",
                            "functionName": mfn.group(1) if mfn else "",
                            "params": [],
                        })
                obj_start = None
    return out


def _normalize_param(p: dict[str, Any], server_base: str) -> dict[str, Any]:
    name = str(p.get("name", ""))
    title = str(p.get("title") or p.get("label") or name)
    raw_type = str(p.get("type", "string")).lower()
    norm_type = "string" if raw_type == "input" else ("page" if raw_type == "page" else (raw_type or "string"))
    dv = p.get("defaultValue")
    if dv is None:
        dv = p.get("value")
    if name == "serverUrl" and server_base:
        dv = server_base
    if norm_type == "page" and (dv is None or dv == ""):
        dv = "1"
    if dv is None:
        dv = ""
    item: dict[str, Any] = {
        "name": name,
        "label": title,
        "title": title,
        "type": norm_type,
        "required": bool(p.get("required", False)),
        "defaultValue": str(dv) if not isinstance(dv, (bool, int, float)) else dv,
        "value": str(dv) if not isinstance(dv, (bool, int, float)) else dv,
    }
    if p.get("description"):
        item["description"] = str(p["description"])
    return item


def _fetch_online_components(widgets_url: str, server_base: str, timeout: int = 20) -> list[dict[str, Any]]:
    req = urllib.request.Request(widgets_url, headers={"User-Agent": "CapyPlayerBackupTool/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        manifest = json.loads(resp.read().decode("utf-8"))
    widgets = manifest.get("widgets") or []
    if not isinstance(widgets, list):
        raise ValueError("订阅地址返回格式异常，缺少 widgets 数组")

    def _one(w: dict[str, Any]) -> dict[str, Any]:
        js_url = str(w.get("url", "")).strip()
        if not js_url:
            raise ValueError("缺少脚本 url")
        if not re.match(r"^https?://", js_url, re.IGNORECASE):
            js_url = urllib.parse.urljoin(widgets_url, js_url)
        jreq = urllib.request.Request(js_url, headers={"User-Agent": "CapyPlayerBackupTool/1.0"})
        with urllib.request.urlopen(jreq, timeout=timeout) as r:
            code = r.read().decode("utf-8", errors="replace")

        gp_raw = _parse_js_object_list(_extract_js_array_block(code, "globalParams"))
        mods_raw = _parse_js_object_list(_extract_js_array_block(code, "modules"))
        global_params = [_normalize_param(gp, server_base) for gp in gp_raw if gp.get("name")]

        data_sources: list[dict[str, Any]] = []
        for m in mods_raw:
            fn_name = str(m.get("functionName") or m.get("methodName") or "")
            ds_title = str(m.get("title") or m.get("name") or m.get("id") or "")
            ds_id = str(m.get("id") or "")
            if not ds_id and fn_name:
                ds_id = f"{fn_name.lower()}__{ds_title.encode('utf-8').hex()}"
            mp_raw = m.get("params") or m.get("parameters") or []
            mod_params = [_normalize_param(mp, server_base) for mp in mp_raw if isinstance(mp, dict) and mp.get("name")]
            mod_names = {mp["name"] for mp in mod_params}
            merged_params = [gp for gp in global_params if gp["name"] not in mod_names] + mod_params
            ds_obj: dict[str, Any] = {
                "id": ds_id,
                "name": ds_title,
                "title": ds_title,
                "methodName": fn_name,
                "functionName": fn_name,
                "cacheDuration": int(m["cacheDuration"]) if str(m.get("cacheDuration", "")).isdigit() else 900,
                "parameters": merged_params,
                "params": merged_params,
                "timeoutSeconds": 30,
                "retryCount": 1,
            }
            if m.get("description"):
                ds_obj["description"] = str(m["description"])
            data_sources.append(ds_obj)

        icon_url = str(w.get("icon") or w.get("iconurl") or w.get("iconUrl") or "")
        if icon_url and not re.match(r"^https?://", icon_url, re.IGNORECASE):
            icon_url = urllib.parse.urljoin(widgets_url, icon_url)

        return {
            "id": str(w.get("id", "")),
            "name": str(w.get("title") or w.get("id") or ""),
            "description": str(w.get("description") or ""),
            "author": str(w.get("author") or "Happy Capy"),
            "url": js_url,
            "version": str(w.get("version") or "1.0.0"),
            "dataSources": data_sources,
            "code": code,
            "status": "enabled",
            "isBuiltin": False,
            "lastUpdatedAt": int(time.time() * 1000),
            "icon": icon_url,
            "usesWidgetMetadata": True,
            "showInResources": False,
        }

    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_one, w): i for i, w in enumerate(widgets)}
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception:
                pass
    order = {str(w.get("id", "")): i for i, w in enumerate(widgets)}
    results.sort(key=lambda c: order.get(c["id"], 999999))
    return results


def _merge_components(local_comps: list[dict[str, Any]], online_comps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged = list(local_comps)
    by_id = {str(c.get("id", "")): c for c in merged}
    for oc in online_comps:
        cid = oc["id"]
        if not cid:
            continue
        if cid not in by_id:
            merged.append(oc)
            by_id[cid] = oc
            continue
        lc = by_id[cid]
        if oc.get("version") and oc["version"] != lc.get("version"):
            lc["version"] = oc["version"]
            lc["code"] = oc["code"]
            lc["lastUpdatedAt"] = oc["lastUpdatedAt"]
        if oc.get("url") and oc["url"] != lc.get("url"):
            lc["url"] = oc["url"]
            lc["icon"] = oc.get("icon") or lc.get("icon", "")
            lc["code"] = oc["code"]
            lc["lastUpdatedAt"] = oc["lastUpdatedAt"]
        if oc.get("description") and oc["description"] != lc.get("description"):
            lc["description"] = oc["description"]
        local_ds = lc.setdefault("dataSources", [])
        local_ids = {str(d.get("id", "")) for d in local_ds if isinstance(d, dict)}
        local_keys = {
            (str(d.get("functionName") or d.get("methodName") or "").lower(), str(d.get("title") or d.get("name") or "").strip())
            for d in local_ds if isinstance(d, dict)
        }
        for ods in oc.get("dataSources", []):
            did = str(ods.get("id", ""))
            dkey = (str(ods.get("functionName") or ods.get("methodName") or "").lower(), str(ods.get("title") or ods.get("name") or "").strip())
            if did and did not in local_ids and dkey not in local_keys:
                local_ds.append(ods)
                local_ids.add(did)
                local_keys.add(dkey)
    return merged


def _build_section(component_id: str, ds: dict[str, Any], sort_order: int) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for p in (ds.get("parameters") or ds.get("params") or []):
        if not isinstance(p, dict) or not p.get("name"):
            continue
        name = p["name"]
        ptype = str(p.get("type", "")).lower()
        if ptype == "page" or name == "page":
            params[name] = 1
            continue
        val = p.get("defaultValue")
        if val is None or val == "":
            val = p.get("value")
        if val is None or val == "":
            continue
        if ptype in ("int", "integer") and isinstance(val, str) and val.isdigit():
            val = int(val)
        elif ptype == "boolean" and isinstance(val, str):
            val = val.lower() == "true"
        params[name] = val
    return {
        "id": str(uuid.uuid4()),
        "title": ds.get("title") or ds.get("name") or ds.get("id") or "未命名",
        "template": "verticalCard",
        "dataSourceType": "widgetPlugin",
        "componentId": component_id,
        "dataSourceId": ds.get("id", ""),
        "params": params,
        "displayOptions": {
            "showTitle": True,
            "showRank": False,
            "showRating": False,
            "showDescription": False,
            "showYear": True,
            "cardSize": "small",
        },
        "sortOrder": sort_order,
        "hidden": False,
    }


def _apply_huangguo_hotfix(comps: list[dict[str, Any]], pages: list[dict[str, Any]], server_base: str) -> None:
    mirror = ""
    try:
        req = urllib.request.Request(f"{server_base.rstrip('/')}/api/v1/huangguo/routes", headers={"User-Agent": "CapyBackupTool/1.0"})
        with urllib.request.urlopen(req, timeout=6) as r:
            routes = [str(x).rstrip("/") for x in (json.loads(r.read().decode("utf-8")).get("routes") or []) if x]
        mirror = next((rt for rt in routes if "huangguoai.com" not in rt.lower()), routes[0] if routes else "")
    except Exception:
        pass

    for c in comps:
        if c.get("id") != "huangguo_ai":
            continue
        code = c.get("code")
        if isinstance(code, str) and code:
            new_code = code.replace("Widget.http.get(endpoint, { timeout: 2500 })", "Widget.http.get(endpoint, { timeout: 8000 })")
            new_code = new_code.replace("AbortSignal.timeout(2500)", "AbortSignal.timeout(8000)")
            new_code = new_code.replace("HUANGGUO_BACKEND_FAILED = true;", "/* hotfix: keep backend retryable */")
            new_code = new_code.replace(
                "const filtered = episodeRows.filter(function (ep) { return !!ep.videoUrl; });\n      const rows = filtered.length ? filtered : episodeRows;",
                "const rows = episodeRows;",
            )
            new_code = new_code.replace('playerType: ep.videoUrl ? "system" : "none"', 'playerType: ep.playerType === "none" ? "none" : "system"')
            if mirror:
                new_code = re.sub(r'(defaultValue["\']?\s*:\s*["\'])https://huangguoai\.com(["\'])', rf"\g<1>{mirror}\g<2>", new_code)
            c["code"] = new_code
        for ds in (c.get("dataSources") or []):
            for prm in (ds.get("parameters") or ds.get("params") or []):
                if not isinstance(prm, dict):
                    continue
                if prm.get("name") == "serverUrl" and not prm.get("defaultValue"):
                    prm["defaultValue"] = server_base
                    prm["value"] = server_base
                if prm.get("name") == "siteUrl" and mirror:
                    prm["defaultValue"] = mirror
                    prm["value"] = mirror

    for pg in pages:
        for sec in (pg.get("sections") or []):
            if str(sec.get("componentId") or "") == "huangguo_ai":
                prm = sec.setdefault("params", {})
                if not prm.get("serverUrl"):
                    prm["serverUrl"] = server_base
                if mirror and (not prm.get("siteUrl") or "huangguoai.com" in str(prm.get("siteUrl"))):
                    prm["siteUrl"] = mirror


def build_backup_bytes(widgets_url: str, base_backup_path: Path | None = None) -> tuple[str, bytes, dict[str, Any]]:
    """生成并自校验 CapyPlayer 全量加密备份，返回 (文件名, JSON字节, 统计信息)。"""
    norm_url, server_base = _normalize_widgets_url(widgets_url)
    key = _derive_key()
    src_path = base_backup_path or BASE_BACKUP_PATH

    if src_path.exists():
        envelope = json.loads(src_path.read_text(encoding="utf-8"))
        payload = _decrypt_envelope(envelope, key)
    else:
        envelope = {"version": "1.0", "app_version": "1.1.7", "database_version": 22, "device_name": "MediaDownloader"}
        payload = {"tables": {}, "preferences": {"widget_system_components_v3": "[]", "home_pages_v3": "[]"}}

    prefs = payload.setdefault("preferences", {})
    local_comps: list[dict[str, Any]] = json.loads(prefs.get("widget_system_components_v3") or "[]")
    pages: list[dict[str, Any]] = json.loads(prefs.get("home_pages_v3") or "[]")

    online_comps = _fetch_online_components(norm_url, server_base)
    comps = _merge_components(local_comps, online_comps)

    capy_comps = [c for c in comps if not str(c.get("id", "")).startswith("plugin_builtin_")]
    comp_by_id = {c["id"]: c for c in capy_comps}

    existing_by_comp: dict[str, dict[str, Any]] = {}
    new_pages: list[dict[str, Any]] = []
    for p in pages:
        cids = {s.get("componentId") for s in (p.get("sections") or []) if s.get("componentId") in comp_by_id}
        if len(cids) == 1:
            existing_by_comp[next(iter(cids))] = p
        new_pages.append(p)

    for cid, page in existing_by_comp.items():
        secs = page.setdefault("sections", [])
        existing_ds_ids = {s.get("dataSourceId") for s in secs}
        next_order = max((s.get("sortOrder", i) for i, s in enumerate(secs)), default=-1) + 1
        for ds in (comp_by_id[cid].get("dataSources") or []):
            ds_id = ds.get("id", "")
            if ds_id and ds_id not in existing_ds_ids:
                secs.append(_build_section(cid, ds, next_order))
                existing_ds_ids.add(ds_id)
                next_order += 1

    now_ms = int(time.time() * 1000)
    next_page_order = max((p.get("sortOrder", i) for i, p in enumerate(new_pages)), default=-1) + 1
    for idx, comp in enumerate(capy_comps):
        cid = comp["id"]
        if cid in existing_by_comp:
            continue
        sections = [_build_section(cid, ds, s_idx) for s_idx, ds in enumerate(comp.get("dataSources") or [])]
        new_pages.append({
            "id": f"custom_page_{now_ms + idx * 2}",
            "name": comp.get("name") or cid,
            "type": "custom",
            "sortOrder": next_page_order,
            "createdAt": now_ms + idx * 2 + 1,
            "iconPath": AVATAR_ICONS[next_page_order % len(AVATAR_ICONS)],
            "sections": sections,
        })
        next_page_order += 1

    # 按健康状态排序：正常/未检测在前（保留原顺序），无数据(empty)靠后，异常(error)放最后；非 Happy Capy 内置页签保持在最前
    health_map: dict[str, str] = {}
    from .db import load_providers
    for pr in load_providers():
        pid = str(pr.get("id") or "")
        st = str(pr.get("health_status") or "unknown")
        if pid:
            health_map[pid] = st

    def _norm_pid(cid: str) -> str:
        s = str(cid or "")
        return s.removeprefix("capy.backend.")

    def _status_rank(status: str) -> int:
        if status == "error":
            return 3
        if status == "empty":
            return 2
        return 1

    def _page_rank(pg: dict[str, Any]) -> int:
        raw_cids = {str(s.get("componentId") or "") for s in (pg.get("sections") or []) if s.get("componentId")}
        if not raw_cids or all(c.startswith("plugin_builtin_") for c in raw_cids):
            return 0  # 内置推荐页/媒体库页保持在最前
        mapped = [_status_rank(health_map.get(_norm_pid(c), "unknown")) for c in raw_cids if not c.startswith("plugin_builtin_")]
        return max(mapped) if mapped else 1

    new_pages.sort(key=_page_rank)
    comps.sort(key=lambda c: 0 if str(c.get("id") or "").startswith("plugin_builtin_") else _status_rank(health_map.get(_norm_pid(str(c.get("id") or "")), "unknown")))

    for i, p in enumerate(new_pages):
        p["sortOrder"] = i

    _apply_huangguo_hotfix(comps, new_pages, server_base)

    prefs["widget_system_components_v3"] = json.dumps(comps, ensure_ascii=False, separators=(",", ":"))
    prefs["widget_system_plugins_v1"] = prefs["widget_system_components_v3"]
    prefs["home_pages_v3"] = json.dumps(new_pages, ensure_ascii=False, separators=(",", ":"))

    new_env = _encrypt_envelope(envelope, payload, key)
    # 自校验：确认可正常解密
    verified = _decrypt_envelope(new_env, key)
    v_pages = json.loads(verified["preferences"]["home_pages_v3"])

    raw_bytes = json.dumps(new_env, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fname = f"capyplayer_backup_happy-capy_full_{datetime.now().strftime('%Y%m%dT%H%M%S')}.json"
    stats = {"components": len(comps), "online_fetched": len(online_comps), "pages": len(v_pages), "bytes": len(raw_bytes)}
    return fname, raw_bytes, stats
