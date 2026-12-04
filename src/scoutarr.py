#!/usr/bin/env python3

import socket
socket.has_ipv6 = False
import sys
import time
import requests
import yaml
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from config_loader import list_config_files
from state import load_state, save_state
from listenbrainz_core import (
    lb_get_weekly_exploration_playlists,
    lb_get_playlist,
    lb_extract_artists_from_playlist,
    lb_extract_tracks_from_playlist,
    lb_get_cf_artists,
)

from lidarr_sidecar import lidarr_run_import
from plex_sidecar import plex_run_playlists

USER_AGENT = "scoutarr.fm/0.6 (christuckey.uk)"
MISSING_PLAYLIST_RECHECK_SECONDS = 7 * 24 * 60 * 60



# ------------------------------------------------------------
# Helpers
# ------------------------------------------------------------

from datetime import datetime, timezone

def log(msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{ts} {msg}", flush=True)


def load_yaml(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}




def enabled(cfg: Dict[str, Any], *keys, default=False) -> bool:
    cur = cfg
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return default
        cur = cur[k]
    return bool(cur)


def build_week_id_from_title(title: str) -> Optional[str]:
    """
    "Weekly Exploration for user, week of 2026-01-26 Mon"
    -> "2026-W05"
    """
    import re
    from datetime import date

    m = re.search(r"week of (\d{4}-\d{2}-\d{2})", title)
    if not m:
        return None

    y, mo, d = map(int, m.group(1).split("-"))
    iso = date(y, mo, d).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def week_key_from_title(title: str) -> Optional[Tuple[int, int]]:
    import re
    from datetime import date

    m = re.search(r"week of (\d{4}-\d{2}-\d{2})", title)
    if not m:
        return None

    y, mo, d = map(int, m.group(1).split("-"))
    iso = date(y, mo, d).isocalendar()
    return (iso.year, iso.week)


def normalize_playlist_id(identifier: str) -> str:
    return identifier.rstrip("/").split("/")[-1]


def playlist_timestamp(value: str) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def variant_label(index: int) -> str:
    label = ""
    while index >= 0:
        label = chr(65 + index % 26) + label
        index = index // 26 - 1
    return label


def assign_playlist_variants(playlist_state):
    """Persist distinct labels only for weeks with multiple playlist IDs."""
    groups = {}
    for playlist_id, info in playlist_state.items():
        if info.get("week_id"):
            groups.setdefault(info["week_id"], []).append((playlist_id, info))
    for entries in groups.values():
        if len(entries) < 2:
            continue
        entries.sort(key=lambda item: (playlist_timestamp(item[1].get("first_seen")), item[0]))
        used = {info["variant"] for _, info in entries if info.get("variant")}
        index = 0
        for _, info in entries:
            if info.get("variant"):
                continue
            while variant_label(index) in used:
                index += 1
            info["variant"] = variant_label(index)
            used.add(info["variant"])


# ------------------------------------------------------------
# Main
# ------------------------------------------------------------

def main():
    log("\nscoutarr.fm — Core + Sidecars\n")

    cfg_files = list_config_files()
    if not cfg_files:
        log("✗ No config files found.")
        sys.exit(1)

    log(f"→ Found {len(cfg_files)} config file(s)\n")

    for cfg_path in cfg_files:
        log("=" * 80)
        log(f"Config: {cfg_path.name}")
        log("=" * 80)

        cfg = load_yaml(cfg_path)
        dry_run = cfg.get("recommender", {}).get("dry_run", True)

        lidarr_enabled = enabled(cfg, "lidarr", "enabled")
        plex_enabled = enabled(cfg, "plex", "enabled")

        weekly_enabled = enabled(cfg, "listenbrainz", "weekly-exploration")
        cf_enabled = enabled(cfg, "listenbrainz", "collaborative-filtering")

        need_weekly = weekly_enabled
        need_cf = lidarr_enabled and cf_enabled

        if not (need_weekly or need_cf):
            log("→ Nothing enabled that requires ListenBrainz data.")
            continue

        weekly_list = []
        if weekly_enabled:
            weekly_list = lb_get_weekly_exploration_playlists(cfg, user_agent=USER_AGENT)
            if not weekly_list:
                log("⚠ No Weekly Exploration playlists available.")
                continue

        weekly_ranked = []
        for meta in weekly_list:
            key = week_key_from_title(meta.get("title", ""))
            if key:
                weekly_ranked.append((key, playlist_timestamp(meta.get("date", "")), meta))

        weekly_ranked.sort(
            key=lambda x: (x[0], x[1], x[2]["mbid"]),
            reverse=True
        )


        if not weekly_ranked:
            log("⚠ No valid Weekly Exploration playlists found.")
            continue

        state = load_state()

        username = cfg.get("listenbrainz", {}).get("username")

        user_state = state.setdefault(username, {})

        playlist_state = user_state.setdefault("weekly_playlists", {})

        created_plex_weeks = set(
            user_state.setdefault("created_plex_weeks", [])
        )

        imported_lidarr_weeks = set(
            user_state.setdefault("imported_lidarr_weeks", [])
        )

        current_meta = weekly_ranked[0][2]
        current_playlist_id = current_meta["mbid"]

        new_playlists = []

        for meta in weekly_list:
            playlist_id = meta["mbid"]

            if playlist_id not in playlist_state:
                week_id = build_week_id_from_title(meta.get("title", ""))

                playlist_state[playlist_id] = {
                    "week_id": week_id,
                    "title": meta.get("title"),
                    "imported_to_lidarr": False,
                    "plex_created": False,
                    "first_seen": meta.get("date"),
                }

                new_playlists.append(playlist_id)

        # Per-ID flags already exist in current state files. Only fall back to
        # legacy week lists when an individual flag is absent.
        for info in playlist_state.values():
            info.setdefault("plex_created", info.get("week_id") in created_plex_weeks)
            info.setdefault("imported_to_lidarr", info.get("week_id") in imported_lidarr_weeks)
        assign_playlist_variants(playlist_state)

        log(f"→ Found {len(new_playlists)} new playlist(s)")

        contract: Dict[str, Any] = {
            "config_name": cfg_path.name,
            "dry_run": dry_run,
            "listenbrainz": {
                "username": cfg.get("listenbrainz", {}).get("username"),
            },
            "weekly": {
                "current": None,
                "previous": None,
            },
            "artists": {},
        }

        current_week_id = None

        if current_meta:
            current_week_id = build_week_id_from_title(
                current_meta.get("title", "")
            )

        if (
            current_meta
            and need_weekly
            and not playlist_state[current_playlist_id]["imported_to_lidarr"]
        ):

            pl = lb_get_playlist(
                cfg,
                current_meta["mbid"],
                user_agent=USER_AGENT
            )

            week_id = build_week_id_from_title(pl.get("title", ""))

            contract["weekly"]["current"] = {
                "mbid": current_meta["mbid"],
                "title": pl.get("title"),
                "week_id": week_id,
                "tracks": lb_extract_tracks_from_playlist(pl),
            }

            artists = lb_extract_artists_from_playlist(
                pl,
                source="weekly-exploration"
            )

            for a in artists:
                entry = contract["artists"].setdefault(
                    a["mbid"],
                    {"name": a["name"], "sources": set()}
                )

                entry["sources"].add("weekly-exploration")

            log(f"→ Weekly(current): {pl.get('title')}")

        if plex_enabled:
            current_week_id = None

            if current_meta:
                current_week_id = build_week_id_from_title(
                    current_meta.get("title", "")
                )

            for playlist_id, info in playlist_state.items():

                week_id = info.get("week_id")

                if not week_id:
                    continue

                if playlist_id == current_playlist_id:
                    continue

                if info["plex_created"]:
                    continue

                if time.time() < info.get("missing_retry_after", 0):
                    log(f"→ Skipping unavailable playlist {playlist_id} ({week_id}); recheck deferred")
                    continue

                log(f"→ Creating Plex playlist for archive: {week_id} "
                    f"{info.get('variant', '')} [{playlist_id}]")

                try:
                    pl = lb_get_playlist(
                        cfg,
                        playlist_id,
                        user_agent=USER_AGENT
                    )
                except requests.exceptions.HTTPError as exc:
                    status = exc.response.status_code if exc.response is not None else None
                    if status not in (404, 410):
                        raise
                    info["missing_http_status"] = status
                    info["missing_retry_after"] = time.time() + MISSING_PLAYLIST_RECHECK_SECONDS
                    save_state(state)
                    log(f"⚠ Playlist {playlist_id} ({week_id}) unavailable (HTTP {status}); "
                        "skipping and rechecking in 7 days")
                    continue

                info.pop("missing_http_status", None)
                info.pop("missing_retry_after", None)

                contract["weekly"]["previous"] = {
                    "mbid": playlist_id,
                    "variant": info.get("variant"),
                    "title": pl.get("title"),
                    "week_id": week_id,
                    "tracks": lb_extract_tracks_from_playlist(pl),
                }

                if not plex_run_playlists(cfg, contract, user_agent=USER_AGENT):
                    continue

                created_plex_weeks.add(week_id)

                playlist_state[playlist_id]["plex_created"] = True
                user_state["created_plex_weeks"] = sorted(created_plex_weeks)
                save_state(state)

        if need_cf:
            cf_artists = lb_get_cf_artists(cfg, user_agent=USER_AGENT)
            for a in cf_artists:
                entry = contract["artists"].setdefault(
                    a["mbid"], {"name": a["name"], "sources": set()}
                )
                entry["sources"].add("collaborative-filtering")

            log(f"→ CF artists: {len(cf_artists)}")

        if lidarr_enabled and contract["artists"]:
            lidarr_run_import(cfg, contract, user_agent=USER_AGENT)

            if current_week_id:
                imported_lidarr_weeks.add(current_week_id)

            if contract["weekly"]["current"]:
                playlist_state[current_playlist_id]["imported_to_lidarr"] = True

        user_state["created_plex_weeks"] = sorted(created_plex_weeks)

        user_state["imported_lidarr_weeks"] = sorted(
            imported_lidarr_weeks
        )

        save_state(state)

        log("→ Saved playlist state.")

        log("")

    log("Done.\n")

if __name__ == "__main__":
    main()
