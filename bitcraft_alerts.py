"""BitCraft Alerts: Windows notifications for stamina, food, jobs and crafts.

Reads live game state from the community read-only relay (relay.bitcraftsync.app).
Usage:  python bitcraft_alerts.py            (uses config.toml next to this file)
        python bitcraft_alerts.py --selftest
"""
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path

import websocket  # pip install websocket-client

RELAY = "relay.bitcraftsync.app"
UA = {"User-Agent": "bitcraft-alerts"}
MAX_HEALTH, MAX_STAMINA, MAX_SATIATION = 0, 1, 19  # indexes in character_stats_state.values (CharacterStatType enum)
LEVELS = {"hp": ("health_state", "health", MAX_HEALTH),
          "stamina": ("stamina_state", "stamina", MAX_STAMINA),  # kind -> (table, field, max stat index)
          "food": ("satiation_state", "satiation", MAX_SATIATION)}
COMPLETE = 2  # passive_craft_state.status: 0 queued, 1 processing, 2 complete
REARM = 5  # % must climb above a threshold before it can alert again (stops flicker spam)
PLAYER_TABLES = ["health_state", "stamina_state", "satiation_state", "character_stats_state", "active_buff_state",
                 "player_action_state", "progressive_action_state", "passive_craft_state"]
TARGET_TABLES = ["resource_state", "resource_health_state", "project_site_state", "terraform_progress_state"]
TABLES = PLAYER_TABLES + TARGET_TABLES + ["building_state"]  # target/building rows follow what you work on and
# where your crafts are; both are subscribed by id as they show up
OWNER_TABLES = {"progressive_action_state", "passive_craft_state"}  # filtered by owner, the rest by entity_id
KEYS = {"player_action_state": "auto_id"}  # primary key when it isn't entity_id (a player has several action rows)
DESCS = ["crafting_recipe_desc", "item_desc", "cargo_desc", "buff_desc", "resource_desc", "construction_recipe_desc",
         "terraform_recipe_desc", "building_desc"]
NO_TERRAFORM = 32767  # terraform_progress_state height target when nothing is planned
FROZEN = getattr(sys, "frozen", False)  # running as the PyInstaller .exe
# The .exe unpacks to a temp folder that is deleted on exit, so it keeps settings in %APPDATA%.
APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / "BitCraftAlerts" if FROZEN else Path(__file__).parent
APP_DIR.mkdir(parents=True, exist_ok=True)
CONFIG = APP_DIR / "config.toml"
DEFAULTS = {"players": [], "hp_loss_alert": 30, "stamina_alerts": [0, 25], "food_alerts": [], "idle_alert_seconds": 10,
            "craft_done": True, "passive_craft_done": True, "job_done": True, "show_job": True, "show_crafts": True,
            "show_passive": True, "show_buffs": True, "show_food": True, "show_hp": True, "flash_window": False, "history_lines": 5}
MAX_HISTORY = 50
NOT_WORK = {"none", "stationaryEmote", "mobileEmote", "sleep", "teleport", "death", "climb",
            "playerMove", "deployableMove", "useElevator", "setHome"}  # actions that don't count as working


def get_json(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
        return json.load(r)


def regions():
    """[(database, port)] of live region mirrors, e.g. ('idc-17', 3017)."""
    src = get_json(f"https://{RELAY}/health")["sources"]
    return sorted((s["database"], s["port"]) for k, s in src.items()
                  if k.startswith("idc-") and s.get("connectivity") == "live")


def field_names(db, port):
    """({table: [field, ...]}, [action type names]). Updates arrive as positional arrays,
    so we name fields from the schema; action types are an enum sent as its index."""
    s = get_json(f"https://{RELAY}:{port}/v1/database/{db}/schema?version=9")
    types = s["typespace"]["types"]
    elements = {t["name"]: types[t["product_type_ref"]]["Product"]["elements"] for t in s["tables"]}
    fields = {name: [e["name"]["some"] for e in els] for name, els in elements.items() if name in TABLES + DESCS}
    ref = next(e["algebraic_type"]["Ref"] for e in elements["player_action_state"] if e["name"]["some"] == "action_type")
    return fields, [v["name"]["some"] for v in types[ref]["Sum"]["variants"]]


def decode(fields, table, raw):
    row = json.loads(raw)
    return row if isinstance(row, dict) else dict(zip(fields[table], row))


def table_updates(fields, tables):
    """[(table, deletes, inserts)] from a SpacetimeDB v1 JSON 'tables' list, one entry per table.
    The relay sends a separate block per subscription query (so per character), several with the same
    table name; they're merged because a snapshot replaces a table's rows in one go."""
    merged = {}
    for t in tables:
        name = t["table_name"]
        dels, ins = merged.setdefault(name, ([], []))
        dels += [decode(fields, name, r) for u in t["updates"] for r in u["deletes"]]
        ins += [decode(fields, name, r) for u in t["updates"] for r in u["inserts"]]
    return [(name, dels, ins) for name, (dels, ins) in merged.items()]


def resolve_player(name):
    if name.isdigit():
        return int(name), name
    q = urllib.parse.quote(name)
    found = get_json(f"https://bitjita.com/api/players?q={q}")["players"]
    for p in found:
        if p["username"].lower() == name.lower():
            return int(p["entityId"]), p["username"]
    close = ", ".join(p["username"] for p in found[:10]) or "none"
    raise ValueError(f"Player '{name}' not found on bitjita. Close matches: {close}")


def load_config():
    return {**DEFAULTS, **(tomllib.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {})}


def save_config(cfg):
    v = json.dumps  # JSON numbers, bools, strings and flat lists are also valid TOML
    CONFIG.write_text(f"""# BitCraft Alerts settings. Easiest to change from the app: right-click > Settings.

# Your character names (exact spelling), or entity ids. Changing these needs a restart.
players = {v(cfg["players"])}

# Notify when stamina / food fall to or below each of these percentages. [] turns it off.
stamina_alerts = {v(cfg["stamina_alerts"])}
food_alerts = {v(cfg["food_alerts"])}

# Warn that you're in danger once you've lost this % of your HP (30 = at 70% HP or lower). 0 turns it off.
hp_loss_alert = {v(cfg["hp_loss_alert"])}

# Notify when your character stops working for this many seconds. 0 turns it off.
idle_alert_seconds = {v(cfg["idle_alert_seconds"])}

# Notify when a station craft you started reaches 100% / when all your passive crafts in a building finish.
craft_done = {v(cfg["craft_done"])}
passive_craft_done = {v(cfg["passive_craft_done"])}

# Notify when the job you're doing is finished: resource used up, building built, terraforming done.
job_done = {v(cfg["job_done"])}

# Flash the window on alerts: red fast for HP danger, yellow slow for stamina, green tick when a job/craft is done.
flash_window = {v(cfg["flash_window"])}

# What the window shows.
show_job = {v(cfg["show_job"])}
show_crafts = {v(cfg["show_crafts"])}
show_passive = {v(cfg["show_passive"])}
show_buffs = {v(cfg["show_buffs"])}  # the Modifiers section
show_food = {v(cfg["show_food"])}
show_hp = {v(cfg["show_hp"])}

# How many recent alerts to list at the bottom of the window (0 hides the list, max {MAX_HISTORY}).
history_lines = {v(cfg["history_lines"])}
""", encoding="utf-8")


def recipe_label(name, crafted, consumed, names):
    """'Package {1} into {0}' -> 'Package Fish into Fish Crate': {0} is the first item made, {1} the first used.
    Stacks start [item_id, quantity, kind]; kind [0] is an item, [1] cargo; names = [item names, cargo names]."""
    for slot, stacks in (("{0}", crafted), ("{1}", consumed)):
        if slot in name:
            item_id, _, kind = stacks[0][:3] if stacks else (None, 0, [0])
            name = name.replace(slot, names[kind[0]].get(item_id, "?"))
    return name


def load_descs(fields, db, port):
    """Names and sizes from the static desc tables (one-shot subscription):
    recipes {id: (label, actions_required, seconds)}, buffs {id: (name, beneficial)},
    resources {id: (name, max_health)}, constructions {id: (name, actions_required)},
    terraform {recipe id (height difference): progress needed for one height step}."""
    ws = websocket.create_connection(f"wss://{RELAY}:{port}/v1/database/{db}/subscribe",
                                     subprotocols=["v1.json.spacetimedb"], timeout=120)
    ws.send(json.dumps({"Subscribe": {"query_strings": [f"SELECT * FROM {t}" for t in DESCS], "request_id": 1}}))
    while "InitialSubscription" not in (m := json.loads(ws.recv())):
        pass
    ws.close()
    rows = {name: ins for name, _, ins in table_updates(fields, m["InitialSubscription"]["database_update"]["tables"])}
    names = [{r["id"]: r["name"] for r in rows["item_desc"]}, {r["id"]: r["name"] for r in rows["cargo_desc"]}]
    recipes = {}
    for r in rows["crafting_recipe_desc"]:
        label = recipe_label(r["name"], r["crafted_item_stacks"], r["consumed_item_stacks"], names)
        recipes[r["id"]] = (label, r["actions_required"], r["time_requirement"])
    return {"recipes": recipes,
            "buffs": {r["id"]: (r["description"], r["beneficial"]) for r in rows["buff_desc"]},
            "resources": {r["id"]: (r["name"], r["max_health"]) for r in rows["resource_desc"]},
            "constructions": {r["id"]: (r["name"], r["actions_required"]) for r in rows["construction_recipe_desc"]},
            "terraform": {r["difference"]: r["actions_count"] for r in rows["terraform_recipe_desc"]},
            "buildings": {r["id"]: r["name"] for r in rows["building_desc"]}}


class Watcher:
    """Holds the rows we subscribe to and turns changes into alert messages."""

    def __init__(self, players, cfg, descs=None, action_names=()):
        self.players = players  # {entity_id: name}
        descs = descs or {}
        self.recipes, self.buffs = descs.get("recipes", {}), descs.get("buffs", {})
        self.resources, self.constructions = descs.get("resources", {}), descs.get("constructions", {})
        self.terraform, self.building_names = descs.get("terraform", {}), descs.get("buildings", {})
        self.cfg = cfg  # replaced live by the settings window
        self.action_names = list(action_names)
        self.rows = {t: {} for t in TABLES}  # table -> {primary key: (region, row)}
        self.alerted = {}  # (player id, kind) -> thresholds already notified
        self.working = {}  # player id -> was working at the last check_idle
        self.finished = set()  # job targets already alerted as finished
        self.target_owner = {}  # job target id -> player ids that worked on it

    @property
    def idle_secs(self):
        return self.cfg["idle_alert_seconds"]

    def apply(self, region, table, deletes, inserts, initial=False):
        store, prev, alerts, buildings, key = self.rows[table], {}, [], set(), KEYS.get(table, "entity_id")
        if initial:  # a (re)subscribe replaces everything we knew from this region
            for k in [k for k, (reg, _) in store.items() if reg == region]:
                prev[k] = store.pop(k)[1]
        for r in deletes:
            prev[r[key]] = store.pop(r[key], (None, r))[1]
        for r in inserts:
            old = prev.pop(r[key], None)
            store[r[key]] = (region, r)
            if old is None:  # first sight of a row: no "before" to compare with
                continue
            if table in TARGET_TABLES:
                alerts += self._job_finished(table, old, r)
            if table == "progressive_action_state" and self.cfg["craft_done"] and self._done(r) and not self._done(old):
                name = self.players.get(r["owner_entity_id"], "?")
                alerts.append(f"{name}: craft finished: {self._label(r)} x{r['craft_count']}")
            if table == "passive_craft_state" and self.cfg["passive_craft_done"] \
                    and r["status"][0] == COMPLETE and old["status"][0] != COMPLETE:
                buildings.add((r["owner_entity_id"], r["building_entity_id"], self._label(r)))
        for owner, building, label in buildings:
            batch = [row for _, row in store.values()
                     if row["owner_entity_id"] == owner and row["building_entity_id"] == building]
            if all(row["status"][0] == COMPLETE for row in batch):
                alerts.append(f"{self.players.get(owner, '?')}: passive crafts done: {len(batch)}x {label}")
        if table in TARGET_TABLES and not initial:  # rows left in prev were deleted, not updated
            for old in prev.values():
                alerts += self._job_finished(table, old, None)
        if table == "player_action_state":  # who works on what, kept after the action ends for job-done alerts
            for r in inserts:
                if r["target"][0] == 0 and r["entity_id"] in self.players:
                    self.target_owner.setdefault(r["target"][1], set()).add(r["entity_id"])
        if table in ("health_state", "stamina_state", "satiation_state", "character_stats_state"):
            alerts += self.check_levels()
        return alerts

    def _recipe(self, r):
        return self.recipes.get(r["recipe_id"], (f"recipe {r['recipe_id']}", 0, 0))

    def _label(self, r):
        return self._recipe(r)[0]

    def _pct(self, r):
        need = self._recipe(r)[1] * r["craft_count"]
        return min(100, 100 * r["progress"] / need) if need > 0 else 0

    def _done(self, r):
        return self._pct(r) >= 100

    def _work_actions(self, pid=None, region=None):
        """[(end time, action name, row)] of work actions, optionally for one player / region."""
        acts = []
        for reg, r in self.rows["player_action_state"].values():
            i = r["action_type"][0]
            name = self.action_names[i] if i < len(self.action_names) else f"action {i}"
            if name not in NOT_WORK and pid in (None, r["entity_id"]) and region in (None, reg):
                acts.append(((r["start_time"] + r["duration"]) / 1000, name, r))
        return acts

    def activity(self, pid):
        """(action label, unix time the latest work action ends) for a player, or None if no work action."""
        acts = self._work_actions(pid)
        if not acts:
            return None
        end, name, _ = max(acts, key=lambda a: a[0])
        return re.sub(r"(?<!^)([A-Z])", r" \1", name).capitalize(), end  # repairBuilding -> Repair building

    def targets(self, region):
        """Entity ids this region's work actions are aimed at: the rows to subscribe to for job progress."""
        return {r["target"][1] for _, _, r in self._work_actions(region=region) if r["target"][0] == 0}

    def buildings(self, region):
        """Building ids your crafts in this region sit in: subscribed to get the station names."""
        return {r["building_entity_id"] for t in OWNER_TABLES for reg, r in self.rows[t].values() if reg == region}

    def station(self, building_id):
        b = self.rows["building_state"].get(building_id)
        return self.building_names.get(b[1]["building_description_id"], "Station") if b else "Station"

    def job(self, pid):
        """(what, percent or None, note or None) for the target of the player's latest work action."""
        acts = self._work_actions(pid)
        r = max(acts, key=lambda a: a[0])[2] if acts else None
        if not r or r["target"][0] != 0:
            return None
        t = r["target"][1]
        get = lambda table: self.rows[table].get(t, (None, None))[1]
        if rs := get("resource_state"):
            name, max_hp = self.resources.get(rs["resource_id"], (f"resource {rs['resource_id']}", 0))
            hp = get("resource_health_state")
            return name, (100 * (1 - hp["health"] / max_hp) if hp and max_hp else 0), None
        if ps := get("project_site_state"):
            name, need = self.constructions.get(ps["construction_recipe_id"], ("building", 0))
            return name, (min(100, 100 * ps["progress"] / need) if need else None), None
        if (tp := get("terraform_progress_state")) and tp["final_height_target"] != NO_TERRAFORM:
            # % of the current height step: the action's recipe id picks the step size (checked live:
            # recipe 25 needs 1380, progress went +20 a swing and the step completed after 1372)
            need = self.terraform.get(r["recipe_id"][1]) if r["recipe_id"][0] == 0 else None
            pct = min(100, 100 * max(0, tp["progress"]) / need) if need else None
            steps = abs(tp["next_height_target"] - tp["final_height_target"]) + 1
            return f"to height {tp['final_height_target']}", pct, f"{steps} step{'s' * (steps != 1)} left"
        for _, c in self.rows["progressive_action_state"].values():
            if t in (c["entity_id"], c["building_entity_id"]):
                return self._label(c), self._pct(c), None
        return None

    def _job_finished(self, table, old, new):
        """Alert when a job target is done. new is None when the row was deleted."""
        t = old["entity_id"]
        if not self.cfg["job_done"] or t in self.finished:
            return []
        if table == "resource_state" and new is None:
            what = f"{self.resources.get(old['resource_id'], ('resource',))[0]} used up"
        elif table == "resource_health_state" and old["health"] > 0 >= (new["health"] if new else 0):
            rs = self.rows["resource_state"].get(t)
            what = f"{self.resources.get(rs[1]['resource_id'], ('resource',))[0] if rs else 'Resource'} used up"
        elif table == "project_site_state" and (new is None or self.constructions.get(
                new["construction_recipe_id"], ("", 0))[1] <= new["progress"]):
            what = f"{self.constructions.get(old['construction_recipe_id'], ('Building',))[0]} built"
        elif table == "terraform_progress_state" and old["final_height_target"] != NO_TERRAFORM and (
                new is None or new["final_height_target"] == NO_TERRAFORM
                # seen live: on the last step (next == final) progress resets when the tile is done
                or (old["next_height_target"] == old["final_height_target"] and new["progress"] < old["progress"])):
            what = "terraforming finished"
        else:
            return []
        self.finished.add(t)
        #  grows by one small entry per target worked on; fine for a session, prune if it ever matters
        who = ", ".join(sorted(self.players[p] for p in self.target_owner.get(t, ()))) or "?"
        return [f"{who}: {what}"]

    def is_working(self, pid, now):
        act = self.activity(pid)
        #  compares server action times with this PC's clock; a clock that's off by more than
        # the grace period shows Idle too early/late. Sync Windows time if that happens.
        return act is not None and now <= act[1] + (self.idle_secs or 10)

    def check_idle(self, now):
        """'stopped working' alerts. Called every second: a stop shows up as no updates, so it needs a clock."""
        alerts = []
        for pid, name in self.players.items():
            working = self.is_working(pid, now)
            if self.idle_secs and self.working.get(pid) and not working:
                act = self.activity(pid)
                alerts.append(f"{name}: stopped working" + (f" ({act[0]})" if act else ""))
            self.working[pid] = working
        return alerts

    def level(self, pid, kind):
        """(current, max) stamina or food for a player, or None until both rows have arrived."""
        table, field, stat = LEVELS[kind]
        cur, cs = self.rows[table].get(pid), self.rows["character_stats_state"].get(pid)
        return (cur[1][field], cs[1]["values"][stat]) if cur and cs and cs[1]["values"][stat] > 0 else None

    def active_buffs(self, pid, now):
        """[(name, seconds left, beneficial)] of timed buffs still running, soonest to end first."""
        row = self.rows["active_buff_state"].get(pid)
        out = []
        for b in row[1]["active_buffs"] if row else []:
            buff_id, start, duration = b[0], b[1], b[2]
            start = start["__timestamp_micros_since_unix_epoch__"] / 1e6 if isinstance(start, dict) else start[0]
            #  some buffs only tick while you're online; real time is used for all, so those
            # can show as ended early after time offline.
            if start and duration > 0 and now < start + duration:
                name, good = self.buffs.get(buff_id, (f"buff {buff_id}", True))
                out.append((name, start + duration - now, good))
        return sorted(out, key=lambda b: b[1])

    def summary(self, pid, now):
        """What the window shows for one player: stamina, station crafts and passive crafts, each craft
        tagged with its station's name so the window can group them."""
        stamina = self.level(pid, "stamina")
        crafts = [(self.station(r["building_entity_id"]), self._label(r), r["craft_count"], self._pct(r))
                  for _, r in self.rows["progressive_action_state"].values() if r["owner_entity_id"] == pid]
        groups = {}  # (building, label) -> [done, total, seconds left of the running one]
        for _, r in self.rows["passive_craft_state"].values():
            if r["owner_entity_id"] != pid:
                continue
            g = groups.setdefault((r["building_entity_id"], self._label(r)), [0, 0, None])
            g[1] += 1
            if r["status"][0] == COMPLETE:
                g[0] += 1
            elif r["status"][0] == 1:  # processing: timestamp is its start time
                ts = r["timestamp"]
                start = (ts["__timestamp_micros_since_unix_epoch__"] if isinstance(ts, dict) else ts[0]) / 1e6
                g[2] = max(0, start + self._recipe(r)[2] - now)
        passive = sorted((self.station(b), label, *g) for (b, label), g in groups.items())
        return stamina, sorted(crafts), passive

    def in_danger(self):
        """True while any player's HP danger alert is armed: it clears once HP climbs back above the limit + REARM."""
        return any(self.alerted.get((pid, "hp")) for pid in self.players)

    def check_levels(self):
        """Stamina / food threshold alerts. Also called after settings change the thresholds."""
        alerts = []
        for pid, name in self.players.items():
            for kind in LEVELS:
                lv = self.level(pid, kind)
                if not lv:
                    continue
                pct = 100 * lv[0] / lv[1]
                done = self.alerted.setdefault((pid, kind), set())
                done -= {t for t in done if pct > t + REARM}
                loss = self.cfg["hp_loss_alert"]
                limits = ([100 - loss] if loss else []) if kind == "hp" else self.cfg[f"{kind}_alerts"]
                new = [t for t in sorted(limits) if pct <= t and t not in done]
                done.update(new)
                if new and kind == "hp":
                    alerts.append(f"{name}: IN DANGER! lost {100 - pct:.0f}% HP ({lv[0]:.0f} / {lv[1]:.0f} left)")
                elif new:
                    alerts.append(f"{name}: {kind} at {pct:.0f}% (alert <= {min(new)}%)")
        return alerts


FLASHES = deque()  # alert texts waiting for the window to flash them (notify can run on any thread)


def flash_kind(msg):
    """Which window flash an alert gets: 'hp', 'stamina', 'done' or None.
     matches the alert texts Watcher writes; selftest pins each one, so a reworded alert fails there."""
    if "IN DANGER" in msg:
        return "hp"
    if ": stamina at " in msg:
        return "stamina"
    if any(s in msg for s in ("craft finished", "crafts done", "used up", " built", "terraforming finished")):
        return "done"
    return None


RECENT = deque(maxlen=5)  # last alerts, shown at the bottom of the window; length = history_lines setting


def set_history(n):
    global RECENT
    RECENT = deque(list(RECENT)[:n], maxlen=n)  # newest are at the front; keep those


def notify(msg):
    RECENT.appendleft(f"{time.strftime('%H:%M')}  {msg}")
    FLASHES.append(msg)
    print(time.strftime("%H:%M:%S"), msg, flush=True)
    # Windows PowerShell 5 can raise WinRT toasts; text goes in via env vars so nothing needs escaping.
    ps = ("[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]>$null;"
          "$x=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent(1);"
          "$t=$x.GetElementsByTagName('text');$t.Item(0).InnerText='BitCraft';$t.Item(1).InnerText=$env:BA_MSG;"
          "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
          "'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe')"
          ".Show([Windows.UI.Notifications.ToastNotification]::new($x))")
    subprocess.Popen(["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                     env={**os.environ, "BA_MSG": msg}, creationflags=subprocess.CREATE_NO_WINDOW)


def watch_region(db, port, fields, watcher, lock):
    pids = list(watcher.players)
    base = [f"SELECT * FROM {t} WHERE {'owner_entity_id' if t in OWNER_TABLES else 'entity_id'} = {p}"
            for p in pids for t in PLAYER_TABLES]
    subscribed = {}  # "ids": (job targets, craft buildings) in the current subscription

    def wanted():
        return watcher.targets(db), watcher.buildings(db)

    def subscribe(ws, ids):
        # Sending Subscribe again replaces the whole set; the relay answers with a fresh snapshot.
        subscribed["ids"] = ids
        targets, buildings = ids
        queries = base + [f"SELECT * FROM {t} WHERE entity_id = {e}" for e in sorted(targets) for t in TARGET_TABLES] \
            + [f"SELECT * FROM building_state WHERE entity_id = {b}" for b in sorted(buildings)]
        ws.send(json.dumps({"Subscribe": {"query_strings": queries, "request_id": 1}}))

    def on_open(ws):
        with lock:
            ids = wanted()
        subscribe(ws, ids)

    def on_message(ws, raw):
        m = json.loads(raw)
        if "InitialSubscription" in m:
            tables, initial = m["InitialSubscription"]["database_update"]["tables"], True
        elif "TransactionUpdate" in m:
            tables, initial = m["TransactionUpdate"]["status"].get("Committed", {}).get("tables", []), False
        else:
            if "SubscriptionError" in m:
                print(f"[{db}] subscription error: {m}", flush=True)
            return
        updates = list(table_updates(fields, tables))
        if initial:  # tables with no rows are left out of the snapshot but still need clearing
            updates += [(t, [], []) for t in TABLES if t not in {u[0] for u in updates}]
        with lock:
            alerts = [msg for name, dels, ins in updates for msg in watcher.apply(db, name, dels, ins, initial)]
            ids = wanted()
        for msg in alerts:
            notify(msg)
        if ids != subscribed.get("ids"):  # new job target or new crafting station: follow it
            subscribe(ws, ids)

    while True:  #  fixed 30 s retry; the relay allows ~30 handshakes/min per IP
        websocket.WebSocketApp(f"wss://{RELAY}:{port}/v1/database/{db}/subscribe",
                               subprotocols=["v1.json.spacetimedb"], on_open=on_open, on_message=on_message,
                               on_error=lambda ws, e: print(f"[{db}] {e}", flush=True)
                               ).run_forever(ping_interval=60, ping_timeout=30)
        time.sleep(30)


def start(app):
    """Background startup: look up players, load recipes, connect to every region."""
    try:
        if not app.cfg["players"]:
            raise ValueError("no players set. Right-click > Settings to add your character.")
        app.status = "Looking up players..."
        players = dict(resolve_player(n) for n in app.cfg["players"])
        regs = regions()
        fields, action_names = field_names(*regs[0])
        app.status = "Loading recipe names..."
        watcher = Watcher(players, app.cfg, load_descs(fields, *regs[0]), action_names)
        app.status = "Connecting..."
        for db, port in regs:
            threading.Thread(target=watch_region, args=(db, port, fields, watcher, app.lock), daemon=True).start()
            time.sleep(1)  # stay under the relay's burst limit of 10 handshakes
        app.watcher, app.status = watcher, ""
    except Exception as e:
        app.status = f"Error: {e}"


def fmt_secs(s):
    s = int(s)
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}" if s >= 3600 else f"{s // 60}:{s % 60:02}"


class Overlay:
    """Borderless window: drag anywhere, right-click for menu, pin toggles always-on-top."""
    W, BG, FG, DIM, BAR = 300, "#1e1f24", "#e8e8e8", "#9a9aa0", "#34353b"
    GREEN, AMBER, RED = "#4caf50", "#f0b429", "#e5484d"
    # kind -> (colour, pulse period s or 0 for one fade in/out with a tick, length s); earlier = more urgent
    # length None: the HP flash pulses until HP recovers
    FLASH = {"hp": (RED, 0.5, None), "stamina": (AMBER, 2.0, 8.0), "done": (GREEN, 0, 2.2)}

    def __init__(self):
        import tkinter as tk
        self.prefs = APP_DIR / "window.json"
        p = json.loads(self.prefs.read_text()) if self.prefs.exists() else {}
        self.root = root = tk.Tk()
        root.title("BitCraft Alerts")
        icon = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "icon.ico"  # bundled into the .exe
        if icon.exists():
            root.iconbitmap(default=str(icon))  # default= also applies to the Settings window
        root.overrideredirect(True)
        root.geometry(f"+{p.get('x', 100)}+{p.get('y', 100)}")
        root.attributes("-alpha", 0.93)
        self.topmost = tk.BooleanVar(value=p.get("topmost", True))
        self.W, self.fixed_h = p.get("width", self.W), p.get("height")  # height None = fit to content
        self.apply_topmost()
        self.c = tk.Canvas(root, width=self.W, height=60, bg=self.BG, highlightthickness=0, yscrollincrement=18)
        self.c.pack(fill="both", expand=True)
        self.c.bind("<ButtonPress-1>", self.grab)
        self.c.bind("<B1-Motion>", self.drag)
        self.c.bind("<ButtonRelease-1>", lambda e: self.save())
        self.c.bind("<MouseWheel>", lambda e: self.c.yview_scroll(-e.delta // 120, "units"))
        grip = tk.Label(root, text="◢", bg=self.BG, fg=self.DIM, font=("Segoe UI", 8), cursor="size_nw_se")
        grip.place(relx=1, rely=1, anchor="se")
        grip.bind("<ButtonPress-1>", self.grab_resize)
        grip.bind("<B1-Motion>", self.resize)
        grip.bind("<ButtonRelease-1>", lambda e: self.save())
        menu = tk.Menu(root, tearoff=0)
        menu.add_command(label="Settings...", command=self.open_settings)
        menu.add_command(label="Fit height to content", command=self.fit_height)
        menu.add_checkbutton(label="Always on top", variable=self.topmost, command=self.apply_topmost)
        menu.add_command(label="Quit", command=self.quit)
        self.c.bind("<Button-3>", lambda e: menu.tk_popup(e.x_root, e.y_root))
        self.cfg, self.settings_win = load_config(), None
        set_history(self.cfg["history_lines"])
        self.lock, self.watcher, self.status = threading.Lock(), None, "Starting..."
        # see-through layer over the window; (kind, start time, length s or None, is a test); pending test steps
        self.flash_win, self.flashing, self.test_jobs = None, None, []
        threading.Thread(target=start, args=(self,), daemon=True).start()
        self.render()

    def grab(self, e):
        self.dx, self.dy = e.x, e.y

    def drag(self, e):
        self.root.geometry(f"+{e.x_root - self.dx}+{e.y_root - self.dy}")

    def save(self):
        self.prefs.write_text(json.dumps({"x": self.root.winfo_x(), "y": self.root.winfo_y(),
                                          "topmost": self.topmost.get(), "width": self.W, "height": self.fixed_h}))

    MIN_W, MIN_H = 240, 80

    def grab_resize(self, e):
        self.rs = (e.x_root, e.y_root, self.W, self.c.winfo_height())

    def resize(self, e):
        x0, y0, w0, h0 = self.rs
        self.W = max(self.MIN_W, w0 + e.x_root - x0)
        self.fixed_h = max(self.MIN_H, h0 + e.y_root - y0)  # once dragged, height is yours; content scrolls
        self.draw()

    def fit_height(self):
        self.fixed_h = None
        self.c.yview_moveto(0)
        self.draw()
        self.save()

    def apply_topmost(self):
        self.root.attributes("-topmost", self.topmost.get())
        if hasattr(self, "c"):
            self.save()

    def toggle_topmost(self):
        self.topmost.set(not self.topmost.get())
        self.apply_topmost()

    def quit(self):
        self.save()
        self.root.destroy()

    def open_settings(self):
        import tkinter as tk
        if self.settings_win and self.settings_win.winfo_exists():
            self.settings_win.lift()
            return
        cfg, BG, FG, DIM, FIELD = self.cfg, self.BG, self.FG, self.DIM, self.BAR
        font, bold = ("Segoe UI", 9), ("Segoe UI", 9, "bold")
        win = self.settings_win = tk.Toplevel(self.root, bg=BG, highlightthickness=1, highlightbackground=FIELD)
        win.title("BitCraft Alerts - Settings")
        win.overrideredirect(True)  # same look as the main window: own header, drag to move
        win.attributes("-topmost", self.topmost.get())
        win.geometry(f"+{self.root.winfo_x() + 20}+{self.root.winfo_y() + 40}")

        head = tk.Frame(win, bg=BG)
        head.pack(fill="x", padx=10, pady=(6, 0))
        title = tk.Label(head, text="Settings", bg=BG, fg=DIM, font=bold)
        title.pack(side="left")
        close = tk.Label(head, text="✕", bg=BG, fg=DIM, font=("Segoe UI", 10), cursor="hand2")
        close.pack(side="right")
        close.bind("<Button-1>", lambda e: win.destroy())
        for w in (head, title):  # drag by the header
            w.bind("<ButtonPress-1>", lambda e: setattr(win, "_grab", (e.x_root - win.winfo_x(), e.y_root - win.winfo_y())))
            w.bind("<B1-Motion>", lambda e: win.geometry(f"+{e.x_root - win._grab[0]}+{e.y_root - win._grab[1]}"))

        frm = tk.Frame(win, bg=BG, padx=14, pady=4)
        frm.pack()
        row = iter(range(100))

        def heading(s):
            tk.Label(frm, text=s, bg=BG, fg=FG, font=("Segoe UI", 10, "bold")).grid(
                row=next(row), column=0, columnspan=2, sticky="w", pady=(10, 2))

        def entry(label, value, hint=""):
            r = next(row)
            tk.Label(frm, text=label, bg=BG, fg=FG, font=font).grid(row=r, column=0, sticky="w")
            var = tk.StringVar(value=value)
            tk.Entry(frm, textvariable=var, width=26, bg=FIELD, fg=FG, insertbackground=FG, relief="flat",
                     font=font, highlightthickness=1, highlightbackground=FIELD, highlightcolor=self.AMBER
                     ).grid(row=r, column=1, sticky="w", padx=(10, 0), pady=2, ipady=2)
            if hint:
                tk.Label(frm, text=hint, bg=BG, fg=DIM, font=("Segoe UI", 8)).grid(
                    row=next(row), column=1, sticky="w", padx=(10, 0))
            return var

        def check(label, key):
            var = tk.BooleanVar(value=cfg[key])
            tk.Checkbutton(frm, text=label, variable=var, bg=BG, fg=FG, font=font, selectcolor=FIELD,
                           activebackground=BG, activeforeground=FG, highlightthickness=0, bd=0
                           ).grid(row=next(row), column=0, columnspan=2, sticky="w")
            return key, var

        def button(parent, text, command, color):
            b = tk.Label(parent, text=text, bg=color, fg=BG if color != FIELD else FG, font=bold,
                         padx=16, pady=4, cursor="hand2")
            b.bind("<Button-1>", lambda e: command())
            return b

        heading("Characters")
        players = entry("Names", ", ".join(cfg["players"]), "comma-separated; a change restarts the app")
        heading("Alerts")
        stamina = entry("Stamina at or below %", ", ".join(map(str, cfg["stamina_alerts"])), "e.g. 0, 25 (empty = off)")
        food = entry("Food at or below %", ", ".join(map(str, cfg["food_alerts"])), "e.g. 20 (empty = off)")
        hp = entry("Danger when HP lost %", str(cfg["hp_loss_alert"]), "e.g. 30 = warn at 70% HP (0 = off)")
        idle = entry("Stopped working after (s)", str(cfg["idle_alert_seconds"]), "0 = off")
        checks = [check("Station craft finished", "craft_done"), check("Passive crafts finished", "passive_craft_done"),
                  check("Job finished (gather / build / terraform)", "job_done"),
                  check("Flash the window on alerts", "flash_window")]
        heading("Show in window")
        checks += [check("HP bar", "show_hp"), check("Current job", "show_job"), check("Food level", "show_food"), check("Modifiers (buffs / debuffs)", "show_buffs"),
                   check("Station crafts", "show_crafts"), check("Passive crafts", "show_passive")]
        history = entry("Alert history lines", str(cfg["history_lines"]), f"0 hides it, max {MAX_HISTORY}")
        error = tk.Label(frm, text="", bg=BG, fg=self.RED, font=font, wraplength=320, justify="left")
        error.grid(row=next(row), column=0, columnspan=2, sticky="w", pady=(6, 0))

        def pcts(var, what):
            vals = [int(x) for x in var.get().replace(" ", "").split(",") if x]
            if any(not 0 <= v <= 100 for v in vals):
                raise ValueError(f"{what}: use numbers from 0 to 100")
            return sorted(set(vals))

        def save():
            try:
                new = {**cfg, "players": [p.strip() for p in players.get().split(",") if p.strip()],
                       "stamina_alerts": pcts(stamina, "Stamina %"), "food_alerts": pcts(food, "Food %"),
                       "hp_loss_alert": (pcts(hp, "HP lost %") or [0])[-1],
                       "idle_alert_seconds": max(0, int(idle.get() or 0)),
                       "history_lines": min(MAX_HISTORY, max(0, int(history.get() or 0))),
                       **{k: v.get() for k, v in checks}}
            except ValueError as e:
                error.config(text=str(e) if "use numbers" in str(e) else "Use whole numbers, e.g. 0, 25")
                return
            restart = new["players"] != cfg["players"]
            self.cfg = new
            save_config(new)
            set_history(new["history_lines"])
            win.destroy()
            if restart:  # players are baked into the subscriptions; simplest is a fresh start
                self.quit()
                # the .exe child must unpack fresh: this copy's unpack folder is deleted when it closes
                subprocess.Popen([sys.executable] if FROZEN else [sys.executable, str(Path(__file__).resolve())],
                                 env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})
                return
            if self.watcher:  # render() also hands the watcher self.cfg every tick
                with self.lock:
                    self.watcher.cfg = new
                    alerts = self.watcher.check_levels()
                for msg in alerts:
                    notify(msg)

        btns = tk.Frame(frm, bg=BG)
        btns.grid(row=next(row), column=0, columnspan=2, sticky="e", pady=(8, 10))
        button(btns, "Cancel", win.destroy, FIELD).pack(side="right")
        button(btns, "Save", save, self.AMBER).pack(side="right", padx=8)
        button(btns, "Test flash", self.test_flash, FIELD).pack(side="right")
        win.bind("<Return>", lambda e: save())
        win.bind("<Escape>", lambda e: win.destroy())

    def text(self, x, y, s, color=None, bold=False, anchor="nw", size=9):
        return self.c.create_text(x, y, text=s, fill=color or self.FG, anchor=anchor,
                                  font=("Segoe UI", size, "bold" if bold else "normal"))

    def button(self, x, s, color, command):
        item = self.text(x, 6, s, color, anchor="ne", size=10)
        self.c.tag_bind(item, "<Button-1>", lambda e: command())

    def bar(self, y, frac, label, color):
        x0, x1 = 10, self.W - 10
        self.c.create_rectangle(x0, y, x1, y + 16, fill=self.BAR, width=0)
        self.c.create_rectangle(x0, y, x0 + (x1 - x0) * max(0, min(1, frac)), y + 16, fill=color, width=0)
        self.text(self.W / 2, y + 8, label, anchor="center", size=8, bold=True)

    def section(self, y, title):
        """Small section heading with a rule after it; returns the y below it."""
        item = self.text(10, y + 2, title.upper(), self.DIM, bold=True, size=7)
        x = self.c.bbox(item)[2] + 6
        self.c.create_line(x, y + 9, self.W - 10, y + 9, fill=self.BAR)
        return y + 18

    def craft_rows(self, y, rows, empty):
        """rows: [(station, text, state, done)]; grouped under each station's name."""
        if not rows:
            self.text(14, y, empty, self.DIM)
            return y + 20
        station = None
        for st, text, state, done in rows:
            if st != station:
                station = st
                self.text(14, y, st, self.AMBER, bold=True, size=8)
                y += 17
            self.text(24, y, text)
            self.text(self.W - 10, y, state, self.GREEN if done else self.DIM, anchor="ne")
            y += 18
        return y + 4

    def render(self):
        while FLASHES:
            kind = flash_kind(FLASHES.popleft())
            if kind and self.cfg["flash_window"]:
                self.flash(kind)
        self.draw()
        self.root.after(1000, self.render)

    def test_flash(self):
        """Play each flash once, red -> yellow -> green, with the setting on or off."""
        for job in self.test_jobs:
            self.root.after_cancel(job)
        self.stop_flash()
        self.flash("hp", 2.5)
        self.test_jobs = [self.root.after(2700, lambda: self.flash("stamina", 4.0)),
                          self.root.after(6900, lambda: self.flash("done", self.FLASH["done"][2]))]

    def flash(self, kind, test_length=None):
        """Fade a coloured, see-through layer over the window. A running flash only gives way to one as urgent.
        test_length: a Test flash run, which lasts that long and ignores the setting and the HP state."""
        import tkinter as tk
        order = list(self.FLASH)
        if self.flashing and order.index(self.flashing[0]) < order.index(kind):
            return
        if not self.flash_win:  # Tk can't draw see-through shapes, so the layer is its own window with -alpha
            win = self.flash_win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.attributes("-topmost", True, "-alpha", 0)
            cv = self.flash_cv = tk.Canvas(win, highlightthickness=0)
            cv.pack(fill="both", expand=True)
            cv.create_text(0, 0, text="✔", fill="white", tags="tick")
            cv.bind("<Button-1>", lambda e: self.stop_flash())  # click to dismiss
        running = self.flashing
        test = test_length is not None
        self.flashing = (kind, time.time(), test_length if test else self.FLASH[kind][2], test)
        self.flash_cv.config(bg=self.FLASH[kind][0])
        self.flash_cv.itemconfig("tick", state="normal" if kind == "done" else "hidden")
        if not running:
            self.flash_win.deiconify()
            self.flash_step()

    def flash_step(self):
        if not self.flashing:
            return
        kind, t0, length, test = self.flashing
        period = self.FLASH[kind][1]
        t = time.time() - t0
        if length is None:  # HP: keep going while in danger
            with self.lock:
                over = not (self.watcher and self.watcher.in_danger())
        else:
            over = t >= length
        if over or not (test or self.cfg["flash_window"]):
            return self.stop_flash()
        if period:  # pulse: fade in and out, at most half covering so the window stays readable
            a = 0.5 * (1 - math.cos(2 * math.pi * t / period)) / 2
        else:  # done: fade in quickly, hold, fade out
            a = 0.9 * max(0, min(1, t / 0.35, (length - t) / 1.0))
        r, w, h = self.root, self.root.winfo_width(), self.root.winfo_height()
        self.flash_win.geometry(f"{w}x{h}+{r.winfo_rootx()}+{r.winfo_rooty()}")  # follows a dragged window
        self.flash_win.attributes("-alpha", a)
        self.flash_win.lift()
        self.flash_cv.coords("tick", w / 2, h / 2)
        self.flash_cv.itemconfig("tick", font=("Segoe UI Symbol", max(24, min(w, h) // 3), "bold"))
        self.root.after(30, self.flash_step)

    def stop_flash(self):
        self.flashing = None
        if self.flash_win:
            self.flash_win.withdraw()

    def draw(self):
        c, W = self.c, self.W
        c.delete("all")
        self.text(10, 6, "BitCraft Alerts", self.DIM, bold=True)
        self.button(W - 8, "✕", self.DIM, self.quit)
        self.button(W - 28, "▲ on top" if self.topmost.get() else "△ on top",
                    self.AMBER if self.topmost.get() else self.DIM, self.toggle_topmost)
        self.button(W - 96, "⚙", self.DIM, self.open_settings)
        y, show = 30, self.cfg
        if self.status:
            item = c.create_text(10, y, text=self.status, anchor="nw", width=W - 20, font=("Segoe UI", 9),
                                 fill=self.RED if self.status.startswith("Error") else self.DIM)
            y = c.bbox(item)[3] + 8
        if self.watcher:
            with self.lock:
                now, w = time.time(), self.watcher
                w.cfg = self.cfg
                stopped = w.check_idle(now)
                rows = [(name, w.level(pid, "hp"), w.activity(pid), w.is_working(pid, now), w.job(pid), w.level(pid, "food"),
                         w.active_buffs(pid, now), *w.summary(pid, now)) for pid, name in w.players.items()]
            for msg in stopped:
                notify(msg)
            for name, hp, act, working, job, food, buffs, stamina, crafts, passive in rows:
                self.text(10, y, name, bold=True, size=10)
                y += 22
                for label, lv, on in (("HP", hp, show["show_hp"]), ("Stamina", stamina, True), ("Food", food, show["show_food"])):
                    if not on:
                        continue
                    if lv:
                        pct = 100 * lv[0] / lv[1]
                        color = self.RED if pct <= 25 else self.AMBER if pct <= 50 else self.GREEN
                        self.bar(y, pct / 100, f"{label} {lv[0]:.0f} / {lv[1]:.0f}  ({pct:.0f}%)", color)
                    else:
                        self.text(10, y, f"{label}: waiting for data...", self.DIM)
                    y += 20
                y += 4
                if show["show_job"]:
                    if working:
                        what = f" — {job[0]}" if job else ""
                        self.text(10, y, f"Now: {act[0]}{what}", self.GREEN, bold=True)
                        if job and job[2]:
                            self.text(W - 10, y, job[2], self.DIM, anchor="ne")
                    else:
                        since = f" (last: {act[0]}, {fmt_secs(max(0, now - act[1]))} ago)" if act else ""
                        self.text(10, y, f"Idle{since}", self.AMBER)
                    y += 20
                    if working and job and job[1] is not None:
                        self.bar(y, job[1] / 100, f"{job[1]:.0f}%", self.GREEN)
                        y += 20
                    y += 2
                if show["show_buffs"] and buffs:
                    y = self.section(y, "Modifiers")
                    for bname, left, good in buffs:
                        self.text(14, y, bname, self.GREEN if good else self.RED)  # buff / debuff
                        self.text(W - 10, y, fmt_secs(left), self.DIM, anchor="ne")
                        y += 18
                    y += 4
                if show["show_crafts"]:
                    y = self.section(y, "Station crafts")
                    rows = [(st, f"{label} x{count}", "✓ done" if pct >= 100 else f"{pct:.0f}%", pct >= 100)
                            for st, label, count, pct in crafts]
                    y = self.craft_rows(y, rows, "No station crafts")
                if show["show_passive"]:
                    y = self.section(y, "Passive crafts")
                    rows = [(st, f"{label} ({done}/{total})",
                             "✓ done" if done == total else fmt_secs(left) if left is not None else "queued",
                             done == total) for st, label, done, total, left in passive]
                    y = self.craft_rows(y, rows, "No passive crafts")
                y += 8
        if RECENT:
            c.create_line(10, y, W - 10, y, fill=self.BAR)
            y += 6
            for msg in RECENT:
                item = c.create_text(10, y, text=msg, fill=self.DIM, anchor="nw", width=W - 20,
                                     font=("Segoe UI", 8))
                y = c.bbox(item)[3] + 2
        content = y + 6
        c.config(width=W, height=self.fixed_h or content, scrollregion=(0, 0, W, max(content, self.fixed_h or 0)))
        self.root.geometry(f"{W}x{self.fixed_h or content}")


def main():
    Overlay().root.mainloop()


def selftest():
    w = Watcher({7: "Me"}, {**DEFAULTS, "stamina_alerts": [0, 25]}, {"recipes": {100: ("Smelt Ingot", 10, 60.0)}})
    stats = {"entity_id": 7, "values": [100.0, 200.0] + [0.0] * 17 + [80.0]}  # max stamina 200, max food 80
    stam = lambda v: {"entity_id": 7, "stamina": v}
    assert w.apply("r", "character_stats_state", [], [stats], initial=True) == []
    assert w.apply("r", "stamina_state", [], [stam(150.0)]) == []           # 75%
    assert len(w.apply("r", "stamina_state", [stam(150.0)], [stam(40.0)])) == 1  # 20%: crosses 25
    assert w.apply("r", "stamina_state", [stam(40.0)], [stam(48.0)]) == []   # 24%: no repeat
    assert w.apply("r", "stamina_state", [stam(48.0)], [stam(70.0)]) == []   # 35%: re-armed
    assert "<= 25" in w.apply("r", "stamina_state", [stam(70.0)], [stam(30.0)])[0]
    assert "<= 0" in w.apply("r", "stamina_state", [stam(30.0)], [stam(0.0)])[0]

    craft = lambda p: {"entity_id": 1, "owner_entity_id": 7, "building_entity_id": 6, "recipe_id": 100,
                       "craft_count": 2, "progress": p}
    assert w.apply("r", "progressive_action_state", [], [craft(0)], initial=True) == []
    assert w.apply("r", "progressive_action_state", [craft(0)], [craft(10)]) == []
    assert w.apply("r", "progressive_action_state", [craft(10)], [craft(20)]) == ["Me: craft finished: Smelt Ingot x2"]

    pc = lambda e, s: {"entity_id": e, "owner_entity_id": 7, "building_entity_id": 5, "recipe_id": 100, "status": [s, {}]}
    w.apply("r", "passive_craft_state", [], [pc(1, 1), pc(2, 0)], initial=True)
    assert w.apply("r", "passive_craft_state", [pc(1, 1)], [pc(1, 2)]) == []  # one of two done
    assert w.apply("r", "passive_craft_state", [pc(2, 0)], [pc(2, 2)]) == ["Me: passive crafts done: 2x Smelt Ingot"]
    # missed while disconnected: the re-subscribe snapshot is compared with what we knew
    w.apply("r", "passive_craft_state", [], [pc(3, 1)], initial=True)
    assert len(w.apply("r", "passive_craft_state", [], [pc(3, 2)], initial=True)) == 1

    # window summary: station craft at 50%, passive batch with one running for 20 s of its 60 s
    w.apply("r", "progressive_action_state", [], [craft(10)], initial=True)
    run = {**pc(4, 1), "timestamp": [1000 * 10**6]}
    w.apply("r", "passive_craft_state", [], [pc(3, 2), run, pc(5, 0)], initial=True)
    stamina, crafts, passive = w.summary(7, now=1020.0)
    assert stamina == (0.0, 200.0)
    assert crafts == [("Station", "Smelt Ingot", 2, 50.0)]                # building row not in yet
    assert passive == [("Station", "Smelt Ingot", 1, 3, 40.0)], passive
    # station names: crafts' buildings get subscribed, then named from building_desc
    assert w.buildings("r") == {5, 6} and w.buildings("elsewhere") == set()
    w.building_names = {77: "Fine Smelter"}
    w.apply("r", "building_state", [], [{"entity_id": 5, "building_description_id": 77}], initial=True)
    assert w.summary(7, now=1020.0)[2] == [("Fine Smelter", "Smelt Ingot", 1, 3, 40.0)]
    assert fmt_secs(40) == "0:40" and fmt_secs(3725) == "1:02:05"

    # activity: two action rows per player, keyed by auto_id; 'none' rows don't count as work
    # food: thresholds come from cfg, which settings can swap live
    food = lambda v: {"entity_id": 7, "satiation": v}
    assert w.apply("r", "satiation_state", [], [food(60.0)]) == []           # 75%, food alerts off
    w.cfg = {**w.cfg, "food_alerts": [80]}
    assert w.check_levels() == ["Me: food at 75% (alert <= 80%)"]
    assert w.level(7, "food") == (60.0, 80.0)

    # buffs: only timed ones still running, soonest first; unknown ids get a placeholder name
    w.buffs = {1: ("Hot Tea", True), 2: ("Poison", False)}
    buff = lambda i, start, dur: [i, [start], dur, []]
    w.apply("r", "active_buff_state", [], [{"entity_id": 7, "active_buffs": [
        buff(1, 1000, 600), buff(2, 1000, 60), buff(3, 0, 0), buff(4, 100, 50), buff(5, 1000, 300)]}])
    assert w.active_buffs(7, 1030) == [("Poison", 30, False), ("buff 5", 270, True), ("Hot Tea", 570, True)]

    # alert history keeps the newest N; shrinking drops the oldest, 0 keeps none
    set_history(5)
    for i in range(7):
        RECENT.appendleft(f"alert {i}")
    set_history(3)
    assert list(RECENT) == ["alert 6", "alert 5", "alert 4"]
    set_history(0)
    RECENT.appendleft("x")
    assert not RECENT
    set_history(5)

    # config written by the settings window reads back the same
    global CONFIG
    saved, CONFIG = CONFIG, Path(os.environ.get("TEMP", ".")) / "bitcraft_alerts_selftest.toml"
    cfg = {**DEFAULTS, "players": ["Cat", "Ünïcode"], "food_alerts": [10, 20], "show_buffs": False, "history_lines": 12}
    save_config(cfg)
    assert load_config() == cfg
    CONFIG.unlink()
    CONFIG = saved

    w = Watcher({7: "Me"}, {**DEFAULTS, "idle_alert_seconds": 10}, None, ["none", "attack", "repairBuilding"])
    act = lambda aid, t, start: {"auto_id": aid, "entity_id": 7, "action_type": [t, {}], "target": [1, {}],
                                 "start_time": start * 1000, "duration": 2000}
    w.apply("r", "player_action_state", [], [act(1, 0, 500), act(2, 2, 100)], initial=True)
    assert w.activity(7) == ("Repair building", 102.0)
    assert w.check_idle(105) == [] and w.is_working(7, 105)            # working, no alert
    w.apply("r", "player_action_state", [act(2, 2, 100)], [act(2, 2, 110)])  # next swing
    assert w.check_idle(115) == []
    assert w.check_idle(130) == ["Me: stopped working (Repair building)"]  # 18 s since it ended
    assert w.check_idle(131) == []                                      # only once

    # job progress: the action's target decides which table holds the progress
    w = Watcher({7: "Me"}, DEFAULTS, {"resources": {21: ("Oak Tree", 1000)}, "constructions": {9: ("Workbench", 50)},
                                      "terraform": {25: 1380}}, ["none", "extract", "build", "terraform"])
    aim = lambda t, kind: {"auto_id": 1, "entity_id": 7, "action_type": [kind, {}], "target": [0, t],
                           "recipe_id": [0, 25], "start_time": 100_000, "duration": 2000}
    w.apply("r", "player_action_state", [], [aim(500, 1)], initial=True)
    assert w.targets("r") == {500} and w.targets("other") == set()
    tree, hp = {"entity_id": 500, "resource_id": 21}, lambda h: {"entity_id": 500, "health": h}
    w.apply("r", "resource_state", [], [tree], initial=True)
    assert w.job(7) == ("Oak Tree", 0, None)                           # no health row yet = untouched
    w.apply("r", "resource_health_state", [], [hp(250)])
    assert w.job(7) == ("Oak Tree", 75.0, None)
    assert w.apply("r", "resource_health_state", [hp(250)], [hp(0)]) == ["Me: Oak Tree used up"]
    assert w.apply("r", "resource_state", [tree], []) == []               # same job, alerted once

    w.apply("r", "player_action_state", [], [aim(600, 2)], initial=True)
    site = lambda p: {"entity_id": 600, "construction_recipe_id": 9, "progress": p}
    w.apply("r", "project_site_state", [], [site(20)], initial=True)
    assert w.job(7) == ("Workbench", 40.0, None)
    assert w.apply("r", "project_site_state", [site(20)], []) == ["Me: Workbench built"]  # site removed

    w.apply("r", "player_action_state", [], [aim(700, 3)], initial=True)
    tf = lambda final, nxt: {"entity_id": 700, "final_height_target": final, "next_height_target": nxt, "progress": 690}
    w.apply("r", "terraform_progress_state", [], [tf(25, 28)], initial=True)
    assert w.job(7) == ("to height 25", 50.0, "4 steps left")
    assert w.apply("r", "terraform_progress_state", [tf(25, 28)], [tf(NO_TERRAFORM, NO_TERRAFORM)]) \
        == ["Me: terraforming finished"]
    w.finished.clear()  # replay the live trace: last step 50->50 at 1372, then 50/49 at 0
    last = {"entity_id": 700, "final_height_target": 50, "next_height_target": 50, "progress": 1372}
    w.apply("r", "terraform_progress_state", [], [last], initial=True)
    later = {**last, "progress": 1392}
    assert w.apply("r", "terraform_progress_state", [last], [later]) == []
    assert w.apply("r", "terraform_progress_state", [later], [{**last, "next_height_target": 49, "progress": 0}]) \
        == ["Me: terraforming finished"]
    w.finished.clear()
    # switching targets re-subscribes: the old target's rows vanish in a snapshot, which is not "finished"
    w.apply("r", "resource_state", [], [{"entity_id": 800, "resource_id": 21}], initial=True)
    assert w.apply("r", "resource_state", [], [], initial=True) == []
    # two characters: the relay sends one block per query, so one snapshot names a table twice
    block = lambda eid: {"table_name": "stamina_state", "updates": [{"deletes": [], "inserts": [json.dumps({"entity_id": eid})]}]}
    assert table_updates({}, [block(1), block(2)]) == [("stamina_state", [], [{"entity_id": 1}, {"entity_id": 2}])]
    names = {0: {5: "Hide"}, 1: {9: "Crate"}}
    assert recipe_label("Package {1} into {0}", [[9, 1, [1]]], [[5, 4, [0]]], names) == "Package Hide into Crate"
    # two players: every alert carries the name of the player it is about
    w = Watcher({1: "Cat", 2: "Nise"}, {**DEFAULTS, "hp_loss_alert": 30})
    w.apply("r", "character_stats_state", [], [{"entity_id": p, "values": [200.0, 100.0] + [0.0] * 18}
                                               for p in (1, 2)], initial=True)
    hp = lambda p, v: {"entity_id": p, "health": v}
    w.apply("r", "health_state", [], [hp(1, 200.0), hp(2, 200.0)], initial=True)
    assert w.apply("r", "health_state", [hp(2, 200.0)], [hp(2, 150.0)]) == []    # lost 25%
    assert w.apply("r", "health_state", [hp(2, 150.0)], [hp(2, 120.0)]) == ["Nise: IN DANGER! lost 40% HP (120 / 200 left)"]
    assert w.apply("r", "health_state", [hp(2, 120.0)], [hp(2, 110.0)]) == []    # no repeat while still low
    assert w.in_danger()                                                          # red flash keeps pulsing
    w.apply("r", "health_state", [hp(2, 110.0)], [hp(2, 145.0)])                  # 72.5%: not above 70 + REARM yet
    assert w.in_danger()
    w.apply("r", "health_state", [hp(2, 145.0)], [hp(2, 160.0)])                  # 80%: recovered
    assert not w.in_danger()
    assert w.apply("r", "stamina_state", [], [{"entity_id": 1, "stamina": 20.0}]) == ["Cat: stamina at 20% (alert <= 25%)"]
    # job done after Nise's action already ended still names Nise, not the first player
    w.apply("r", "player_action_state", [], [{"auto_id": 9, "entity_id": 2, "action_type": [0, {}], "target": [0, 900],
                                              "start_time": 0, "duration": 0}])
    w.apply("r", "player_action_state", [{"auto_id": 9}], [])
    w.apply("r", "resource_state", [], [{"entity_id": 900, "resource_id": 1}])
    assert w.apply("r", "resource_state", [{"entity_id": 900, "resource_id": 1}], []) == ["Nise: resource used up"]
    # window flashes: the alert texts asserted above, each mapped to its flash
    for msg, kind in [("Nise: IN DANGER! lost 40% HP (120 / 200 left)", "hp"), ("Cat: stamina at 20% (alert <= 25%)", "stamina"),
                      ("Me: craft finished: Smelt Ingot x2", "done"), ("Me: passive crafts done: 2x Smelt Ingot", "done"),
                      ("Me: Workbench built", "done"), ("Nise: resource used up", "done"),
                      ("Me: terraforming finished", "done"), ("Me: food at 75% (alert <= 80%)", None),
                      ("Me: stopped working (Extract)", None)]:
        assert flash_kind(msg) == kind, msg
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
