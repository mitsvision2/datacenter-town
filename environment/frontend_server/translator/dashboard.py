"""
Web dashboard for controlling a simulation and watching its agents.

Talks to reverie.py through files in temp_storage/dashboard/ (see
reverie/backend_server/dashboard_bridge.py). Paths are relative to
environment/frontend_server, like the rest of translator/views.py.
"""
import bisect
import collections
import datetime
import functools
import glob
import importlib.util
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid

from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST
from urllib.parse import urlparse

from translator.views import _pid_alive as _alive
from translator.social_network import network_summary, broadcast_summary
from translator.activity_timeline import activity_timeline


def dashboard_post(view):
  """POST only, and only from the dashboard's own pages. CSRF middleware is off project-wide (the upstream
  frontend posts without tokens), so a cross-site page could otherwise start, stop or whisper to a run."""
  @functools.wraps(view)
  def wrapped(request, *args, **kwargs):
    origin = request.headers.get("Origin")
    if origin and urlparse(origin).netloc != request.get_host():
      return JsonResponse({"error": "Cross-site request refused."}, status=403)
    return view(request, *args, **kwargs)
  return require_POST(wrapped)

log = logging.getLogger("frontend.dashboard")

DASH_DIR = "temp_storage/dashboard"
STATE_FILE = f"{DASH_DIR}/state.json"
CMD_FILE = f"{DASH_DIR}/commands.jsonl"
RESULT_FILE = f"{DASH_DIR}/results.jsonl"
LAUNCH_FILE = f"{DASH_DIR}/launch.json"
BACKEND_DIR = "../../reverie/backend_server"
BACKEND_LOG = f"{BACKEND_DIR}/logs/datacenter-town.log"
USAGE_FILE = f"{BACKEND_DIR}/logs/api_usage.jsonl"

SETTINGS_FILE = f"{DASH_DIR}/settings.json"

# Prices and the cost formula live in the backend's llm/usage.py, shared with
# the simulation's spending cap. That file imports nothing from the backend,
# so it's loaded straight from its path.
_spec = importlib.util.spec_from_file_location(
  "llm_usage", f"{BACKEND_DIR}/llm/usage.py")
_llm_usage = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_llm_usage)
PRICES = _llm_usage.PRICES
# Same for the whisper plan, which this module and the simulation both write.
_spec = importlib.util.spec_from_file_location(
  "whisper_plan", f"{BACKEND_DIR}/whisper_plan.py")
whisper_plan = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(whisper_plan)
WHISPER_MAX_CHARS = whisper_plan.MAX_CHARS
HISTORY_GLOB = "static_dirs/assets/the_ville/agent_history_init_*.csv"
SIM_NAME = re.compile(r"^[\w-]+$")
# Fields the roster needs every second; the rest is sent for the open agent.
ROSTER_FIELDS = ("name", "first_name", "act_description", "act_pronunciatio",
                 "act_address", "act_start_time", "path_left", "chatting_with",
                 "curr_tile", "currently", "living_area")


def _read_json(path, default=None):
  try:
    with open(path) as f:
      return json.load(f)
  except (OSError, ValueError):
    return default


def _tail_lines(path, n, max_bytes=256 * 1024):
  try:
    with open(path, "rb") as f:
      f.seek(0, os.SEEK_END)
      f.seek(max(0, f.tell() - max_bytes))
      lines = f.read().decode("utf-8", "replace").splitlines()
  except OSError:
    return []
  return lines[-n:]


def _tail_jsonl(path, n, max_bytes=256 * 1024):
  out = []
  for line in _tail_lines(path, n, max_bytes):
    try:
      out.append(json.loads(line))
    except ValueError:
      pass  # first line of the window can be cut in half
  return out


def _sims():
  sims = []
  for meta_path in glob.glob("storage/*/reverie/meta.json"):
    meta = _read_json(meta_path, {})
    name = meta_path.split("/")[1]
    sims.append({"name": name, "step": meta.get("step", 0),
                 "curr_time": meta.get("curr_time", ""),
                 "fork": meta.get("fork_sim_code"),
                 "maze": meta.get("maze_name"),
                 "agents": meta.get("persona_names", []),
                 "mtime": os.path.getmtime(meta_path)})
  return sorted(sims, key=lambda s: -s["mtime"])


def _run_start(sim):
  """The step a run began at. A new run copies everything from the run it
  continues, so anything logged before this step was inherited. Runs are
  never continued in place, so the parent's saved step is where this began."""
  meta = _read_json(f"storage/{sim}/reverie/meta.json", {})
  fork = meta.get("fork_sim_code")
  if not fork or fork == sim:
    return 0
  return _read_json(f"storage/{fork}/reverie/meta.json", {}).get("step", 0)


# Whole-run logs, parsed once per change and kept for the next poll.
_jsonl_cache = collections.OrderedDict()
JSONL_CACHED = 32


def _read_jsonl(path):
  try:
    st = os.stat(path)
    key = (st.st_mtime, st.st_size)
    hit = _jsonl_cache.get(path)
    if not hit or hit[0] != key:
      rows = []
      with open(path, encoding="utf-8") as f:
        for line in f:
          try:
            rows.append(json.loads(line))
          except ValueError:
            pass  # a line still being written
      hit = _jsonl_cache[path] = (key, rows)
  except OSError:
    return []
  _jsonl_cache.move_to_end(path)
  while len(_jsonl_cache) > JSONL_CACHED:
    _jsonl_cache.popitem(last=False)
  return hit[1]


def _run_log(sim, name, n, start):
  """The last n rows of a run's log, or every row when n is None."""
  path = f"storage/{sim}/experiment/{name}"
  rows = _read_jsonl(path) if n is None else _tail_jsonl(path, n, max_bytes=2 << 20)
  # Copies: whole-log rows are shared with the cache and with other requests.
  return [{**r, "inherited": (r.get("step") or 0) < start} for r in rows]


def _opinions(rows):
  """Stance readings without evidence ids or selection cosines; the graph only
  needs the numbers."""
  return [{k: v for k, v in r.items() if k not in ("evidence", "selection")}
          for r in rows]


EVIDENCE_SHOWN = 5
# nodes.json can be large: cached per path by mtime, in an LRU so a live and a saved run don't evict each other.
_nodes_cache = collections.OrderedDict()
NODES_CACHED = 32


def _saved_nodes(sim, name):
  path = f"storage/{sim}/personas/{name}/bootstrap_memory/associative_memory/nodes.json"
  # A run copied without an agent's memory may have a rebuilt copy beside it, in
  # experiment/ (kept out of personas/, which a fork reads).
  if not os.path.exists(path):
    path = f"storage/{sim}/experiment/memory.REBUILT/{name}.json"
  try:
    mtime = os.path.getmtime(path)
  except OSError:
    return {}
  hit = _nodes_cache.get(path)
  if not hit or hit[0] != mtime:
    nodes = _read_json(path)
    if not isinstance(nodes, dict):
      return {}  # caught mid-save; don't cache, read again next poll
    hit = _nodes_cache[path] = (mtime, nodes)
  _nodes_cache.move_to_end(path)
  while len(_nodes_cache) > NODES_CACHED:
    _nodes_cache.popitem(last=False)
  return hit[1]


def _stance_evidence(sim, name, rows):
  """Memories behind the agent's latest rated reading. Ids newer than the last
  save don't resolve yet and are skipped."""
  latest = next((r for r in reversed(rows)
                 if r.get("name") == name and r.get("score") is not None), None)
  if not latest or not latest.get("evidence"):
    return []
  nodes = _saved_nodes(sim, name)
  out = []
  for node_id in latest["evidence"]:
    n = nodes.get(node_id)
    if n:
      out.append({"id": node_id, "type": n.get("type"),
                  "description": n.get("description"), "created": n.get("created")})
    if len(out) == EVIDENCE_SHOWN:
      break
  return out


def _whispers(sim):
  path = whisper_plan.path_for(f"storage/{sim}")
  return whisper_plan.summarize(whisper_plan.read(path))


def _mentions(sim, start):
  """Where whispers came up in conversation, and which conversations were checked."""
  return _run_log(sim, "whisper_mentions.jsonl", None, start)


def _broadcast_diffusion(sim, names, step, whisper_id):
  return broadcast_summary(sim, names, step, whisper_id)


def _view_history(sim, persona):
  """Each distinct "currently" an agent has had, from the periodic snapshots,
  to show how their view changed over the run."""
  out = []
  for r in _read_jsonl(f"storage/{sim}/experiment/agent_snapshots.jsonl"):
    if r.get("name") == persona and r.get("currently") and (
        not out or out[-1]["currently"] != r["currently"]):
      out.append({"step": r.get("step"), "time": r.get("time"),
                  "currently": r["currently"]})
  return out


def _schedule_index(schedule, curr_time):
  # Same rule as Scratch.get_f_daily_schedule_index.
  m = re.search(r"(\d{2}):(\d{2}):\d{2}$", curr_time or "")
  if not m or not schedule:
    return None
  elapsed, total = int(m.group(1)) * 60 + int(m.group(2)), 0
  for i, (_, duration) in enumerate(schedule):
    total += duration
    if total > elapsed:
      return i
  return len(schedule) - 1


# Same rule as reverie/backend_server/dashboard_bridge.py:_is_reflection, which
# does this for the live run off ConceptNode objects. This module cannot import
# that one (it reaches utils.py and the API keys), the way _run_env and
# DEFAULT_SETTINGS are also duplicated. check_memory_categories.py runs one
# fixture table through both and fails if they disagree.
#
# Nothing marks a reflection at write time, and depth does not separate it: an
# insight whose evidence is all events has depth 1, exactly like a daily plan
# or a whisper. The evidence is what differs. Insight evidence comes from
# new_retrieve, which draws only on events and thoughts and so never cites a
# chat, while the two thoughts written after a conversation cite exactly the
# last chat. So: evidence that resolves, with no chat in it.
def _is_reflection(node, by_id):
  filling = node.get("filling")
  if node.get("type") != "thought" or not isinstance(filling, list):
    return False
  kinds = {by_id[i].get("type") for i in filling if i in by_id}
  return bool(kinds) and "chat" not in kinds


# Reflections are cut by episode rather than by row: every insight a reflection
# writes shares one timestamp, so a row limit would show the tail of an episode
# as if that were the whole of it.
REFLECTION_EPISODES = 5


def _episodes(nodes):
  """The distinct timestamps in a list of insight nodes, newest first."""
  seen = []
  for n in nodes:
    if n.get("created") not in seen:
      seen.append(n.get("created"))
  return seen


def _saved_agent(sim, name):
  """A saved agent in the same shape the live state uses."""
  mem = f"storage/{sim}/personas/{name}/bootstrap_memory"
  # A run copied without scratch.json may have a rebuilt copy beside it, in
  # experiment/ (kept out of personas/, which a fork reads).
  s = _read_json(f"{mem}/scratch.json") or (
    _read_json(f"storage/{sim}/experiment/profiles.REBUILT.json", {}) or {}).get(name, {})
  by_id = _saved_nodes(sim, name)
  nodes = sorted(by_id.values(), key=lambda n: -n.get("node_count", 0))
  def row(x, kind=None):
    return {"type": x["type"], "created": x.get("created"),
            "description": x.get("description"), "poignancy": x.get("poignancy"),
            **({"lines": x["filling"]} if kind == "chat" and isinstance(x.get("filling"), list) else {})}
  def pick(kind, n):
    return [row(x, kind) for x in nodes if x.get("type") == kind][:n]
  insights = [x for x in nodes if _is_reflection(x, by_id)]
  thoughts = [x for x in nodes
              if x.get("type") == "thought" and not _is_reflection(x, by_id)]
  shown = _episodes(insights)[:REFLECTION_EPISODES]
  counts = {k: sum(1 for x in nodes if x.get("type") == k) for k in ("event", "chat")}
  counts["thought"] = len(thoughts)
  counts["reflection"] = len(_episodes(insights))
  schedule = s.get("f_daily_schedule") or []
  return {
    "name": s.get("name", name), "first_name": s.get("first_name"), "age": s.get("age"),
    "innate": s.get("innate"), "learned": s.get("learned"), "lifestyle": s.get("lifestyle"),
    "living_area": s.get("living_area"), "currently": s.get("currently"),
    "values": s.get("values"), "stake": s.get("stake"),
    "persuadability": s.get("persuadability"),
    "daily_plan_req": s.get("daily_plan_req"), "daily_req": s.get("daily_req"),
    "act_description": s.get("act_description"), "act_pronunciatio": s.get("act_pronunciatio"),
    "act_address": s.get("act_address"), "act_start_time": s.get("act_start_time"),
    "act_duration": s.get("act_duration"), "chatting_with": s.get("chatting_with"),
    "chat": s.get("chat"), "curr_tile": s.get("curr_tile"),
    "path_left": len(s.get("planned_path") or []),
    "schedule": schedule, "schedule_idx": _schedule_index(schedule, s.get("curr_time")),
    "reflect_trigger": [s.get("importance_trigger_curr"), s.get("importance_trigger_max")],
    "memory_counts": counts, "events": pick("event", 15),
    "thoughts": [row(x) for x in thoughts][:15], "chats": pick("chat", 6),
    "reflections": [row(x) for x in insights if x.get("created") in shown],
    "llm": [],
  }


def dashboard_run(request, sim):
  """Read-only view of a saved run, in the same shape as dashboard_state."""
  meta = _read_json(f"storage/{sim}/reverie/meta.json") if SIM_NAME.match(sim) else None
  if not meta:
    return JsonResponse({"error": f"No saved run named {sim}."}, status=404)
  names = meta.get("persona_names", [])
  agent = request.GET.get("agent")
  agents = {n: _saved_agent(sim, n) for n in names}
  start = _run_start(sim)
  manifest = _read_json(f"storage/{sim}/experiment/run_manifest.json", {})
  view = {
    "sim_code": sim, "fork_sim_code": meta.get("fork_sim_code"),
    "step": meta.get("step", 0), "curr_time": meta.get("curr_time"),
    "sec_per_step": meta.get("sec_per_step", 10), "start_step": start,
    "created_at": manifest.get("created_at"), "chat_model": manifest.get("chat_model"),
    # Runs from before staging existed have no run_env; they were production.
    "run_env": manifest.get("run_env") or "production",
    "persona_order": names,
    "roster": [{k: agents[n].get(k) for k in ROSTER_FIELDS} for n in names],
    "agent": agents.get(agent),
  }
  opinions = _run_log(sim, "opinions.jsonl", None, start)
  if view["agent"]:
    view["agent"]["history"] = _view_history(sim, agent)
    view["agent"]["evidence"] = _stance_evidence(sim, agent, opinions)
  whispers = _whispers(sim)
  whisper_id = request.GET.get("whisper")
  if not whisper_id or not any(w.get("id") == whisper_id and w.get("received") for w in whispers):
    whisper_id = next((w.get("id") for w in reversed(whispers) if w.get("received")), None)
  return JsonResponse({
    "sim": view,
    "conversations": _run_log(sim, "conversations.jsonl", None, start),
    "events": _run_log(sim, "events.jsonl", None, start),
    "opinions": _opinions(opinions),
    "whispers": whispers,
    "mentions": _mentions(sim, start),
    "network": network_summary(sim, names, view["step"]),
    "broadcast_diffusion": _broadcast_diffusion(sim, names, view["step"], whisper_id),
    "results": [r for r in _tail_jsonl(RESULT_FILE, 400) if r.get("sim") == sim][-60:],
  })


def _movement_near(sim, step, name):
  """The movement file at <step>, or the nearest earlier one that has <name>;
  steps can be missing on disk. Returns (step, movement) or (None, None)."""
  for s in range(step, max(-1, step - 60), -1):
    move = _read_json(f"storage/{sim}/movement/{s}.json")
    if (move or {}).get("persona", {}).get(name):
      return s, move
  return None, None


def dashboard_activity(request, sim):
  """What one agent was doing at a step, from that step's movement file."""
  name = request.GET.get("name", "")
  try:
    step = int(request.GET.get("step", ""))
  except ValueError:
    step = -1
  if SIM_NAME.match(sim) and step >= 0:
    s, move = _movement_near(sim, step, name)
    if move:
      p = move["persona"][name]
      desc, _, addr = (p.get("description") or "").partition(" @ ")
      others = {c[0] for c in p.get("chat") or [] if c and c[0] != name}
      return JsonResponse({"step": s, "description": desc, "address": addr,
                           "pronunciatio": p.get("pronunciatio"),
                           "chatting_with": min(others) if others else None})
  return JsonResponse({}, status=404)


DAY_MIN_STAY = 30  # steps; shorter stays are walks between places
DAY_SETTLE = 30    # snapshot a little after arrival, once everyone has walked in
DAY_LOOKBACK = 12  # steps searched back for the last move, to know which way someone faces


def _poses(sim, step, move):
  """Each person in a movement file as [x, y, emoji, facing, walking]. Facing comes from the
  last step they moved (d, l, r, u); two people talking face each other."""
  people = {n: p for n, p in move["persona"].items() if p and p.get("movement")}
  earlier = [_read_json(f"storage/{sim}/movement/{s}.json") or {} for s in range(step - 1, max(-1, step - 1 - DAY_LOOKBACK), -1)]
  def facing(dx, dy):
    return ("r" if dx > 0 else "l") if abs(dx) >= abs(dy) else ("d" if dy > 0 else "u")
  out = {}
  for n, p in people.items():
    x, y = p["movement"]
    face, walking = "d", False
    for k, m in enumerate(earlier):
      prev = (m.get("persona", {}).get(n) or {}).get("movement")
      if prev and list(prev) != [x, y]:
        face, walking = facing(x - prev[0], y - prev[1]), k == 0
        break
    partner = next((c[0] for c in p.get("chat") or [] if c and c[0] != n and c[0] in people), None)
    if partner and not walking:
      px, py = people[partner]["movement"]
      if (px, py) != (x, y):
        face = facing(px - x, py - y)
    # The probe's own asleep flag, written by reverie.py; runs without it fall back to a guess from the activity.
    asleep = p["asleep"] if isinstance(p.get("asleep"), bool) else "sleep" in (p.get("description") or "").lower()
    out[n] = [x, y, p.get("pronunciatio"), face, walking and not asleep]
  return out


# A finished stay's snapshot never changes, so it is kept; only the stay still going (its end
# keeps moving) is worked out again. Keyed by everything that picks the snapshot.
_day_cache = collections.OrderedDict()
DAY_CACHED = 5000


def agent_day(sim, name):
  """One agent's run as a strip of stays, each with where everyone stood a little after it
  began, or at the start of a conversation they had there, for the map's Day view."""
  stays = [x for x in activity_timeline(sim)["agents"].get(name, []) if x[1] - x[0] >= DAY_MIN_STAY]
  talks = [c for c in _run_log(sim, "conversations.jsonl", None, 0) if name in (c.get("speakers") or [])]
  out = []
  for start, end, place, action in stays:
    convo = next((c for c in talks if start <= (c.get("step") or -1) <= end), None)
    key = (sim, name, start, end, place, action, convo and convo["step"])
    if key not in _day_cache:
      step, move = _movement_near(sim, convo["step"] if convo else min(end, start + DAY_SETTLE), name)
      _day_cache[key] = move and {"from": start, "to": end, "place": place, "action": action, "step": step,
        "time": move.get("meta", {}).get("curr_time"), "people": _poses(sim, step, move),
        **({"convo": {"step": convo["step"], "speakers": convo.get("speakers")}} if convo else {})}
    _day_cache.move_to_end(key)
    if _day_cache[key]:
      out.append(_day_cache[key])
  while len(_day_cache) > DAY_CACHED:
    _day_cache.popitem(last=False)
  return {"agent": name, "stays": out}


def dashboard_day(request, sim):
  """One agent's day, stay by stay, for the map's Day view."""
  name = request.GET.get("agent", "")
  meta = _read_json(f"storage/{sim}/reverie/meta.json") if SIM_NAME.match(sim) else None
  if not meta or name not in meta.get("persona_names", []):
    return JsonResponse({"error": "No such run or agent."}, status=404)
  return JsonResponse(agent_day(sim, name))


def agent_memory(sim, name):
  """Every memory one agent has, as of its last save, plus the memories each
  of its stance readings was based on. Reflections are told apart from other
  thoughts by what they cite (see _is_reflection)."""
  by_id = _saved_nodes(sim, name)
  nodes = []
  for node_id, n in by_id.items():
    kind = "reflection" if _is_reflection(n, by_id) else n.get("type")
    # A chat's filling is its lines; anything else's is the ids it was drawn from.
    filling = n.get("filling") or []
    nodes.append({"id": node_id, "kind": kind, "created": n.get("created"),
                  "description": n.get("description"), "poignancy": n.get("poignancy"),
                  "count": n.get("node_count", 0),
                  "filling": [f for f in filling if isinstance(f, str) and f in by_id],
                  **({"lines": filling} if n.get("type") == "chat" else {})})
  nodes.sort(key=lambda n: -n["count"])  # newest first: node_count grows as memories are added
  # The whole file, not a tail: any reading on the stance chart can be clicked.
  readings = []
  try:
    with open(f"storage/{sim}/experiment/opinions.jsonl", encoding="utf-8") as f:
      for line in f:
        if name not in line:
          continue
        try:
          r = json.loads(line)
        except ValueError:
          continue  # a line still being written
        if r.get("name") == name and r.get("evidence"):
          # Each memory's cosine to the stance question, and the agent's own quoted lines'.
          sel = r.get("selection") or {}
          readings.append({"step": r.get("step"), "time": r.get("time"), "score": r.get("score"),
                           "scale": r.get("scale"), "evidence": r["evidence"],
                           "cos": {m["id"]: m.get("cos") for m in sel.get("memories") or [] if m.get("id")},
                           # Each quoted line's cosine and its conversation's time (the line itself isn't logged).
                           "quoted": [{"cos": q.get("cos"), "created": q.get("created")} for q in sel.get("quoted") or []]})
  except OSError:
    pass
  meta = _read_json(f"storage/{sim}/reverie/meta.json", {})
  return {"name": name, "saved_time": meta.get("curr_time"), "nodes": nodes, "readings": readings}


def dashboard_memory(request, sim):
  """One agent's whole memory, for the Memory tab."""
  name = request.GET.get("agent", "")
  # Only an agent of this run: the name becomes part of a file path.
  try:
    agents = os.listdir(f"storage/{sim}/personas") if SIM_NAME.match(sim) else []
  except OSError:
    agents = []
  if name not in agents:
    return JsonResponse({"error": "No such run or agent."}, status=404)
  return JsonResponse(agent_memory(sim, name))


_embed_cache = collections.OrderedDict()  # path -> (mtime, embeddings); a file is ~30 MB
EMBEDS_CACHED = 4
MEANING_MAX = 400  # memories per request; a map larger than this isn't readable anyway


def _embeddings(path, mtime):
  hit = _embed_cache.get(path)
  if not hit or hit[0] != mtime:
    emb = _read_json(path)
    if not isinstance(emb, dict):
      return None
    hit = _embed_cache[path] = (mtime, emb)
  _embed_cache.move_to_end(path)
  while len(_embed_cache) > EMBEDS_CACHED:
    _embed_cache.popitem(last=False)
  return hit[1]


def _embed_key(node):
  # A rebuilt memory (memory.REBUILT) has no embedding_key; the saved embeddings are keyed by
  # the text that was embedded, which for most memories is the description.
  return node.get("embedding_key") or node.get("description")


def dashboard_meaning(request, sim):
  """2-D positions for some of one agent's memories by what they say: the first two
  principal components of just those memories' embeddings. Near means similar wording or
  topic, not that one led to the other. Memories with no saved embedding (a rebuilt
  memory has none) are left out, and the page says how many."""
  import numpy as np  # only this view needs it
  name = request.GET.get("agent", "")
  try:
    agents = os.listdir(f"storage/{sim}/personas") if SIM_NAME.match(sim) else []
  except OSError:
    agents = []
  if name not in agents:
    return JsonResponse({"error": "No such run or agent."}, status=404)
  ids = [i for i in request.GET.get("ids", "").split(",") if i][:MEANING_MAX]
  path = f"storage/{sim}/personas/{name}/bootstrap_memory/associative_memory/embeddings.json"
  try:
    mtime = os.path.getmtime(path)
  except OSError:
    return JsonResponse({"points": {}})
  emb = _embeddings(path, mtime)
  if emb is None:
    return JsonResponse({"points": {}})  # caught mid-save
  by_id = _saved_nodes(sim, name)
  rows = [(i, emb[k]) for i in ids if (k := _embed_key(by_id.get(i) or {})) in emb]
  if len(rows) < 3:
    return JsonResponse({"points": {}})
  x = np.array([v for _, v in rows], dtype=float)
  x -= x.mean(axis=0)
  _, _, vt = np.linalg.svd(x, full_matrices=False)
  xy = x @ vt[:2].T
  return JsonResponse({"points": {i: [round(float(a), 5), round(float(b), 5)] for (i, _), (a, b) in zip(rows, xy)}})


# The knowledge map: every agent's memories in one picture, placed by what they say (seeded UMAP
# of the saved embeddings, so a run always draws the same) and grouped into topics (HDBSCAN on a
# 10-d UMAP, which leaves stray memories out of any topic: topic -1). A memory repeated word for
# word (an agent is idle, the bed is in use) is one point. The first open of a run takes a couple
# of minutes; the answer and the fitted model are then kept in temp_storage/dashboard/knowledge/
# until a memory file changes, so a restart doesn't repeat it.
_knowledge = {}  # sim -> entry: {sig, answer, x, keys, model, args_mtime}
_knowledge_lock = threading.Lock()
KNOWLEDGE_DIR = f"{DASH_DIR}/knowledge"
KNOWLEDGE_VERSION = 5  # bump when a change below would draw a cached map differently
KNOWLEDGE_UMAP = {"n_neighbors": 15, "min_dist": 0.05, "metric": "cosine", "seed": 0, "optimizer": "adam"}
KNOWLEDGE_TOPIC_DIMS = 10
KNOWLEDGE_PCA = 50  # dimensions kept before UMAP: much quicker, and the shape it finds hardly changes
KNOWLEDGE_ABSORB = 10  # a memory left out of every topic joins the nearest one if as close as this percentile of its members
KNOWLEDGE_MIN = 30  # memories needed to draw a map
KNOWLEDGE_TEXT = 400  # characters of each memory sent to the page
KNOWLEDGE_KEPT = 3  # runs held in memory: the open one, a reference run, one more
# Words nearly every memory in this study shares, so they'd name every topic; plus filler.
RUN_WIDE = {"datacenter", "data", "center", "community", "proposal", "proposed", "local", "town",
            "conversing", "idle", "used", "being", "surrounding", "remember", "focusing", "interesting", "getting"}
LLM_SCRIPT = "dashboard_llm.py"
VECTORS_FILE = f"{KNOWLEDGE_DIR}/vectors.json"  # embedded whispers and the stance question
ARGUE_BATCH = 200  # memories labelled per model job, so progress can be shown
ARGUE_MODEL = "gpt-4o-mini"  # dashboard_llm.py's argue job asks this model


def _dashboard_llm(job, items, timeout):
  """Runs a model job in the backend (which holds the key); None if it can't (no key, no network)."""
  try:
    out = subprocess.run([sys.executable, LLM_SCRIPT, job], cwd=BACKEND_DIR, input=json.dumps(items),
                         capture_output=True, text=True, timeout=timeout)
    return json.loads(out.stdout) if out.returncode == 0 else None
  except (OSError, ValueError, subprocess.TimeoutExpired):
    return None


def _write_json(path, data):
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(f"{path}.tmp", "w") as f:
    json.dump(data, f, separators=(",", ":"))
  os.replace(f"{path}.tmp", path)


_vector_tried = {}  # text -> when it last failed; with no key every try fails, so don't retry each request


def _vector(text, job="embed"):
  """One sentence's embedding, kept on disk: whispers and the stance question are embedded once."""
  cache = _read_json(VECTORS_FILE, {}) or {}
  if text in cache:
    return cache[text]
  if time.time() - _vector_tried.get(text, 0) < 60:
    return None
  v = _dashboard_llm(job, [text], timeout=30)
  if not v:
    _vector_tried[text] = time.time()
    return None
  cache[text] = v[0]
  _write_json(VECTORS_FILE, cache)
  return v[0]


def _topic_words(texts_by_topic, names):
  """Fallback topic names: each topic's three most telling words (TF-IDF across topics), leaving
  out names and words most topics share (they'd name every topic, like "datacenter")."""
  from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS, TfidfVectorizer
  stop = list(ENGLISH_STOP_WORDS | {w.lower() for n in names for w in n.split()} | RUN_WIDE)
  tf = TfidfVectorizer(stop_words=stop, max_features=4000, token_pattern=r"(?u)\b[a-zA-Z][a-zA-Z]{3,}\b",
                       max_df=0.25 if len(texts_by_topic) >= 8 else 1.0)
  m = tf.fit_transform([" ".join(t) for t in texts_by_topic])
  words = tf.get_feature_names_out()
  return [", ".join(words[j] for j in row.toarray()[0].argsort()[::-1][:3] if row[0, j] > 0) or "misc" for row in m]


def _absorb(x, labels):
  """Memories HDBSCAN left out of every topic join the topic whose middle they're closest to in meaning, if they're
  as close to it as most of its own members are (BERTopic's embedding strategy); the rest stay out. x is unit-length."""
  import numpy as np
  ids, out = sorted(set(labels) - {-1}), np.where(labels == -1)[0]
  if not ids or not len(out):
    return labels
  cent = np.stack([x[labels == t].mean(axis=0) for t in ids])
  cent /= np.linalg.norm(cent, axis=1, keepdims=True) + 1e-9
  floor = np.array([np.percentile(x[labels == t] @ cent[k], KNOWLEDGE_ABSORB) for k, t in enumerate(ids)])
  sims = x[out] @ cent.T
  best = sims.argmax(axis=1)
  ok = sims[np.arange(len(out)), best] >= floor[best]
  labels = labels.copy()
  labels[out[ok]] = np.array(ids)[best[ok]]
  return labels


def _topic_list(x, xy, labels, pts, names, timeout):
  """Each topic's size, middle on the map, agents, telling words (TF-IDF across the topics) and the memories nearest
  its middle in meaning, named BERTopic's way: words and those memories go to the model; the words stand in without one."""
  import numpy as np
  topics, texts, samples = [], [], []
  for t in sorted(set(labels) - {-1}):
    idx = np.where(labels == t)[0]
    near = idx[np.argsort(-(x[idx] @ x[idx].mean(axis=0)))]
    texts.append([pts[i]["description"] for i in idx])
    samples.append(list(dict.fromkeys(_anon(pts[i]["description"][:200], names) for i in near[:24]))[:12])
    topics.append({"id": int(t), "size": int(len(idx)),
                   "x": round(float(np.median(xy[idx, 0])), 3), "y": round(float(np.median(xy[idx, 1])), 3),
                   "agents": dict(collections.Counter(pts[i]["agent"] for i in idx)),
                   "examples": list(dict.fromkeys(pts[i]["description"][:160] for i in near[:12]))[:3]})  # agents often word a memory alike
  words = _topic_words(texts, names) if topics else []
  got = _dashboard_llm("name_topics", [{"words": w, "memories": m} for w, m in zip(words, samples)], timeout=timeout) if topics else []
  how = "model" if got and len(got) == len(topics) and all(got) else "words"
  for t, w, g in zip(topics, words, got if how == "model" else words):
    t["words"], t["label"] = w, g
  return _tidy_labels(topics), how


# Words every topic here implies (they're all about the town's datacenter), so a name keeps only what sets it apart;
# connectors left dangling once they go; a model's shorthand spelled out.
LABEL_IMPLIED = {"community", "datacenter", "datacenters", "data", "center", "proposal", "proposed", "town", "discussions"}
LABEL_JOINS = {"&", "·", "and", "in", "on", "of", "for", "with", "to", "the", "a"}
LABEL_SPELL = {"enviro": "Environmental"}


def _tidy_labels(topics):
  """Topic names cut to what sets each apart: the implied words out, at most 4 others, none left dangling; a name
  left empty takes its top two words, a name another topic already has takes its next word, else a number. Idempotent."""
  seen = set()
  for t in sorted(topics, key=lambda t: -t.get("size", 0)):  # the bigger topic keeps the plain name
    words = [LABEL_SPELL.get(w.lower(), w) for w in (t.get("label") or "").split()
             if w.lower().strip(",.") not in LABEL_IMPLIED]
    keep, n = [], 0
    for w in words:
      n += w.lower() not in LABEL_JOINS
      if n > 4:
        break
      keep.append(w)
    while keep and keep[0].lower() in LABEL_JOINS:
      keep.pop(0)
    while keep and keep[-1].lower() in LABEL_JOINS:
      keep.pop()
    keep = [w for i, w in enumerate(keep) if not (i and w.lower() in LABEL_JOINS and keep[i - 1].lower() in LABEL_JOINS)]
    spare = [w.strip().title() for w in (t.get("words") or "").split(",") if w.strip() and w.strip().lower() not in LABEL_IMPLIED]
    name = " ".join(keep) or " & ".join(spare[:2]) or t.get("label") or ""
    for w in spare:
      if name.lower() not in seen:
        break
      if w.lower() not in name.lower():
        name = f"{name} · {w}"
    plain, i = name, 2
    while name.lower() in seen:  # no word left to tell them apart
      name, i = f"{plain} {i}", i + 1
    seen.add(name.lower())
    t["label"] = name
  return topics


def _cited_counts(readings, by_agent):
  """(agent, text) -> how many stance readings cited a memory of that agent's with that text."""
  out = collections.Counter()
  for r in readings:
    nodes = by_agent.get(r.get("name")) or {}
    for k in {_embed_key(nodes[i]) for i in r.get("evidence") or [] if i in nodes}:
      out[(r.get("name"), k)] += 1
  return out


def _knowledge_sig(sim, names):
  sig = [KNOWLEDGE_VERSION]
  for name in names:
    for path in (f"storage/{sim}/personas/{name}/bootstrap_memory/associative_memory/embeddings.json",
                 f"storage/{sim}/personas/{name}/bootstrap_memory/associative_memory/nodes.json",
                 f"storage/{sim}/experiment/memory.REBUILT/{name}.json"):
      try:
        sig.append(os.path.getmtime(path))
      except OSError:
        sig.append(None)
  try:
    sig.append(os.path.getmtime(f"storage/{sim}/experiment/opinions.jsonl"))
  except OSError:
    sig.append(None)
  return sig


def _build_knowledge(sim, names):
  import numpy as np
  import umap
  from sklearn.cluster import HDBSCAN
  from sklearn.decomposition import PCA
  from sklearn.pipeline import make_pipeline
  t0 = time.time()
  readings_rows = _read_jsonl(f"storage/{sim}/experiment/opinions.jsonl")
  by_agent = {name: _saved_nodes(sim, name) for name in names}
  cited = _cited_counts(readings_rows, by_agent)
  points, vecs, keys, skipped, coverage = [], [], [], {}, {}
  for name in names:
    path = f"storage/{sim}/personas/{name}/bootstrap_memory/associative_memory/embeddings.json"
    try:
      emb = _embeddings(path, os.path.getmtime(path))
    except OSError:
      emb = None
    by_id = by_agent[name]
    seen, missing, texts = {}, 0, set()
    # What a memory went on to shape: a stance reading cited it, or a thought or reflection was drawn from it.
    fed = {i for n in by_id.values() for i in n.get("filling") or [] if isinstance(i, str)}
    for nid, n in sorted(by_id.items(), key=lambda kv: kv[1].get("created") or ""):
      k = _embed_key(n)
      texts.add(k)
      if not emb or k not in emb:
        missing += 1
        continue
      used = nid in fed or cited[(name, k)] > 0
      if k in seen:
        seen[k]["count"] += 1
        seen[k]["fed"] = seen[k]["fed"] or used
        continue
      kind = "reflection" if _is_reflection(n, by_id) else n.get("type")
      seen[k] = p = {"id": nid, "agent": name, "kind": kind, "created": n.get("created"),
                     "poignancy": n.get("poignancy"), "count": 1, "fed": used, "cited": cited[(name, k)],
                     "stance": None, "qsim": None, "arg": None,
                     "description": (n.get("description") or k)[:KNOWLEDGE_TEXT]}
      points.append(p)
      vecs.append(emb[k])
      keys.append(f"{name}|{k}")
    if missing:
      skipped[name] = missing
    coverage[name] = {"placed": len(seen), "total": len(texts)}
  params = {"version": KNOWLEDGE_VERSION, "umap": dict(KNOWLEDGE_UMAP),
            "built": datetime.datetime.now().isoformat(timespec="seconds")}
  answer = {"points": [], "topics": [], "labels": "words", "argument": None, "coverage": coverage,
            "skipped": skipped, "params": params}

  def empty():
    for c in coverage.values():
      c["placed"] = 0
    return answer, np.zeros((0, 1), dtype=np.float32), [], None
  if len(points) < KNOWLEDGE_MIN:  # too few to lay out (a base run has saved embeddings but no memories)
    return empty()
  x = np.array(vecs, dtype=np.float32)
  x /= np.linalg.norm(x, axis=1, keepdims=True) + 1e-9
  u = KNOWLEDGE_UMAP
  common = dict(n_neighbors=u["n_neighbors"], metric=u["metric"], random_state=u["seed"],
                optimizer=u["optimizer"], compatibility_layout=False)
  # Adam, seeded: the same picture on every build and in parallel (the 0.5-style layout, seeded, wasn't).
  try:
    # PCA then UMAP, kept as one model so another run's memories can be placed on this map the same way.
    model = make_pipeline(PCA(n_components=min(KNOWLEDGE_PCA, *x.shape), random_state=0), umap.UMAP(min_dist=u["min_dist"], **common))
    xy = model.fit_transform(x)
    high = umap.UMAP(n_components=KNOWLEDGE_TOPIC_DIMS, min_dist=0.0, **common).fit_transform(model[0].transform(x))
  except ValueError:  # UMAP fails on some degenerate sets (the mock runs' made-up embeddings)
    log.exception("knowledge map for %s", sim)
    return empty()
  min_size = max(15, len(points) // 150)
  labels = HDBSCAN(min_cluster_size=min_size).fit_predict(high)
  left = int((labels == -1).sum())
  labels = _absorb(x, labels)
  topics, how = _topic_list(x, xy, labels, points, names, 240)
  for p, (a, b), t in zip(points, xy, labels):
    p["x"], p["y"], p["topic"] = round(float(a), 3), round(float(b), 3), int(t)
  # Each memory's agent's stance when it formed: their last scored reading at or before it (None before the first).
  readings = collections.defaultdict(list)
  for r in readings_rows:
    try:
      at = datetime.datetime.strptime(r.get("time") or "", "%B %d, %Y, %H:%M:%S")
    except ValueError:
      continue
    if r.get("score") is not None:
      readings[r.get("name")].append((at, r["score"] * 100 / (r.get("scale") or 100)))
  for rs in readings.values():
    rs.sort()
  for p in points:
    rs = readings.get(p["agent"]) or []
    try:
      i = bisect.bisect_right(rs, (datetime.datetime.strptime(p["created"] or "", "%Y-%m-%d %H:%M:%S"), float("inf")))
    except ValueError:
      i = 0
    p["stance"] = round(rs[i - 1][1]) if i else None
  params.update(topics={"method": "hdbscan", "dims": KNOWLEDGE_TOPIC_DIMS, "min_cluster_size": min_size, "pca": KNOWLEDGE_PCA,
                        "outside": left, "absorbed": left - int((labels == -1).sum()), "absorb_percentile": KNOWLEDGE_ABSORB},
                seconds=round(time.time() - t0))
  answer.update(points=points, topics=topics, labels=how)
  return answer, x, keys, model


QUESTION_PAIRS = 200  # recorded cosines needed to rebuild the stance question from a run
QUESTION_ERR = 0.01  # mean error allowed on the held-out fifth of them


def _run_question(sim, entry):
  """The stance question's vector without the key: the probe logs each candidate memory's cosine to it
  (opinions.jsonl selection), and the memories' saved embeddings are known, so it is a least-squares
  solve. None unless enough cosines and a held-out fifth come back within QUESTION_ERR."""
  import numpy as np
  row = {k: i for i, k in enumerate(entry["keys"])}
  cos = {}
  for r in _read_jsonl(f"storage/{sim}/experiment/opinions.jsonl"):
    sel, nodes = r.get("selection") or {}, _saved_nodes(sim, r.get("name")) or {}
    for m in (sel.get("memories") or []) + (sel.get("rejected") or []):
      n = nodes.get(m.get("id"))
      i = n and row.get(f"{r.get('name')}|{_embed_key(n)}")  # a repeated memory is one point
      if i is not None and m.get("cos") is not None:
        cos[i] = m["cos"]
  if len(cos) < QUESTION_PAIRS:
    return None
  idx, y = np.array(list(cos)), np.array(list(cos.values()))
  x = entry["x"][idx].astype(np.float64)
  test = np.random.default_rng(0).permutation(len(y))[: len(y) // 5]
  fit = np.setdiff1d(np.arange(len(y)), test)
  q = np.linalg.lstsq(x[fit], y[fit], rcond=None)[0]
  if np.abs(x[test] @ q - y[test]).mean() > QUESTION_ERR:
    return None
  return np.linalg.lstsq(x, y, rcond=None)[0]


def _with_question(sim, entry):
  """qsim: each memory's closeness to the question the stance probe asks. Needs the key once; without it,
  rebuilt from the run's recorded cosines (qsim_from "run"), and replaced by the real one once the key works."""
  import numpy as np
  answer = entry["answer"]
  if not answer["points"] or answer.get("qsim_from", "question" if answer["points"][0]["qsim"] is not None else None) == "question":
    return False
  q = _vector("stance_question", job="question")
  if q:
    q, answer["qsim_from"] = np.array(q, dtype=np.float32), "question"
    q /= np.linalg.norm(q) + 1e-9
  elif answer.get("qsim_from") or entry.get("run_tried"):
    return False
  else:
    entry["run_tried"] = True  # cheap, but its answer can't change for this entry
    q = _run_question(sim, entry)
    if q is None:
      return False
    answer["qsim_from"] = "run"
  for p, c in zip(answer["points"], entry["x"] @ q):
    p["qsim"] = round(float(c), 3)
  return True


_names_tried = {}  # sim -> when naming its topics last failed, so a missing model isn't asked every request


def _anon(text, names):
  """The agents' names, whole or first or last, as "someone": so topic names say what, not who."""
  parts = sorted({w for n in names for w in [n, *n.split()]}, key=len, reverse=True)
  return re.sub(r"\b(?:%s)\b" % "|".join(map(re.escape, parts)), "someone", text) if parts else text


def _with_names(sim, entry, names):
  """Model-written topic names for a map built when no model answered (word lists): asked once one does."""
  import numpy as np
  answer = entry["answer"]
  if answer.get("labels") != "words" or not answer["topics"] or time.time() - _names_tried.get(sim, 0) < 300:
    return False
  tid = np.array([p["topic"] for p in answer["points"]])
  samples = []
  for t in answer["topics"]:
    idx = np.where(tid == t["id"])[0]
    near = idx[np.argsort(((entry["x"][idx] - entry["x"][idx].mean(axis=0)) ** 2).sum(axis=1))]
    samples.append({"words": t.get("words", ""), "memories": [_anon(answer["points"][i]["description"][:200], names) for i in near[:12]]})
  got = _dashboard_llm("name_topics", samples, timeout=240)
  if got is None or len(got) != len(samples) or not all(got):
    _names_tried[sim] = time.time()
    return False
  for t, name in zip(answer["topics"], got):
    t["label"] = name
  _tidy_labels(answer["topics"])
  answer["labels"] = "model"
  return True


def _argue_file(sim):
  return f"{KNOWLEDGE_DIR}/{sim}.argue.json"


def _with_args(sim, entry):
  try:
    mtime = os.path.getmtime(_argue_file(sim))
  except OSError:
    mtime = None
  if mtime != entry.get("args_mtime"):
    labels = _read_json(_argue_file(sim), {}) or {}
    for p, k in zip(entry["answer"]["points"], entry["keys"]):
      p["arg"] = labels.get(k)
    entry["args_mtime"] = mtime
  pts = entry["answer"]["points"]
  entry["answer"]["argument"] = ("model" if any(p["arg"] for p in pts) else
                                 "question" if any(p["qsim"] is not None for p in pts) else None)


def _knowledge_entry(sim, names):
  """The run's map: from memory, else from disk, else built (one build at a time)."""
  import pickle
  sig = _knowledge_sig(sim, names)
  with _knowledge_lock:
    entry = _knowledge.get(sim)
    if not entry or entry["sig"] != sig:
      entry = None
      answer = _read_json(f"{KNOWLEDGE_DIR}/{sim}.json")
      if answer and answer.get("sig") == sig:
        try:
          # Our own file, written below into the gitignored temp_storage; nothing else writes it.
          with open(f"{KNOWLEDGE_DIR}/{sim}.umap.pkl", "rb") as f:
            saved = pickle.load(f)
          if saved["sig"] == sig:
            del answer["sig"]
            entry = {"sig": sig, "answer": answer, "x": saved["x"], "keys": saved["keys"], "model": saved["model"]}
        except (OSError, pickle.UnpicklingError, EOFError, KeyError, AttributeError):
          pass
      if not entry:
        answer, x, keys, model = _build_knowledge(sim, names)
        entry = {"sig": sig, "answer": answer, "x": x, "keys": keys, "model": model}
        _with_question(sim, entry)
        os.makedirs(KNOWLEDGE_DIR, exist_ok=True)
        with open(f"{KNOWLEDGE_DIR}/{sim}.umap.pkl.tmp", "wb") as f:
          pickle.dump({"sig": sig, "x": x, "keys": keys, "model": model}, f)
        os.replace(f"{KNOWLEDGE_DIR}/{sim}.umap.pkl.tmp", f"{KNOWLEDGE_DIR}/{sim}.umap.pkl")
        _write_json(f"{KNOWLEDGE_DIR}/{sim}.json", {**answer, "sig": sig})
      _knowledge[sim] = entry
      while len(_knowledge) > KNOWLEDGE_KEPT:
        _knowledge.pop(next(iter(_knowledge)))
    if _with_question(sim, entry):  # the key was added since the build, or the map predates the run's rebuilt question
      _write_json(f"{KNOWLEDGE_DIR}/{sim}.json", {**entry["answer"], "sig": sig})
    if _with_names(sim, entry, names):  # a model answers now, and didn't at the build
      _write_json(f"{KNOWLEDGE_DIR}/{sim}.json", {**entry["answer"], "sig": sig})
    _with_args(sim, entry)
    return entry


def _run_agents(sim):
  try:
    return sorted(os.listdir(f"storage/{sim}/personas")) if SIM_NAME.match(sim or "") else []
  except OSError:
    return []


def _knowledge_runs():
  """Runs with saved embeddings, less those already built into an empty map (too few or unusable memories)."""
  def mappable(sim):
    path = f"{KNOWLEDGE_DIR}/{sim}.json"
    if not os.path.exists(path):
      return True  # ponytail: not built yet, so listed; picking it builds it, and an empty one drops off
    return os.path.getsize(path) > 65536 or bool(_read_json(path, {}).get("points"))
  sims = {p.split("/")[1] for p in glob.glob("storage/*/personas/*/bootstrap_memory/associative_memory/embeddings.json")}
  return sorted(s for s in sims if mappable(s))


_placed = {}  # (sim, its sig, ref, its sig) -> answer placed in the ref run's map


def _in_ref(sim, entry, ref, ref_entry):
  """This run's memories placed in another run's map, with that run's topics (the nearest one's
  centre), so two runs can be compared in one space."""
  import numpy as np
  key = (sim, tuple(entry["sig"]), ref, tuple(ref_entry["sig"]))
  with _knowledge_lock:
    if key not in _placed:
      xy = ref_entry["model"].transform(entry["x"])
      topics = [dict(t, agents={}, size=0) for t in ref_entry["answer"]["topics"]]
      centres = np.array([[t["x"], t["y"]] for t in topics]) if topics else np.zeros((0, 2))
      points = []
      for p, (a, b) in zip(entry["answer"]["points"], xy):
        t = int(((centres - (a, b)) ** 2).sum(axis=1).argmin()) if topics else -1
        if t >= 0:
          topics[t]["size"] += 1
          topics[t]["agents"][p["agent"]] = topics[t]["agents"].get(p["agent"], 0) + 1
        points.append(dict(p, x=round(float(a), 3), y=round(float(b), 3), topic=topics[t]["id"] if t >= 0 else -1))
      _placed.clear()  # ponytail: one placement kept; a dict per pair if people flip between several
      _placed[key] = {**entry["answer"], "points": points, "topics": topics, "labels": ref_entry["answer"]["labels"],
                      "ref": ref}
    return _placed[key]


def _whisper_uptake(sim, entry, whisper_id):
  import numpy as np
  w = next((w for w in _whispers(sim) if w.get("id") == whisper_id), None)
  if not w:
    return JsonResponse({"error": "No such whisper."}, status=404)
  times = []
  for r in (w.get("received") or {}).values():
    try:
      times.append(datetime.datetime.strptime(r.get("time") or "", "%B %d, %Y, %H:%M:%S"))
    except ValueError:
      pass
  if not times:
    return JsonResponse({"error": "This whisper hasn't been sent yet."}, status=409)
  sent = min(times).strftime("%Y-%m-%d %H:%M:%S")  # the format memories' created uses, so strings compare
  # The links need no model, so they come back even when the closeness can't be worked out.
  tree = _whisper_tree(sim, w, entry["answer"]["points"])
  # The local space when it's built (as typed search uses), else OpenAI's saved one.
  space, x = _text_space(sim, entry)
  v = _embed_text(space, w.get("text") or "")
  if v is None:
    return JsonResponse({"error": "Tracing a whisper by meaning needs a model: start Ollama or add the OpenAI key.",
                         "whisper": whisper_id, "text": w.get("text"), "sent": sent, "tree": tree}, status=503)
  cos = x @ v
  curve, before = collections.defaultdict(list), []
  # The memory the whisper itself wrote into each recipient is left out: it matches by construction.
  own = {(a, r.get("node_id")) for a, r in (w.get("received") or {}).items()}
  for p, c in zip(entry["answer"]["points"], cos):
    if (p["agent"], p["id"]) in own:
      continue
    if (p["created"] or "") > sent:
      curve[p["agent"]].append([p["created"], round(float(c), 3), p["id"]])
    else:
      before.append(c)
  for rows in curve.values():
    rows.sort()
  # A reference line, not evidence of influence: closer than 95% of the memories formed before it was sent.
  threshold = round(float(np.percentile(before, 95)), 3) if before else None
  return JsonResponse({"whisper": whisper_id, "text": w.get("text"), "sent": sent, "curve": curve, "threshold": threshold,
                       "tree": tree})


WHISPER_TREE_MAX = 2000


def _whisper_tree(sim, w, points):
  """What came of a whisper, by recorded links only: the memory it wrote into each recipient ("sent"), the chat of
  each conversation the judge found it retold in ("told"), memories that list one of these among their sources
  ("built"), and, where the run has experiment/recalls.jsonl, the memory an agent wrote right after recalling one
  ("recalled", by order: see scripts/index_recalls.py). Each as its place on the map, with the one it came from."""
  names = {p["agent"] for p in points}
  nodes = {n: _saved_nodes(sim, n) for n in names}
  # Placed memories are one per text per agent: a node is found by its text.
  place = {}
  for p in points:
    n = nodes[p["agent"]].get(p["id"])
    if n:
      place[(p["agent"], _embed_key(n))] = p["id"]
  at = lambda a, i: place.get((a, _embed_key(nodes[a][i]))) if i in nodes.get(a, {}) else None
  def when(t):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%B %d, %Y, %H:%M:%S"):
      try:
        return datetime.datetime.strptime((t or "").replace("T", " "), fmt)
      except ValueError:
        pass
    return None
  got, out = {}, []

  def add(a, i, how, parent):
    pid = at(a, i)
    if not pid or (a, pid) in got or len(out) >= WHISPER_TREE_MAX:
      return False
    got[(a, pid)] = i
    out.append({"agent": a, "id": pid, "how": how, "from": list(parent) if parent else None,
                "created": nodes[a][i].get("created")})
    return True

  for a, r in (w.get("received") or {}).items():
    if r.get("node_id"):
      add(a, r["node_id"], "sent", None)

  def chat_near(a, t):
    best, gap = None, 3600
    for i, n in nodes.get(a, {}).items():
      c = when(n.get("created")) if n.get("type") == "chat" else None
      if c and t and abs((c - t).total_seconds()) <= gap:
        best, gap = i, abs((c - t).total_seconds())
    return best

  for row in _mentions(sim, 0):
    t = when(row.get("time"))
    for m in row.get("mentions") or []:
      if m.get("whisper_id") != w.get("id"):
        continue
      hearers = m.get("new_hearers") or []
      teller = next((x for x in row.get("speakers") or [] if x not in hearers), m.get("speaker"))
      mine = next(((teller, pid) for (a, pid) in got if a == teller), None)
      if not mine and teller in nodes and (c := chat_near(teller, t)) and add(teller, c, "told", None):
        mine = (teller, at(teller, c))
      for h in hearers:
        if (c := chat_near(h, t)):
          add(h, c, "told", mine)

  # Outward from what's found until nothing new: sources, then recalls.
  recalls = _read_jsonl(f"storage/{sim}/experiment/recalls.jsonl")
  grew = True
  while grew and len(out) < WHISPER_TREE_MAX:
    grew = False
    ids = {}
    for (a, pid), i in got.items():
      ids.setdefault(a, {})[i] = pid
    for a, by_id in nodes.items():
      mine = ids.get(a)
      if not mine:
        continue
      for i, n in by_id.items():
        if n.get("type") == "thought":  # a chat's filling is its lines, an event's the chat it's part of
          src = next((f for f in n.get("filling") or [] if isinstance(f, str) and f in mine), None)
          if src and add(a, i, "built", (a, mine[src])):
            grew = True
    for r in recalls:
      mine, a = ids.get(r.get("agent")), r.get("agent")
      src = mine and r.get("made") and next((i for i in r.get("ids") or [] if i in mine), None)
      if src and add(a, r["made"], "recalled", (a, mine[src])):
        grew = True
  return out

# ---------- steering: the map explored by likeness, by the Lens (each idea scored against every memory), and by asking ----------
# Two vector spaces: "saved" is the memories' own (OpenAI) embeddings, comparable with nothing else unless
# the key is there; "local" is every placed memory embedded again by Ollama on this machine (nomic-embed-text),
# free and offline, so typed words can be compared without the key. A comparison stays inside one space.

_local = {}  # sim -> {done, total, running, error}
_local_lock = threading.Lock()
LOCAL_BATCH = 256  # memories per local embed job, so progress shows
ASK_SAMPLE = 40  # memories one question reads


# The local embedding model (dashboard_llm.py reads the same DASH_EMBED), and what it wants before a search and before
# a memory, as each was trained. Each model's index is its own file; nomic's keeps the original name.
LOCAL_MODEL = os.environ.get("DASH_EMBED", "nomic-embed-text")
LOCAL_PREFIX = {"nomic-embed-text": ("search_query: ", "search_document: "),
                "mxbai-embed-large": ("Represent this sentence for searching relevant passages: ", ""),
                "embeddinggemma": ("task: search result | query: ", "title: none | text: ")}.get(LOCAL_MODEL.split(":")[0], ("", ""))


def _local_files(sim):
  tag = "" if LOCAL_MODEL.split(":")[0] == "nomic-embed-text" else "." + re.sub(r"[^\w.-]", "_", LOCAL_MODEL)
  return f"{KNOWLEDGE_DIR}/{sim}.local{tag}.npy", f"{KNOWLEDGE_DIR}/{sim}.local{tag}.json"


def _local_x(sim, entry):
  """The local space's matrix, rows in the points' order; None until the job has run for this map."""
  import numpy as np
  if entry.get("local") is not None:
    return entry["local"]
  npy, meta = _local_files(sim)
  try:
    mtime = os.path.getmtime(meta)
  except OSError:
    return None
  if entry.get("local_miss") == mtime:  # already read and found stale; don't re-read the key list each request
    return None
  m = _read_json(meta, {}) or {}
  if m.get("sig") != entry["sig"] or m.get("keys") != entry["keys"] or m.get("model", "nomic-embed-text") != LOCAL_MODEL:
    entry["local_miss"] = mtime
    return None
  try:
    entry["local"] = np.load(npy)
  except (OSError, ValueError):
    return None
  return entry["local"]


def _local_run(sim, entry):
  import numpy as np
  texts = [LOCAL_PREFIX[1] + k.split("|", 1)[1] for k in entry["keys"]]
  out = []
  for i in range(0, len(texts), LOCAL_BATCH):
    v = _dashboard_llm("local_embed", texts[i:i + LOCAL_BATCH], timeout=600)
    if not v or len(v) != len(texts[i:i + LOCAL_BATCH]):
      with _local_lock:
        _local[sim].update(running=False, error="Ollama stopped answering; is it running (ollama serve)?")
      return
    out += v
    with _local_lock:
      _local[sim]["done"] = len(out)
  x = np.array(out, dtype=np.float32)
  x /= np.linalg.norm(x, axis=1, keepdims=True) + 1e-9
  npy, meta = _local_files(sim)
  np.save(npy, x)
  _write_json(meta, {"sig": entry["sig"], "keys": entry["keys"], "model": LOCAL_MODEL})
  entry["local"] = x
  with _local_lock:
    _local[sim]["running"] = False


@dashboard_post
def dashboard_knowledge_local(request, sim):
  """Embeds every placed memory with Ollama once, in the background, for typed words without the key."""
  names = _run_agents(sim)
  if not names:
    return JsonResponse({"error": "No such run."}, status=404)
  entry = _knowledge_entry(sim, names)
  if _local_x(sim, entry) is not None:
    return JsonResponse({"started": False, "ready": True})
  with _local_lock:
    if (_local.get(sim) or {}).get("running"):
      return JsonResponse({"started": False, **_local[sim]}, status=409)
    if not _dashboard_llm("local_embed", [LOCAL_PREFIX[1] + "test"], timeout=30):
      return JsonResponse({"error": f"Local embedding needs Ollama running with {LOCAL_MODEL} (ollama pull {LOCAL_MODEL})."}, status=503)
    _local[sim] = {"done": 0, "total": len(entry["keys"]), "running": True, "error": None}
  threading.Thread(target=_local_run, args=(sim, entry), daemon=True).start()
  return JsonResponse({"started": True, "total": len(entry["keys"])})


def _parse_pole(s):
  """"topic:<id>[,<id>...]" (several: topics merged on the page) | "point:<agent>|<id>" | "points:<agent>|<id>,..."
  | "text:<words>" -> a tuple, or None."""
  kind, _, rest = (s or "").partition(":")
  rest = rest.strip()
  if kind == "topic" and re.fullmatch(r"-?\d+(,-?\d+)*", rest):
    return ("topic", tuple(int(t) for t in rest.split(",")))
  if kind == "point" and "|" in rest:
    agent, _, nid = rest.partition("|")
    return ("point", agent, nid) if agent and nid else None
  if kind == "points":
    keys = [tuple(k.split("|", 1)) for k in rest.split(",") if "|" in k]
    return ("points", keys[:200]) if keys and all(a and n for a, n in keys) else None
  if kind == "text" and rest:
    return ("text", rest[:300])
  return None


def _pole_vector(x, pts, index, pole):
  """A topic's, a memory's or several memories' mean direction in x, unit length; None if none of it is on the map."""
  import numpy as np
  if pole[0] == "topic":
    rows = [i for i, q in enumerate(pts) if q["topic"] in pole[1]]
  elif pole[0] == "point":
    rows = [index[(pole[1], pole[2])]] if (pole[1], pole[2]) in index else []
  else:
    rows = [index[k] for k in pole[1] if k in index]
  if not rows:
    return None
  v = x[rows].mean(axis=0)
  return v / (np.linalg.norm(v) + 1e-9)


def _order_sig(answer):
  """Which points list a score array lines up with: the map's build and its length."""
  return f"{(answer.get('params') or {}).get('built', '')}|{len(answer['points'])}"


def _point_index(entry):
  if "index" not in entry:
    entry["index"] = {(p["agent"], p["id"]): i for i, p in enumerate(entry["answer"]["points"])}
  return entry["index"]


def _text_space(sim, entry):
  """Where typed words can be compared: ("local", matrix) once Ollama's job has run, else ("saved", matrix)
  if OpenAI answers (checked when embedding)."""
  lx = _local_x(sim, entry) if os.environ.get("DASH_LLM") != "openai" else None
  return ("local", lx) if lx is not None else ("saved", entry["x"])


def _embed_text(space, text):
  import numpy as np
  v = (_dashboard_llm("local_embed", [LOCAL_PREFIX[0] + text], timeout=30) if space == "local"
       else _dashboard_llm("embed", [text], timeout=30))
  if not v:
    return None
  v = np.array(v[0], dtype=np.float32)
  return v / (np.linalg.norm(v) + 1e-9)


def _score(sim, entry, pole_s, want_local):
  """One idea's closeness to every placed memory, in the points' order, for the Lens. Typed words go in the
  local space when it's ready (else OpenAI's saved one); topics and memories in the saved space, or in the
  local one when asked, so they compare with typed words."""
  pole = _parse_pole(pole_s)
  if not pole:
    return JsonResponse({"error": "A pole is topic:<id>, point:<agent>|<id>, points:<agent>|<id>,..., or text:<words>."}, status=400)
  answer, pts = entry["answer"], entry["answer"]["points"]
  if pole[0] == "text" or want_local:
    space, x = _text_space(sim, entry)
  else:
    space, x = "saved", entry["x"]
  if pole[0] == "text":
    v, label = _embed_text(space, pole[1]), pole[1]
    if v is None:
      return JsonResponse({"error": "Typed ideas need a model: start Ollama or add the OpenAI key."}, status=503)
  else:
    v = _pole_vector(x, pts, _point_index(entry), pole)
    if v is None:
      return JsonResponse({"error": "That isn't on the map."}, status=404)
    topics = {t["id"]: t.get("label") for t in answer["topics"]}
    label = (" + ".join(topics.get(t) or f"topic {t}" for t in pole[1]) if pole[0] == "topic"
             else pts[_point_index(entry)[(pole[1], pole[2])]]["description"][:60] if pole[0] == "point"
             else f"{len(pole[1])} picked memories")
  cos = x @ v
  return JsonResponse({"pole": pole_s, "label": label, "space": space, "order": _order_sig(answer),
                       "scores": [round(float(c), 3) for c in cos]})


def _cited(answer, n):
  """The memory numbers an answer cites, in order, once each: [3], and the lists a model writes, [1, 2, 5]."""
  found = (int(m) for g in re.findall(r"\[([\d,\s]+)\]", answer) for m in re.findall(r"\d+", g))
  return [k for k in dict.fromkeys(found) if 1 <= k <= n]


@dashboard_post
def dashboard_knowledge_ask(request, sim):
  """A question about a set of memories (a selection, a topic), answered by the chat model from a sample of them."""
  import random
  names = _run_agents(sim)
  if not names:
    return JsonResponse({"error": "No such run."}, status=404)
  try:
    body = json.loads(request.body or b"{}")
    question = str(body.get("question") or "").strip()[:500]
    keys = [(str(k[1]), str(k[0])) for k in body.get("keys") or [] if isinstance(k, list) and len(k) == 2]
  except (ValueError, TypeError, AttributeError):
    return JsonResponse({"error": "Send JSON {question, keys: [[id, agent], ...]}."}, status=400)
  if not question or not keys:
    return JsonResponse({"error": "A question and some memories are needed."}, status=400)
  entry = _knowledge_entry(sim, names)
  index, pts = _point_index(entry), entry["answer"]["points"]
  rows = sorted({index[k] for k in keys if k in index})
  if not rows:
    return JsonResponse({"error": "None of those memories are on the map."}, status=404)
  # Seeded, so asking the same thing of the same selection reads the same memories.
  sample = sorted(random.Random(0).sample(rows, min(ASK_SAMPLE, len(rows))))
  out = _dashboard_llm("ask", {"question": question, "memories": [pts[i]["description"] for i in sample]}, timeout=300)
  if not out:
    return JsonResponse({"error": "Asking needs Ollama running (ollama serve) or the OpenAI key."}, status=503)
  cites = [[pts[sample[n - 1]]["id"], pts[sample[n - 1]]["agent"]] for n in _cited(out["answer"], len(sample))]
  return JsonResponse({"answer": out["answer"], "cites": cites, "backend": out["backend"], "n": len(sample),
                       "of": len(rows), "sample": [[pts[i]["id"], pts[i]["agent"]] for i in sample]})


_focus = collections.OrderedDict()  # cache key -> answer; ponytail: an LRU of FOCUS_KEPT, per process
_focus_locks = collections.defaultdict(threading.Lock)  # one re-map at a time per run
FOCUS_MIN = 30  # memories needed to re-map a subset
FOCUS_KEPT = 8


def _focus_scale(n):
  """UMAP neighbours and HDBSCAN's smallest topic, scaled so a few hundred memories still split into topics."""
  return min(15, max(5, n // 20)), max(5, n // 40)


def _focus_key(sim, sig, space, keys):
  """Ignores key order: the same set focuses to the same answer."""
  import hashlib
  return (sim, tuple(sig), space, hashlib.sha1("\n".join(sorted(f"{a}|{i}" for i, a in keys)).encode()).hexdigest())


def _focus_layout(x, pts, names):
  """The map's own recipe on just these memories: PCA, seeded 2-D UMAP for places, HDBSCAN on a 10-D one for topics,
  topic names from the model (Mistral when Ollama runs), else the words that set each apart within the set."""
  import umap
  from sklearn.decomposition import PCA
  from sklearn.cluster import HDBSCAN
  nn, min_size = _focus_scale(len(pts))
  u = KNOWLEDGE_UMAP
  common = dict(n_neighbors=nn, metric=u["metric"], random_state=u["seed"], optimizer=u["optimizer"], compatibility_layout=False)
  xp = PCA(n_components=min(KNOWLEDGE_PCA, *x.shape), random_state=0).fit_transform(x)
  xy = umap.UMAP(min_dist=u["min_dist"], **common).fit_transform(xp)
  high = umap.UMAP(n_components=min(KNOWLEDGE_TOPIC_DIMS, len(pts) - 2), min_dist=0.0, **common).fit_transform(xp)
  labels = _absorb(x, HDBSCAN(min_cluster_size=min_size).fit_predict(high))
  topics, how = _topic_list(x, xy, labels, pts, names, 90)
  return xy, labels, topics, how, {"n_neighbors": nn, "min_cluster_size": min_size}


@dashboard_post
def dashboard_knowledge_focus(request, sim):
  """The Lens's drill-down: only the memories sent, laid out and split into topics again among themselves."""
  names = _run_agents(sim)
  if not names:
    return JsonResponse({"error": "No such run."}, status=404)
  try:
    body = json.loads(request.body or b"{}")
    keys = [(str(k[0]), str(k[1])) for k in body.get("keys") or [] if isinstance(k, list) and len(k) == 2]
    space = "local" if body.get("space") == "local" else "saved"
  except (ValueError, TypeError, AttributeError):
    return JsonResponse({"error": "Send JSON {keys: [[id, agent], ...], space}."}, status=400)
  entry = _knowledge_entry(sim, names)
  index, pts = _point_index(entry), entry["answer"]["points"]
  rows = sorted({index[(a, i)] for i, a in keys if (a, i) in index})
  if len(rows) < FOCUS_MIN:
    return JsonResponse({"error": f"Focus needs at least {FOCUS_MIN} memories; {len(rows)} pass the Lens. Show more of the closest."}, status=400)
  x = _local_x(sim, entry) if space == "local" else entry["x"]
  if x is None:
    return JsonResponse({"error": "The local index isn't built yet."}, status=409)
  key = _focus_key(sim, entry["sig"], space, [(pts[r]["id"], pts[r]["agent"]) for r in rows])
  with _focus_locks[sim]:
    if key not in _focus:
      t0 = time.time()
      sub = [pts[r] for r in rows]
      try:
        xy, labels, topics, how, scale = _focus_layout(x[rows], sub, names)
      except ValueError:
        log.exception("focus for %s", sim)
        return JsonResponse({"error": "Couldn't lay these memories out; try more of them."}, status=400)
      _focus[key] = {"keys": [[p["id"], p["agent"]] for p in sub], "x": [round(float(v), 3) for v in xy[:, 0]],
                     "y": [round(float(v), 3) for v in xy[:, 1]], "topic": [int(t) for t in labels], "topics": topics,
                     "labels": how, "n": len(sub),
                     "params": {"umap": {**KNOWLEDGE_UMAP, "n_neighbors": scale["n_neighbors"]},
                                "topics": {"method": "hdbscan", "dims": KNOWLEDGE_TOPIC_DIMS, "min_cluster_size": scale["min_cluster_size"]},
                                "space": space, "seconds": round(time.time() - t0, 2)}}
      while len(_focus) > FOCUS_KEPT:
        _focus.popitem(last=False)
    _focus.move_to_end(key)
    return JsonResponse(_focus[key])


def dashboard_knowledge(request, sim):
  """All agents' memories as one map, with topics. ?score=<pole> instead returns how close each memory is to an idea
  (the page's search and the Lens); ?whisper=<id> how close each agent's later memories came to a whisper; ?ref=<run> places this
  run's memories in that run's map."""
  # Scores and whisper uptake can call a paid embedding model, so another site's page can't trigger them.
  if request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
    return JsonResponse({"error": "Cross-site request refused."}, status=403)
  names = _run_agents(sim)
  if not names:
    return JsonResponse({"error": "No such run."}, status=404)
  if request.GET.get("argue") == "status":
    with _argue_lock:
      return JsonResponse(_argue.get(sim) or {"done": 0, "total": 0, "running": False, "error": None})
  entry = _knowledge_entry(sim, names)
  if request.GET.get("local") == "status":
    with _local_lock:
      st = dict(_local.get(sim) or {"done": 0, "total": len(entry["keys"]), "running": False, "error": None})
    ready = _local_x(sim, entry) is not None
    # A finished index read from disk after a restart never ran a job here; report it as done.
    return JsonResponse({**st, **({"done": st["total"]} if ready else {}), "ready": ready})
  if request.GET.get("score"):
    return _score(sim, entry, request.GET["score"], request.GET.get("space") == "local")
  if request.GET.get("whisper"):
    return _whisper_uptake(sim, entry, request.GET["whisper"])
  ref = request.GET.get("ref", "")
  answer = entry["answer"]
  if ref and ref != sim:
    ref_names = _run_agents(ref)
    if not ref_names:
      return JsonResponse({"error": "No such reference run."}, status=404)
    ref_entry = _knowledge_entry(ref, ref_names)
    if not ref_entry["model"] or not entry["answer"]["points"]:
      return JsonResponse({"error": "One of these runs has too few memories to map."}, status=409)
    answer = _in_ref(sim, entry, ref, ref_entry)
  _tidy_labels(answer["topics"])  # maps cached before the names were tidied
  return JsonResponse({**answer, "runs": _knowledge_runs()})


_argue = {}  # sim -> {done, total, running, error}
_argue_lock = threading.Lock()


def _argue_run(sim, todo, first):
  labels = _read_json(_argue_file(sim), {}) or {}
  labels.update((k, a) for k, a in first.items() if a)
  _write_json(_argue_file(sim), labels)
  for i in range(0, len(todo), ARGUE_BATCH):
    batch = todo[i:i + ARGUE_BATCH]
    out = _dashboard_llm("argue", [k.split("|", 1)[1] for k in batch], timeout=600)
    if not out or len(out) != len(batch):
      with _argue_lock:
        _argue[sim].update(running=False, error="The model stopped answering; what's done is kept.")
      return
    labels.update((k, a) for k, a in zip(batch, out) if a)
    _write_json(_argue_file(sim), labels)
    with _argue_lock:
      _argue[sim]["done"] += len(batch)
  with _argue_lock:
    _argue[sim]["running"] = False


@dashboard_post
def dashboard_knowledge_argue(request, sim):
  """Labels each memory pro, against or neutral on the datacenter, by the model. Costs money,
  so only when asked; labels are kept, and a second press only does what's new."""
  names = _run_agents(sim)
  if not names:
    return JsonResponse({"error": "No such run."}, status=404)
  entry = _knowledge_entry(sim, names)
  with _argue_lock:
    if (_argue.get(sim) or {}).get("running"):
      return JsonResponse({"started": False, **_argue[sim]}, status=409)
    _argue[sim] = {"done": 0, "total": 0, "running": True, "error": None}
  done = _read_json(_argue_file(sim), {}) or {}
  todo = [k for k in entry["keys"] if k not in done]
  chars = sum(len(k) for k in todo)
  estimate = _llm_usage.cost(ARGUE_MODEL, chars // 4 + 60 * (len(todo) // 20 + 1), 0, 3 * len(todo))
  # The first few go now, so a missing key is said at once instead of in the background.
  first = _dashboard_llm("argue", [k.split("|", 1)[1] for k in todo[:20]], timeout=60) if todo else []
  if first is None or len(first) != len(todo[:20]):
    with _argue_lock:
      _argue[sim].update(running=False, error="Labelling needs the OpenAI key in reverie/backend_server/utils.py.")
    return JsonResponse({"error": _argue[sim]["error"]}, status=503)
  with _argue_lock:
    _argue[sim].update(total=len(todo), done=len(first))
  threading.Thread(target=_argue_run, args=(sim, todo[20:], dict(zip(todo, first))), daemon=True).start()
  return JsonResponse({"started": True, "count": len(todo), "estimate_usd": round(estimate or 0, 4)})


REFLECTION_DEPTH = 6  # deep enough for reflections on reflections; guards a cycle


def _reflection_tree(node_id, by_id, whisper_of, seen, depth=0):
  """A memory and, recursively, the memories it was drawn from. <seen> holds only this
  branch's ancestors (a guard against cycles), so a source cited twice shows under both."""
  n = by_id[node_id]
  kind = "whisper" if node_id in whisper_of else (
    "reflection" if _is_reflection(n, by_id) else n.get("type"))
  out = {"id": node_id, "kind": kind, "created": n.get("created"),
         "description": n.get("description")}
  if kind == "whisper":
    out["whisper_id"] = whisper_of[node_id]
  if n.get("type") == "chat":
    out["lines"] = n.get("filling") or []
    return out
  # A reflection cited by another is sent without its sources: it has its own entry, and
  # the page expands it from there. Copying them under every citation made long runs'
  # payload hundreds of MB.
  if kind == "reflection" and depth > 0:
    return out
  kids = list(dict.fromkeys(i for i in n.get("filling") or [] if isinstance(i, str) and i in by_id and i not in seen))
  if depth < REFLECTION_DEPTH:
    kids.sort(key=lambda i: by_id[i].get("created") or "", reverse=True)
    out["children"] = [_reflection_tree(i, by_id, whisper_of, seen | {i}, depth + 1) for i in kids]
  return out


def reflections(sim, names):
  """Every saved reflection in a run with the memories it came from, newest first."""
  whispers = _whispers(sim)
  cited = collections.Counter()
  for r in _read_jsonl(f"storage/{sim}/experiment/opinions.jsonl"):
    for node_id in r.get("evidence") or []:
      cited[(r.get("name"), node_id)] += 1
  out = []
  for name in names:
    by_id = _saved_nodes(sim, name)
    whisper_of = {got["node_id"]: w["id"] for w in whispers
                  for agent, got in (w.get("received") or {}).items()
                  if agent == name and got.get("node_id")}
    for node_id, n in by_id.items():
      if not _is_reflection(n, by_id):
        continue
      tree = _reflection_tree(node_id, by_id, whisper_of, {node_id})
      out.append({**tree, "agent": name, "poignancy": n.get("poignancy"),
                  "count": n.get("node_count", 0), "cited": cited[(name, node_id)]})
  out.sort(key=lambda r: (r.get("created") or "", r["count"]), reverse=True)
  return out


def dashboard_reflections(request, sim):
  """Every agent's reflections and what each was drawn from, for the Reflections tab."""
  meta = _read_json(f"storage/{sim}/reverie/meta.json") if SIM_NAME.match(sim) else None
  if not meta:
    return JsonResponse({"error": f"No saved run named {sim}."}, status=404)
  return JsonResponse({"saved_time": meta.get("curr_time"),
                       "reflections": reflections(sim, meta.get("persona_names", []))})


def dashboard_timeline(request, sim):
  """Where each agent was over the run, for the Activity chart."""
  if not SIM_NAME.match(sim):
    return JsonResponse({"error": "Bad run name."}, status=400)
  return JsonResponse(activity_timeline(sim))


def _is_launched(launch):
  """Whether launch.json's pid is still the reverie it started: the file outlives restarts, and a pid can be reused."""
  try:
    cmd = subprocess.run(["ps", "-o", "command=", "-p", str(int(launch["pid"]))], capture_output=True, text=True, timeout=5).stdout
  except (KeyError, TypeError, ValueError, OSError, subprocess.TimeoutExpired):
    return False
  return "reverie.py" in cmd and f" {launch.get('sim')}" in cmd


def _backend_status(state):
  """running / idle / finished come from reverie itself; starting and
  stopped are inferred from process liveness."""
  pid = state.get("pid") if state else None
  if pid and _alive(pid) and state.get("status") != "finished":
    return state["status"]
  launch = _read_json(LAUNCH_FILE, {})
  # A launched process that hasn't written its own state yet is starting;
  # one that already reported "finished" is just exiting.
  if _alive(launch.get("pid")) and launch.get("pid") != pid and _is_launched(launch):
    return "starting"
  return "stopped"


START_ERRORS = {"OpenAIError": "No API key is set in utils.py. Add one, then start again.",
                "AuthenticationError": "The API key in utils.py was rejected. Fix it, then start again.",
                "APIConnectionError": "Couldn't reach the API. Check the connection, then start again.",
                "RateLimitError": "The API refused for rate or quota. Check the account, then start again."}


def _start_error(launch, log_path=f"{BACKEND_DIR}/logs/reverie_console.log"):
  """Why a launched run that never reported in has stopped short: reverie prints the traceback
  and waits at its prompt, still alive. None while it's still loading, or recovered and loading on."""
  if launch.get("log_at") is None:
    return None  # launched before offsets were recorded: the log's old errors aren't this run's
  try:
    with open(log_path, errors="replace") as f:
      f.seek(launch["log_at"])
      text = f.read(2_000_000)
  except OSError:
    return None
  if "Traceback (most recent call last)" not in text or not text.rstrip().endswith("Enter option:"):
    return None
  # The exception's class only: its message can quote part of the key.
  names = re.findall(r"^(?:[\w.]+\.)?(\w+(?:Error|Exception)):", text, re.M)
  name = names[-1] if names else "Error"
  return START_ERRORS.get(name, f"It stopped with {name}. See reverie/backend_server/logs/reverie_console.log.")


def dashboard(request):
  histories = sorted(p.split("static_dirs/assets/")[1]
                     for p in glob.glob(HISTORY_GLOB))
  return render(request, "dashboard/dashboard.html",
                {"histories_json": json.dumps(histories)})


LOG_FILES = (("conversations", "conversations.jsonl"), ("events", "events.jsonl"),
             ("mentions", "whisper_mentions.jsonl"))


def _held_counts(held, sim, start, logs):
  """Row counts the page already holds, from its ?logs= version; zeros if it holds another run or a log shrank."""
  parts = (held or "").split("|")
  zeros = [0] * len(logs)
  if len(parts) != 2 + len(logs) or parts[:2] != [sim, str(start)]:
    return zeros
  try:
    counts = [int(x) for x in parts[2:]]
  except ValueError:
    return zeros
  return counts if all(n <= len(rows) for n, rows in zip(counts, logs)) else zeros


def dashboard_state(request):
  state = _read_json(STATE_FILE)
  status = _backend_status(state)
  agent = request.GET.get("agent")
  data = {"status": status, "sims": _sims(), "settings": _settings(),
          "run_env": _run_env(),
          "results": _tail_jsonl(RESULT_FILE, 40),
          "launch": _read_json(LAUNCH_FILE, {})}
  if status == "starting":
    data["launch"]["error"] = _start_error(data["launch"])
  # state.json outlives its run: only an idle or running one is live; a stopped one opens from the run menu.
  if state and status not in ("idle", "running"):
    state = None
    data["results"] = []
  if state:
    personas = state.pop("personas", {})
    state["roster"] = [{k: personas[n].get(k) for k in ROSTER_FIELDS}
                       for n in state.get("persona_order", []) if n in personas]
    state["agent"] = personas.get(agent)
    sim = state["sim_code"]
    state["start_step"] = start = _run_start(sim)
    opinions = _run_log(sim, "opinions.jsonl", None, start)
    if state["agent"]:
      state["agent"]["history"] = _view_history(sim, agent)
      state["agent"]["evidence"] = _stance_evidence(sim, agent, opinions)
    data["opinions"] = _opinions(opinions)
    data["whispers"] = whispers = _whispers(sim)
    # Logs only grow: the page sends the row counts it holds (?logs=<version>) and gets just the rows
    # past them; ?lean=1 (a saved run in view) gets none.
    logs = [_read_jsonl(f"storage/{sim}/experiment/{name}") for _, name in LOG_FILES]
    data["logs"] = "|".join([sim, str(start)] + [str(len(rows)) for rows in logs])
    held = _held_counts(request.GET.get("logs"), sim, start, logs)
    if request.GET.get("lean") == "1" or request.GET.get("logs") == data["logs"]:
      data["logs_same"] = True
    else:
      data["logs_from"] = held
      for (key, _), rows, n in zip(LOG_FILES, logs, held):
        data[key] = [{**r, "inherited": (r.get("step") or 0) < start} for r in rows[n:]]
    data["network"] = network_summary(sim, state.get("persona_order", []), state["step"])
    whisper_id = request.GET.get("whisper")
    if not whisper_id or not any(w.get("id") == whisper_id and w.get("received") for w in whispers):
      whisper_id = next((w.get("id") for w in reversed(whispers) if w.get("received")), None)
    data["broadcast_diffusion"] = _broadcast_diffusion(
      sim, state.get("persona_order", []), state["step"], whisper_id)
    # Results from before runs were tagged have no "sim"; keep showing those.
    data["results"] = [r for r in data["results"] if r.get("sim") in (None, sim)]
  data["sim"] = state
  return JsonResponse(data)


_price = _llm_usage.price


def _cost(row):
  return _llm_usage.cost(row.get("model"), row.get("in", 0),
                         row.get("cached", 0), row.get("out", 0))


# The usage log spans every run and grows per API call, so it is folded into running totals;
# only the last day's rows are kept, for the recent-window figures.
RECENT_SECS = 26 * 3600


def _blank():
  return {"calls": 0, "chat": 0, "embedding": 0, "errors": 0,
          "in": 0, "cached": 0, "out": 0, "cost": 0.0}


def _add(t, r):
  t["calls"] += 1
  t[r.get("kind", "chat")] = t.get(r.get("kind", "chat"), 0) + 1
  t["errors"] += not r.get("ok", True)
  for k in ("in", "cached", "out"):
    t[k] += r.get(k, 0)
  t["cost"] += r["cost"] or 0


def _bucket(sums, at, r):
  """[cost, tokens, calls, {model: [cost, tokens, calls]}] for one bucket; the split is the time chart's hover."""
  s = sums.setdefault(at, [0, 0, 0, {}])
  m = s[3].setdefault(r.get("model") or "other", [0, 0, 0])
  for t in (s, m):
    t[0] += r["cost"] or 0
    t[1] += r.get("in", 0) + r.get("out", 0)
    t[2] += 1


class _UsageTotals:
  """Running totals for one scope (all runs, or one run)."""

  def __init__(self):
    self.totals = _blank()
    self.groups = {"persona": {}, "source": {}, "model": {}}
    self.errors = collections.deque(maxlen=8)
    self.hours, self.days, self.steps = {}, {}, {}
    self.step_totals, self.step_span = _blank(), None
    self.first = self.last = None

  def add(self, r):
    _add(self.totals, r)
    if r.get("persona"):
      _add(self.groups["persona"].setdefault(r["persona"], _blank()), r)
    for key in ("source", "model"):
      _add(self.groups[key].setdefault(r.get(key) or "other", _blank()), r)
    if not r.get("ok", True):
      self.errors.append({"ts": r["ts"], "model": r.get("model"), "status": r.get("status"),
                          "error": r.get("error"), "persona": r.get("persona")})
    hour = int(r["ts"] // 3600) * 3600
    _bucket(self.hours, hour, r)
    _bucket(self.days, _hour_day(hour), r)
    if r.get("step") is not None:
      _bucket(self.steps, r["step"], r)
    if r.get("source") == "step":
      _add(self.step_totals, r)
      if r.get("step") is not None:
        lo, hi = self.step_span or (r["step"], r["step"])
        self.step_span = (min(lo, r["step"]), max(hi, r["step"]))
    self.first = r["ts"] if self.first is None else self.first
    self.last = r["ts"]

  def scope(self, series):
    groups = lambda g: sorted(({"name": k, **v} for k, v in g.items()), key=lambda x: -x["cost"])
    return {"totals": dict(self.totals), "agents": groups(self.groups["persona"]),
            "sources": groups(self.groups["source"]), "models": groups(self.groups["model"]),
            "errors": list(self.errors)[::-1], "series": series}

  def wall_series(self):
    """Hourly buckets, or daily once the span exceeds 72 hours."""
    if self.first is None:
      return {"kind": "wall", "size": 3600, "points": []}
    daily = self.last - self.first > 72 * 3600
    return {"kind": "wall", "size": 86400 if daily else 3600,
            "points": _fill(self.days if daily else self.hours, 86400 if daily else 3600, daily)}

  def game_series(self, sec_per_step):
    sums = {}
    for step, (cost, tokens, calls, models) in self.steps.items():
      s = sums.setdefault(int(step * sec_per_step // 3600) * 3600, [0, 0, 0, {}])
      s[0] += cost; s[1] += tokens; s[2] += calls
      for name, v in models.items():
        m = s[3].setdefault(name, [0, 0, 0])
        for i in range(3):
          m[i] += v[i]
    return {"kind": "game", "size": 3600, "sec_per_step": sec_per_step,
            "points": _fill(sums, 3600, False)}


def _usage_reset():
  _usage.update(offset=0, all=_UsageTotals(), runs={}, recent=collections.deque(),
                latency=collections.deque(maxlen=200), unpriced=set(), since=None)


_usage = {"ino": None, "head": b""}
_usage_reset()
_usage_lock = threading.Lock()


def _usage_read():
  """Folds lines appended to the usage log since the last call into the totals."""
  try:
    st = os.stat(USAGE_FILE)
    with open(USAGE_FILE, "rb") as f:
      head = f.read(256)
  except OSError:
    return
  size = st.st_size
  # Reset if the file was replaced or rewritten rather than appended to.
  if (size < _usage["offset"] or st.st_ino != _usage["ino"]
      or head[:len(_usage["head"])] != _usage["head"]):
    _usage_reset()
  _usage.update(ino=st.st_ino, head=head)
  if size > _usage["offset"]:
    with open(USAGE_FILE, "rb") as f:
      f.seek(_usage["offset"])
      chunk = f.read()
    complete = chunk[:chunk.rfind(b"\n") + 1]
    _usage["offset"] += len(complete)
    for line in complete.decode("utf-8", "replace").splitlines():
      try:
        row = json.loads(line)
        row["ts"] = float(row["ts"])
      except (ValueError, KeyError, TypeError):
        continue  # a malformed row; the rest of the chunk still counts
      row["cost"] = _cost(row)
      _usage["since"] = row["ts"] if _usage["since"] is None else _usage["since"]
      _usage["all"].add(row)
      _usage["runs"].setdefault(row.get("sim"), _UsageTotals()).add(row)
      _usage["recent"].append(row)
      if row.get("ok") and row.get("kind") == "chat" and row.get("secs") is not None:
        _usage["latency"].append(row["secs"])
      if row["cost"] is None:
        _usage["unpriced"].add(row.get("model"))
  recent = _usage["recent"]
  while recent and recent[0]["ts"] < time.time() - RECENT_SECS:
    recent.popleft()


def _totals(rows):
  t = _blank()
  for r in rows:
    _add(t, r)
  return t


def _group(rows, key):
  groups = {}
  for r in rows:
    _add(groups.setdefault(r.get(key) or "other", _blank()), r)
  return sorted(({"name": k, **v} for k, v in groups.items()), key=lambda g: -g["cost"])


def _local_day(ts):
  """Local midnight at or before <ts>."""
  return int(time.mktime(time.localtime(ts)[:3] + (0, 0, 0, 0, 0, -1)))


@functools.lru_cache(maxsize=4096)
def _hour_day(hour):
  return _local_day(hour)


def _fill(sums, size, local_days=False):
  """[[bucket start, cost, tokens, calls, {model: [cost, tokens, calls]}], ...] from {bucket start: sums},
  zero-filled between the first and last bucket."""
  if not sums:
    return []
  out, b = [], min(sums)
  while b <= max(sums):
    out.append([b, *sums.get(b, [0, 0, 0, {}])])
    # Days can be 23 or 25 hours across a DST change.
    b = _local_day(b + 26 * 3600) if local_days else b + size
  return out


def _scope(rows, series):
  return {
    "totals": _totals(rows),
    "agents": _group([r for r in rows if r.get("persona")], "persona"),
    "sources": _group(rows, "source"),
    "models": _group(rows, "model"),
    "errors": [{"ts": r["ts"], "model": r.get("model"),
                "status": r.get("status"), "error": r.get("error"),
                "persona": r.get("persona")}
               for r in rows if not r.get("ok", True)][-8:][::-1],
    "series": series,
  }


def _wall_series(rows):
  """Hourly buckets, or daily once the span exceeds 72 hours."""
  if not rows:
    return {"kind": "wall", "size": 3600, "points": []}
  size = 3600 if rows[-1]["ts"] - rows[0]["ts"] <= 72 * 3600 else 86400
  sums = {}
  for r in rows:
    _bucket(sums, _local_day(r["ts"]) if size == 86400 else int(r["ts"] // size) * size, r)
  return {"kind": "wall", "size": size, "points": _fill(sums, size, size == 86400)}


# A saved run made on another machine has no rows in this one's usage log, but its own
# experiment/llm_calls.jsonl records every call with its model and tokens, so its totals
# come from there. Only the run's own calls: a fork's file carries its parent's too.
_logged_usage = {}  # sim -> (mtime, _UsageTotals)


def _run_usage(sim):
  path = f"storage/{sim}/experiment/llm_calls.jsonl"
  if not SIM_NAME.match(sim or ""):
    return None
  try:
    mtime = os.path.getmtime(path)
  except OSError:
    return None
  hit = _logged_usage.get(sim)
  if hit and hit[0] == mtime:
    return hit[1]
  run = _UsageTotals()
  with open(path, encoding="utf-8") as f:
    for line in f:
      try:
        r = json.loads(line)
        ts = datetime.datetime.fromisoformat(r["recorded_at"]).timestamp()
      except (ValueError, KeyError, TypeError):
        continue
      if r.get("run") != sim:
        continue
      u = r.get("usage") or {}
      row = {"ts": ts, "kind": r.get("kind"), "provider": r.get("provider"), "model": r.get("model"),
             "in": u.get("input_tokens") or 0, "out": u.get("output_tokens") or 0,
             "cached": u.get("cached_tokens") or 0, "secs": u.get("seconds"),
             "ok": r.get("status") == "ok", "sim": sim, "persona": r.get("agent"),
             "source": r.get("source"), "step": r.get("step"), "error": r.get("error")}
      row["cost"] = _cost(row)
      run.add(row)
  _logged_usage[sim] = (mtime, run)
  return run


def dashboard_usage(request):
  sim = request.GET.get("sim") or (_read_json(STATE_FILE) or {}).get("sim_code")
  sec_per_step = (_read_json(f"storage/{sim}/reverie/meta.json", {}) or {}).get("sec_per_step") or 10
  now = time.time()
  midnight = _local_day(now)
  with _usage_lock:
    _usage_read()
    every, run = _usage["all"], _usage["runs"].get(sim)
    # A saved run being viewed: its own call log when that holds more than this machine saw of
    # it (a run made elsewhere, then resumed or interviewed here). The live run keeps to the
    # local log, so its growing call file isn't reread every poll.
    logged = _run_usage(sim) if request.GET.get("sim") else None
    if logged and (not run or logged.totals["calls"] > run.totals["calls"]):
      run = logged
    run = run or _UsageTotals()
    today_rows = [r for r in _usage["recent"] if r["ts"] >= midnight]
    recent = [r for r in _usage["recent"] if r["ts"] > now - 300]
    span = run.step_span
    game_hours = (span[1] - span[0] + 1) * sec_per_step / 3600 if span else 0
    ok_chat = list(_usage["latency"])
    ok_chat_sorted = sorted(ok_chat)
    return JsonResponse({
      "since": _usage["since"],
      "sim": sim,
      "run": dict(run.totals),
      "today": _totals(today_rows),
      "all": dict(every.totals),
      "last5": {**_totals(recent), "minutes": 5},
      "game_hours": game_hours,
      # Per-game-hour figures use step calls only.
      "steps": dict(run.step_totals),
      "latency": {
        "avg": sum(ok_chat) / len(ok_chat) if ok_chat else None,
        "p95": ok_chat_sorted[int(len(ok_chat_sorted) * 0.95)] if ok_chat else None,
        "n": len(ok_chat)},
      "scopes": {"run": run.scope(run.game_series(sec_per_step)),
                 "today": _scope(today_rows, _wall_series(today_rows)),
                 "all": every.scope(every.wall_series())},
      "unpriced": sorted(_usage["unpriced"], key=str),
      "prices": {k: list(v) for k, v in PRICES.items()},
    })


def dashboard_log(request):
  # Enough for several runs; the page groups them by run.
  return JsonResponse({"lines": _tail_lines(BACKEND_LOG, 2000, max_bytes=1024 * 1024)})


@dashboard_post
def dashboard_command(request):
  cmd = json.loads(request.body or "{}").get("cmd", "").strip()
  if not cmd:
    return JsonResponse({"error": "Type a command first."}, status=400)
  if _backend_status(_read_json(STATE_FILE)) not in ("idle", "running"):
    return JsonResponse({"error": "The simulation isn't running. Start one "
                                  "first."}, status=409)
  cmd_id = uuid.uuid4().hex[:10]
  os.makedirs(DASH_DIR, exist_ok=True)
  with open(CMD_FILE, "a") as f:
    f.write(json.dumps({"id": cmd_id, "cmd": cmd}) + "\n")
  log.info("dashboard command %s: %s", cmd_id, cmd)
  return JsonResponse({"id": cmd_id})


def _whisper_rows(item, state, known):
  """The rows that plan one whisper from the composer, or a ValueError saying
  what to fix. Times are game time; a run's clock only moves while it runs."""
  if not isinstance(item, dict):
    raise ValueError("it couldn't be read. Close this and try again.")
  names = state.get("persona_order", [])
  wanted = item.get("targets")
  wanted = wanted if isinstance(wanted, list) else []
  unknown = [str(n) for n in wanted if n not in names]
  if unknown:
    raise ValueError(f"{', '.join(unknown)} isn't in this run.")
  targets = [n for n in names if n in wanted]
  if not targets:
    raise ValueError("pick at least one person.")
  # One line: a whisper is stored as a single statement in an agent's memory.
  text = " ".join(str(item.get("text") or "").split())
  if not text:
    raise ValueError("write what they should hear.")
  if len(text) > WHISPER_MAX_CHARS:
    raise ValueError(f"keep it under {WHISPER_MAX_CHARS} characters.")

  at = item.get("at")
  if at is not None:
    try:
      due = datetime.datetime.fromisoformat(str(at))
    except ValueError:
      raise ValueError("pick a date and time.")
    # Game time has no time zone, and an aware time can't be compared with it.
    if due.tzinfo is not None:
      raise ValueError("pick a date and time.")
    now = datetime.datetime.strptime(state["curr_time"], whisper_plan.TIME_FORMAT)
    # The picker only goes down to the minute, so the current minute still counts.
    if due < now.replace(second=0):
      raise ValueError(f"that time has passed. The game clock is at "
                       f"{now.strftime('%B %d, %H:%M')}.")
    at = due.strftime(whisper_plan.TIME_FORMAT)

  rows = []
  replaces = item.get("replaces")
  if replaces:
    if known.get(str(replaces), {}).get("status") not in ("scheduled", "failed"):
      raise ValueError("the whisper you were editing has already started going "
                       "out. Close this and check the list.")
    del known[str(replaces)]  # A second draft can't replace it again.
    rows.append({"op": "cancel", "id": str(replaces)})
  rows.append({"op": "add", "id": uuid.uuid4().hex[:10], "text": text,
               "targets": targets, "at": at, "replaces": str(replaces) if replaces else None})
  return rows


def _live_state():
  """The state of the loaded run, or None when no run is loaded."""
  state = _read_json(STATE_FILE)
  return state if _backend_status(state) in ("idle", "running") else None


@dashboard_post
def dashboard_whispers(request):
  """Plans whispers for the live run, all of them or none. The simulation picks
  them up from the file, including in the middle of a run."""
  try:
    body = json.loads(request.body or "{}")
  except ValueError:
    body = None
  if not isinstance(body, dict):
    return JsonResponse({"error": "That request couldn't be read."}, status=400)
  state = _live_state()
  if not state:
    return JsonResponse({"error": "No run is loaded. Start one first; 0 steps "
                                  "is enough."}, status=409)
  sim = state["sim_code"]
  if body.get("sim") != sim:
    return JsonResponse({"error": f"The loaded run is now {sim}. Close this and "
                                  f"try again."}, status=409)
  items = body.get("whispers")
  if not items or not isinstance(items, list):
    return JsonResponse({"error": "Add a whisper first."}, status=400)
  known = {w["id"]: w for w in _whispers(sim)}
  rows = []
  for i, item in enumerate(items):
    try:
      rows += _whisper_rows(item, state, known)
    except ValueError as e:
      message = str(e)
      error = (f"Whisper {i + 1}: {message}" if len(items) > 1
               else message[0].upper() + message[1:])
      return JsonResponse({"error": error}, status=400)
  whisper_plan.append(whisper_plan.path_for(f"storage/{sim}"), rows)
  log.info("dashboard whispers for %s: %s", sim, rows)
  return JsonResponse({"whispers": _whispers(sim)})


@dashboard_post
def dashboard_whisper_cancel(request, whisper_id):
  """Stops a whisper that hasn't finished going out, or dismisses a failed one."""
  state = _live_state()
  if not state:
    return JsonResponse({"error": "No run is loaded."}, status=409)
  sim = state["sim_code"]
  whisper = next((w for w in _whispers(sim) if w["id"] == whisper_id), None)
  if not whisper:
    return JsonResponse({"error": "That whisper isn't in this run."}, status=404)
  if whisper["status"] == "sent":
    return JsonResponse({"error": "That whisper has already gone out."}, status=409)
  whisper_plan.append(whisper_plan.path_for(f"storage/{sim}"),
                      [{"op": "cancel", "id": whisper_id}])
  log.info("dashboard whisper %s cancelled for %s", whisper_id, sim)
  return JsonResponse({"whispers": _whispers(sim)})


DEFAULT_SETTINGS = {"autosave_steps": 360, "budget_usd": None,
                    "opinion_steps": 360}


# Same as reverie/backend_server/run_env.py. Git tracks prod-* runs only.
RUN_PREFIXES = {"staging": "stg-", "production": "prod-"}


def _run_env(utils_path=f"{BACKEND_DIR}/utils.py"):
  """run_env from the backend's utils.py, read as text rather than imported
  (it holds API keys). "staging" when it isn't set, matching run_env.py."""
  try:
    with open(utils_path) as f:
      m = re.search(r"""^run_env\s*=\s*["'](\w+)["']""", f.read(), re.M)
  except OSError:
    return "staging"
  return m.group(1) if m else "staging"


def _run_name(sim, env):
  """stg-<name> in staging, prod-<name> in production, matching
  run_env.run_name: a prefix from the other mode is replaced, not stacked."""
  for prefix in RUN_PREFIXES.values():
    if sim.startswith(prefix):
      sim = sim[len(prefix):]
      break
  return RUN_PREFIXES.get(env, RUN_PREFIXES["staging"]) + sim


def _settings():
  return {**DEFAULT_SETTINGS, **(_read_json(SETTINGS_FILE, {}) or {})}


def dashboard_settings(request):
  """GET returns the auto-save and spending-cap settings; POST updates them.
  The running simulation re-reads the file after every step."""
  if request.method != "POST":
    return JsonResponse(_settings())
  body = json.loads(request.body or "{}")
  new = _settings()
  if "autosave_steps" in body:
    try:
      steps = int(body["autosave_steps"] or 0)
    except (TypeError, ValueError):
      return JsonResponse({"error": "Auto-save needs a whole number of steps."}, status=400)
    if not 0 <= steps <= 100000:
      return JsonResponse({"error": "Auto-save must be between 0 (off) and 100000 steps."}, status=400)
    new["autosave_steps"] = steps
  if "opinion_steps" in body:
    try:
      steps = int(body["opinion_steps"] or 0)
    except (TypeError, ValueError):
      return JsonResponse({"error": "Stance readings need a whole number of steps."}, status=400)
    if not 0 <= steps <= 100000:
      return JsonResponse({"error": "Stance readings must be between 0 (off) and 100000 steps."}, status=400)
    new["opinion_steps"] = steps
  if "budget_usd" in body:
    raw = body["budget_usd"]
    if raw in (None, ""):
      new["budget_usd"] = None
    else:
      try:
        cap = float(raw)
      except (TypeError, ValueError):
        return JsonResponse({"error": "The spending cap needs to be a dollar amount."}, status=400)
      if not 0 < cap <= 10000:
        return JsonResponse({"error": "The spending cap must be more than $0 and at most $10,000."}, status=400)
      new["budget_usd"] = round(cap, 2)
  os.makedirs(DASH_DIR, exist_ok=True)
  tmp = SETTINGS_FILE + ".tmp"
  with open(tmp, "w") as f:
    json.dump(new, f)
  os.replace(tmp, SETTINGS_FILE)
  log.info("dashboard settings: %s", new)
  return JsonResponse(new)


@dashboard_post
def dashboard_launch(request):
  body = json.loads(request.body or "{}")
  fork, sim = body.get("fork", ""), body.get("sim", "").strip()
  history = body.get("history") or None
  if _backend_status(_read_json(STATE_FILE)) != "stopped":
    return JsonResponse({"error": "A simulation is already running. Finish "
                                  "it before starting another."}, status=409)
  if not os.path.exists(f"storage/{fork}/reverie/meta.json"):
    return JsonResponse({"error": f"No saved simulation named {fork}."},
                        status=400)
  if not SIM_NAME.match(sim):
    return JsonResponse({"error": "Use letters, numbers, - or _ for the new "
                                  "name."}, status=400)
  sim = _run_name(sim, _run_env())
  if os.path.exists(f"storage/{sim}"):
    return JsonResponse({"error": f"{sim} already exists. Pick a new name."},
                        status=400)
  allowed = [p.split("static_dirs/assets/")[1] for p in glob.glob(HISTORY_GLOB)]
  if history and history not in allowed:
    return JsonResponse({"error": "Unknown history file."}, status=400)
  try:
    run_steps = int(body.get("run_steps") or 0)
  except (TypeError, ValueError):
    return JsonResponse({"error": "Steps must be a whole number."}, status=400)
  if not 0 <= run_steps <= 100000:
    return JsonResponse({"error": "Steps must be between 0 and 100000."}, status=400)

  # Checked in the backend, which holds the key; a run without one only fails once it's loaded.
  key = _dashboard_llm("key", None, timeout=20) or {}
  if not key.get("ok"):
    return JsonResponse({"error": START_ERRORS.get(key.get("error"), "The API key couldn't be checked. Check utils.py and the connection.")}, status=400)

  args = [sys.executable, "-u", "reverie.py", fork, sim]
  if history:
    args += ["--history", history]
  if run_steps:
    args += ["--run", str(run_steps)]
  os.makedirs(f"{BACKEND_DIR}/logs", exist_ok=True)
  out = open(f"{BACKEND_DIR}/logs/reverie_console.log", "a")
  log_at = out.tell()  # where this run's output starts, for _start_error
  proc = subprocess.Popen(args, cwd=BACKEND_DIR, stdin=subprocess.DEVNULL,
                          stdout=out, stderr=subprocess.STDOUT,
                          start_new_session=True)
  # Reap it when it exits so a finished run doesn't linger as a zombie that
  # still looks alive to os.kill(pid, 0).
  threading.Thread(target=proc.wait, daemon=True).start()
  os.makedirs(DASH_DIR, exist_ok=True)
  with open(LAUNCH_FILE, "w") as f:
    json.dump({"pid": proc.pid, "fork": fork, "sim": sim, "history": history,
               "at": time.time(), "log_at": log_at}, f)
  log.info("launched reverie pid=%s fork=%s sim=%s history=%s run_steps=%s",
           proc.pid, fork, sim, history, run_steps)
  return JsonResponse({"pid": proc.pid, "sim": sim})


@dashboard_post
def dashboard_stop(request):
  """Ends a run that is still starting (loading, or stuck after an error): it has nothing to save yet.
  A loaded run is stopped with its own "fin" command instead, which saves it first."""
  launch = _read_json(LAUNCH_FILE, {})
  if _backend_status(_read_json(STATE_FILE)) != "starting":
    return JsonResponse({"error": "No run is starting."}, status=409)
  try:
    os.killpg(launch["pid"], signal.SIGTERM)  # its own session (start_new_session), so its children go too
  except (KeyError, OSError) as e:
    return JsonResponse({"error": f"Couldn't stop it: {e}"}, status=500)
  log.info("stopped starting run pid=%s sim=%s", launch.get("pid"), launch.get("sim"))
  return JsonResponse({"sim": launch.get("sim")})
