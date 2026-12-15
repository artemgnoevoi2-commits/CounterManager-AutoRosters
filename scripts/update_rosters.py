#!/usr/bin/env python3
"""Update CounterManager AI rosters from the Cito CS2 API.

Required repository files:
  - team_ids.json: [{ "gameId": "furia", ... }, ...]
  - team_map.json: { "furia": { "name": "...", "tag": "..." }, ... }

Required environment variable:
  CITO_API_KEY
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parents[1]
TEAM_IDS_FILE = ROOT / "team_ids.json"
TEAM_MAP_FILE = ROOT / "team_map.json"
OUTPUT_FILE = ROOT / "rosters.json"
HLTV_OVERRIDES_FILE = ROOT / "hltv_roster_overrides.json"
API_URL = "https://api.citoapi.com/api/v1/cs2/teams"
BATCH_SIZE = 50
TIMEOUT_SECONDS = 40


def read_json(path: Path):
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def api_get_team_batch(slugs: list[str], api_key: str) -> dict:
    query = urlencode({"ids": ",".join(slugs), "expand": "full"})
    request = Request(
        f"{API_URL}?{query}",
        headers={"x-api-key": api_key, "Accept": "application/json"},
        method="GET",
    )
    try:
        with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Cito API вернул HTTP {exc.code}: {body}") from exc
    except (URLError, TimeoutError) as exc:
        raise RuntimeError(f"Не удалось подключиться к Cito API: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RuntimeError("Cito API вернул ответ, который не является JSON") from exc

    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise RuntimeError(f"Неожиданный ответ Cito API: {str(payload)[:500]}")
    if not isinstance(payload.get("data"), list):
        raise RuntimeError("В ответе Cito API отсутствует массив data")
    return payload


def player_row(row: dict) -> dict:
    return {
        "nick": str(row.get("playerNickname") or "").strip(),
        "realName": str(row.get("playerName") or "—").strip() or "—",
        "role": str(row.get("role") or "Rifler").strip() or "Rifler",
    }


def apply_hltv_overrides(teams: dict, overrides: dict) -> int:
    """Apply manually verified HLTV active/bench status snapshots over the API feed."""
    if not isinstance(overrides, dict) or not isinstance(overrides.get("teams"), dict):
        return 0

    applied = 0
    for team_id, override in overrides["teams"].items():
        if not isinstance(override, dict):
            continue
        old = teams.get(team_id, {})
        if not isinstance(old, dict):
            old = {}

        old_pool = (old.get("players") or []) + (old.get("bench") or [])
        by_nick = {
            str(p.get("nick") or "").casefold(): p
            for p in old_pool if isinstance(p, dict) and p.get("nick")
        }

        def convert(rows):
            result = []
            for item in rows:
                if isinstance(item, str):
                    nick, supplied = item.strip(), {}
                elif isinstance(item, dict):
                    nick = str(item.get("nick") or "").strip()
                    supplied = item
                else:
                    continue
                if not nick:
                    continue
                previous = by_nick.get(nick.casefold(), {})
                result.append({
                    "nick": nick,
                    "realName": str(supplied.get("realName") or previous.get("realName") or "—"),
                    "role": str(supplied.get("role") or previous.get("role") or "Rifler"),
                })
            return result

        if "players" in override:
            old["players"] = convert(override.get("players") or [])
        if "bench" in override:
            old["bench"] = convert(override.get("bench") or [])
        if "coach" in override:
            coach = override.get("coach")
            if isinstance(coach, dict) and coach.get("nick"):
                old["coach"] = {
                    "nick": str(coach["nick"]),
                    "realName": str(coach.get("realName") or "—"),
                }
            else:
                old.pop("coach", None)
        old["rosterSource"] = "HLTV"
        old["rosterCheckedAt"] = str(overrides.get("checkedAt") or "")
        teams[team_id] = old
        applied += 1
    return applied


def main() -> int:
    # Cito documents this public, read-only demo key (50 GET requests/day).
    # The 126-team batch below uses about 13 billed requests per run.
    api_key = os.environ.get("CITO_API_KEY", "").strip()
    if not api_key:
        api_key = "pk_demo_cito_live_a06c129e0a9ce1c39c3035bd187541c4"
        print("Используется публичный demo-ключ Cito (лимит 50 GET-запросов в сутки).")

    try:
        team_ids = read_json(TEAM_IDS_FILE)
        team_map = read_json(TEAM_MAP_FILE)
        old_feed = read_json(OUTPUT_FILE) if OUTPUT_FILE.exists() else {}
        hltv_overrides = read_json(HLTV_OVERRIDES_FILE) if HLTV_OVERRIDES_FILE.exists() else {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"ОШИБКА чтения JSON-файла: {exc}", file=sys.stderr)
        return 1

    if not isinstance(team_ids, list) or not isinstance(team_map, dict):
        print("ОШИБКА: неверный формат team_ids.json или team_map.json.", file=sys.stderr)
        return 1

    team_specs = []
    seen_game_ids = set()
    for item in team_ids:
        if isinstance(item, dict):
            game_id = str(item.get("gameId") or "").strip()
            api_id = str(item.get("apiId") or game_id).strip()
            if game_id and api_id and game_id in team_map and game_id not in seen_game_ids:
                team_specs.append((game_id, api_id))
                seen_game_ids.add(game_id)

    if not team_specs:
        print("ОШИБКА: не найдено ни одной команды для обновления.", file=sys.stderr)
        return 1

    # Keep the previous good data if an individual team is temporarily unavailable.
    updated_teams = {}
    override_ids = set((hltv_overrides.get("teams") or {}).keys()) if isinstance(hltv_overrides, dict) else set()
    if isinstance(old_feed, dict) and isinstance(old_feed.get("teams"), dict):
        for old_id, old_row in old_feed["teams"].items():
            # Empty API rows are not proof of an empty HLTV lineup. Keep only explicit HLTV zero-player overrides.
            if isinstance(old_row, dict) and not old_row.get("players") and old_id not in override_ids:
                continue
            updated_teams[old_id] = old_row

    fetched = 0
    skipped = []
    api_calls = 0

    for start in range(0, len(team_specs), BATCH_SIZE):
        batch_specs = team_specs[start:start + BATCH_SIZE]
        batch_api_ids = [api_id for _, api_id in batch_specs]
        try:
            payload = api_get_team_batch(batch_api_ids, api_key)
        except RuntimeError as exc:
            print(f"ОШИБКА пакета {start // BATCH_SIZE + 1}: {exc}", file=sys.stderr)
            return 1

        api_calls += int((payload.get("meta") or {}).get("batch", {}).get(
            "billedRequests", (len(batch_api_ids) + 9) // 10
        ))
        rows = payload["data"]
        by_slug = {
            str(row.get("slug") or "").lower(): row
            for row in rows
            if isinstance(row, dict) and row.get("slug")
        }

        for game_id, api_id in batch_specs:
            team = by_slug.get(api_id.lower()) or by_slug.get(game_id.lower())
            if not team:
                skipped.append(f"{game_id}: slug не найден в Cito API")
                continue

            roster = team.get("roster")
            # With expand=full, Cito may place subresources under "included".
            if not isinstance(roster, list):
                included = team.get("included")
                if isinstance(included, dict):
                    roster = included.get("roster")
                elif isinstance(included, list):
                    roster = next(
                        (part.get("roster") for part in included
                         if isinstance(part, dict) and isinstance(part.get("roster"), list)),
                        None,
                    )
            if not isinstance(roster, list):
                skipped.append(f"{game_id}: API не вернул состав")
                continue

            active_rows = [
                p for p in roster
                if isinstance(p, dict) and p.get("isActive") is True
            ]
            players = [
                player_row(p) for p in active_rows
                if str(p.get("role") or "").strip().lower() != "coach"
            ]
            players = [p for p in players if p["nick"]]
            if not players and game_id not in override_ids:
                skipped.append(f"{game_id}: пустой roster в Cito API, оставлен предыдущий состав")
                continue
            coaches = [
                player_row(p) for p in active_rows
                if str(p.get("role") or "").strip().lower() == "coach"
            ]

            # CounterManager supports 4-player teams: the user must sign
            # the fifth player before starting a match. Keep the real roster size.
            nicknames = [p["nick"].casefold() for p in players]
            if len(players) > 5 or len(set(nicknames)) != len(players):
                skipped.append(
                    f"{game_id}: больше 5 активных игроков или дубли никнеймов (получено {len(players)})"
                )
                continue

            entry = {"players": players}
            if coaches and coaches[0]["nick"]:
                entry["coach"] = {
                    "nick": coaches[0]["nick"],
                    "realName": coaches[0]["realName"],
                }
            updated_teams[game_id] = entry
            fetched += 1

        # A small pause keeps repeated requests gentle on the API.
        time.sleep(0.25)

    if fetched == 0 and not updated_teams:
        print("ОШИБКА: ни одного пригодного состава; rosters.json не изменён.", file=sys.stderr)
        return 1

    hltv_applied = apply_hltv_overrides(updated_teams, hltv_overrides)
    output = {
        "schemaVersion": 1,
        "updatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source": "Cito API + HLTV verified roster statuses",
        "hltvCheckedAt": str(hltv_overrides.get("checkedAt") or ""),
        "teams": updated_teams,
    }

    temp_file = OUTPUT_FILE.with_suffix(".json.tmp")
    with temp_file.open("w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
        f.write("\n")
    temp_file.replace(OUTPUT_FILE)

    print(f"Готово: обновлено команд в этом запуске: {fetched}.")
    print(f"Всего сохранено пригодных составов: {len(updated_teams)}.")
    print(f"Применено проверенных HLTV-снимков: {hltv_applied}.")
    print(f"Оценка запросов API: {api_calls}.")
    if skipped:
        print(f"Пропущено команд: {len(skipped)}.")
        for message in skipped[:30]:
            print(f"  - {message}")
        if len(skipped) > 30:
            print(f"  ... и ещё {len(skipped) - 30}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
