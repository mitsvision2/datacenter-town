"""
Room (arena) choice rules checked in CI (.github/workflows/ci.yml).
Run from the repo root: python scripts/ci/check_action_arena.py

A resident learns a building when they walk past it, before they know any
rooms in it. If the model later picks that building for an action, the room
prompt lists no rooms, the model answers "}", and the room parsed as "". The
address "the Ville:<building>:" is not on the map, and execute.py stopped the
run with a KeyError. This ended a long run at step 4,554 (Marcus, "having
dinner with family", the artist's co-living space).

These checks use the real datacenter town map and Marcus's real starting
spatial memory, with the LLM call stubbed out:

- An empty room answer in a building with no known rooms becomes a shared room
  that exists on the map, and the action address resolves to map tiles.
- The object step then falls back to "<random>" instead of raising a KeyError,
  and the "<random>" address execute.py builds is on the map too.
- A valid answer is kept, matched ignoring case and surrounding spaces.
- The fallback picks a shared room, not someone's room or a bathroom: Marcus
  must not land in Aisha Rahman's room, who lives in the co-living space.
- With no shared room, the fallback is the resident's own room, found from
  their living area rather than a last-name match.
"""
import contextlib
import io
import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BACKEND = os.path.join(ROOT, "reverie", "backend_server")
# The backend resolves its imports and map files relative to its directory,
# the way reverie.py is run.
os.chdir(BACKEND)
sys.path.insert(0, BACKEND)

from maze import Maze
from persona.cognitive_modules import plan
from persona.memory_structures.spatial_memory import MemoryTree
from persona.prompt_template import run_gpt_prompt
from persona.prompt_template.run_gpt_prompt import resolve_action_arena

PERSONA = os.path.join(ROOT, "environment", "frontend_server", "storage",
                       "base_the_ville_datacenter_n8", "personas",
                       "Marcus Williams", "bootstrap_memory")
WORLD = "the Ville"
COLIVING = "artist's co-living space"
HOME = "Williams family's house"

problems = []


def check(ok, message):
  if not ok:
    problems.append(message)


class FakeScratch:
  def __init__(self):
    with open(os.path.join(PERSONA, "scratch.json")) as f:
      saved = json.load(f)
    self.first_name = saved["first_name"]
    self.last_name = saved["last_name"]
    self.living_area = saved["living_area"]

  def get_str_name(self):
    return f"{self.first_name} {self.last_name}"


class FakePersona:
  def __init__(self):
    self.scratch = FakeScratch()
    self.name = self.scratch.get_str_name()
    self.s_mem = MemoryTree(os.path.join(PERSONA, "spatial_memory.json"))


with contextlib.redirect_stdout(io.StringIO()):
  maze = Maze("the_ville_datacenter")
marcus = FakePersona()

# Walking past the co-living space adds the building with no rooms known.
check(COLIVING not in marcus.s_mem.tree[WORLD],
      "Marcus should not know the co-living space at the start of the town")
marcus.s_mem.tree[WORLD][COLIVING] = {}


# -- The crash path, end to end -----------------------------------------------
def answer(text):
  def fake(prompt, gpt_param, repeat, fail_safe, validate, clean_up):
    return clean_up(text) if validate(text) else fail_safe
  return fake


real_generate = run_gpt_prompt.safe_generate_response
try:
  run_gpt_prompt.safe_generate_response = answer("}")
  with contextlib.redirect_stdout(io.StringIO()):
    arena = run_gpt_prompt.run_gpt_prompt_action_arena(
      "having dinner with family", marcus, maze, WORLD, COLIVING)[0]
finally:
  run_gpt_prompt.safe_generate_response = real_generate

address = f"{WORLD}:{COLIVING}:{arena}"
check(arena == "common room",
      f"empty answer should fall back to the shared common room, got {arena!r}")
check(address in maze.address_tiles,
      f"action address {address!r} is not on the map")

with contextlib.redirect_stdout(io.StringIO()):
  game_object = plan.generate_action_game_object(
    "having dinner with family", address, marcus, maze)
check(game_object == "<random>",
      f"unknown room should give a <random> object, got {game_object!r}")
# execute.py drops the last part of "<address>:<random>" and looks up the rest.
random_address = ":".join(f"{address}:{game_object}".split(":")[:-1])
check(random_address in maze.address_tiles,
      f"<random> address {random_address!r} is not on the map")


# -- Valid answers are kept ---------------------------------------------------
check(resolve_action_arena("kitchen", marcus, maze, WORLD, COLIVING)
      == "kitchen", "a valid room answer should be kept")
check(resolve_action_arena(" Kitchen ", marcus, maze, WORLD, COLIVING)
      == "kitchen", "a valid room should match ignoring case and spaces")
check(resolve_action_arena("main room", marcus, maze, WORLD, HOME)
      == "main room", "a valid room in the resident's home should be kept")


# -- Shared rooms first, never someone else's room ----------------------------
# On the real map the co-living space has shared rooms, so Marcus gets one,
# not Aisha Rahman's room or anyone's bathroom.
picked = resolve_action_arena("", marcus, maze, WORLD, COLIVING)
check("'s room" not in picked and "bathroom" not in picked,
      f"fallback should pick a shared room, got {picked!r}")


# -- With no shared room, the resident's own room -----------------------------
class OnlyBedrooms:
  """A sector with only bedrooms, where a Williams's room sorts first."""
  address_tiles = {
    f"{WORLD}:{COLIVING}:Latoya Williams's room": {(1, 1)},
    f"{WORLD}:{COLIVING}:Rajiv Patel's room": {(2, 2)},
  }

rajiv = FakePersona()
rajiv.scratch.first_name, rajiv.scratch.last_name = "Rajiv", "Patel"
rajiv.scratch.living_area = f"{WORLD}:{COLIVING}:Rajiv Patel's room"
picked = resolve_action_arena("", rajiv, OnlyBedrooms(), WORLD, COLIVING)
check(picked == "Rajiv Patel's room",
      f"fallback should prefer the resident's own room, got {picked!r}")

# Nothing on the map for the sector: leave the answer alone.
class NoRooms:
  address_tiles = {}

check(resolve_action_arena("kitchen", marcus, NoRooms(), WORLD, COLIVING)
      == "kitchen", "with no rooms on the map, the answer should be unchanged")


if problems:
  print("Room choice rules failed:")
  for p in problems:
    print(f"  - {p}")
  sys.exit(1)
print("Room choice rules: all checks passed")
