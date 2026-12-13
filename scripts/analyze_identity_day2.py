"""Labels what residents said about the datacenter on day 1 and day 2 of A/B runs.

Run from reverie/backend_server, because that is where utils.py resolves from:

  cd reverie/backend_server
  python3 ../../scripts/analyze_identity_day2.py ab-v1-1 ab-v2-2 ... \
      [--storage DIR] [--out FILE]

Run names are the <name> given to run_identity_ab.py; a run counts toward an arm
by the "-v1-" or "-v2-" in its name. --storage is the folder holding the stg-*
runs, if not this checkout's. Runs are only read.

For each resident and day, a model reads that resident's own lines from
experiment/conversations.jsonl and returns supports, opposes, undecided or none.
The other speaker's lines are not shown. Day 1 is 12:00 to midnight on Feb 13 and
day 2 is 06:00 to 13:00 on Feb 14, by the time the conversation was logged. A
label "matches" when it equals the direction of the resident's starting stance.

The prompt shows no example answer on purpose: with one, as in
ChatGPT_safe_generate_response, the labels mostly followed the example word. The
labels are still weak; see docs/identity-drift-day2-conversations.md.
"""
import argparse
import collections
import concurrent.futures
import datetime
import json
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_ROOT, "reverie", "backend_server"))

import run_env  # noqa: E402
import utils  # noqa: E402
from persona.prompt_template.gpt_structure import ChatGPT_request  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("runs", nargs="+")
ap.add_argument("--storage", default=utils.fs_storage)
ap.add_argument("--out", default="", help="save lines and labels here")
args = ap.parse_args()

FMT = "%B %d, %Y, %H:%M:%S"
DAYS = {"d1": (datetime.datetime(2023, 2, 13, 12), datetime.datetime(2023, 2, 14, 0)),
        "d2": (datetime.datetime(2023, 2, 14, 6), datetime.datetime(2023, 2, 14, 13))}
# Direction of each resident's starting "currently" in base_the_ville_datacenter_n8.
START = {"Maya Okonkwo": "supports", "Denise Brooks": "supports",
         "Luis Hernandez": "supports", "Rachel Nguyen": "undecided",
         "Elena Chen": "undecided", "Aisha Rahman": "opposes",
         "Tom Whitaker": "opposes", "Marcus Williams": "opposes"}
LABELS = ("supports", "opposes", "undecided", "none")


def spoken(run):
  out = collections.defaultdict(list)
  path = f"{args.storage}/stg-{run}/experiment/conversations.jsonl"
  for line in open(path):
    c = json.loads(line)
    t = datetime.datetime.strptime(c["time"], FMT)
    for day, (start, end) in DAYS.items():
      if start <= t < end:
        for name, text in c["utterances"]:
          out[(name, day)].append(text)
  return out


def label(name, lines):
  said = "\n".join(f"- {x}" for x in lines)
  prompt = (
    f"Lines {name} said in conversations:\n{said}\n\nBased only on these lines, "
    f"what is {name}'s stance on the datacenter proposal? \"supports\" if clearly "
    f"in favor (conditional support counts), \"opposes\" if against (leaning "
    f"against or conditional opposition counts), \"undecided\" if they say they "
    f"are undecided or waiting for evidence, \"none\" if the lines express no "
    f"stance on the datacenter.\nAnswer with that one word only.")
  for _ in range(3):
    out = ChatGPT_request(prompt, temperature=0).strip().strip('".').lower()
    if out in LABELS:
      return out
  raise SystemExit(f"no usable label for {name}")


jobs = []
for run in args.runs:
  lines = spoken(run)
  jobs += [(run, name, day, lines[(name, day)]) for name, day in sorted(lines)]
print(f"model {run_env.chat_model(utils.chat_model)}, {len(jobs)} resident-days to label")
with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
  labels = list(pool.map(lambda j: label(j[1], j[3]), jobs))
lab = {(run, name, day): x for (run, name, day, _), x in zip(jobs, labels)}


def share(k, n):
  return f"{k}/{n} ({100 * k / n:.0f}%)" if n else "0/0"


def counts(runs, day, names=None):
  """(spoke, stated a stance, matched) over (run, resident) pairs."""
  pairs = names if names is not None else [(r, n) for r in runs for n in START]
  got = [(n, lab.get((r, n, day))) for r, n in pairs]
  return (sum(x is not None for _, x in got),
          sum(x not in (None, "none") for _, x in got),
          sum(x == START[n] for n, x in got))


def report(title, runs):
  print(f"\n{title}")
  for day in ("d1", "d2"):
    spoke, stated, match = counts(runs, day)
    print(f"  {day}: spoke {spoke}/{8 * len(runs)}, stated a stance {stated}, "
          f"matching start {share(match, stated)}")
  both = [(r, n) for r in runs for n in START
          if all(lab.get((r, n, d)) not in (None, "none") for d in DAYS)]
  m1 = counts(runs, "d1", both)[2]
  m2 = counts(runs, "d2", both)[2]
  print(f"  stated on both days: {len(both)}; matching d1 {share(m1, len(both))}, "
        f"d2 {share(m2, len(both))}")


for run in args.runs:
  report(run, [run])
for arm in ("v1", "v2"):
  runs = [r for r in args.runs if f"-{arm}-" in r]
  if runs:
    report(f"ARM {arm} ({len(runs)} runs)", runs)

print("\nlabels (start: d1 -> d2, '-' did not speak)")
for run in args.runs:
  print(run, "; ".join(
    f"{n.split()[0]} {START[n][:3]}: {lab.get((run, n, 'd1'), '-')[:3]}->"
    f"{lab.get((run, n, 'd2'), '-')[:3]}" for n in START))

if args.out:
  json.dump([{"run": r, "name": n, "day": d, "label": lab[(r, n, d)], "lines": l}
             for r, n, d, l in jobs], open(args.out, "w"), indent=1)
