"""Index which memories each agent recalled, and what it wrote next, from a run's cognition trace.

The dashboard's whisper trace reads this to follow a whisper past its own memory: a memory
recalled while an agent planned, talked or reflected, and the memory that came of it.

One row per scored retrieval (retrieve.py's new_retrieve, logged as "scored_retrieve"):

  {"step", "time", "agent", "focal": what it was recalled for, "ids": the memories picked,
   "made": the agent's next memory that isn't a perceived event, within an hour of game time, or null}

"made" is by order, not by any link the simulation records: the plan, chat or thought an agent
writes next is what that recall went into (a day's plan right after planning, the chat at the end
of a conversation). Reflections already list their sources in their filling, so they need no
guess; for the rest this is the best the trace shows. Written to experiment/recalls.jsonl and
noted in experiment/REBUILT.txt; the simulation never reads it.

  python scripts/index_recalls.py ~/Downloads/cognition-002.jsonl environment/frontend_server/storage/<run>
"""
import argparse
import json
import os

WINDOW = 360  # steps: an hour at 10 s a step


def main(trace, run):
  out = f"{run}/experiment/recalls.jsonl"
  rows, pending = [], {}  # agent -> rows still waiting for what they made
  with open(trace, encoding="utf-8") as f:
    for line in f:
      # Cheap skip; the trace is gigabytes.
      if '"scored_retrieve"' not in line and '"memory_write"' not in line:
        continue
      r = json.loads(line)
      agent, step = r.get("agent"), r.get("step", 0)
      if r.get("phase") == "scored_retrieve":
        row = {"step": step, "time": r.get("simulation_time"), "agent": agent,
               "focal": (r.get("inputs") or {}).get("focal_point"),
               "ids": (r.get("outputs") or {}).get("selected_ids") or [], "made": None}
        rows.append(row)
        pending.setdefault(agent, []).append(row)
      elif r.get("phase") == "memory_write":
        m = (r.get("outputs") or {}).get("memory") or {}
        if m.get("type") == "event" or not m.get("id"):
          continue
        for row in pending.pop(agent, []):
          if step - row["step"] <= WINDOW:
            row["made"] = m["id"]
  with open(out, "w", encoding="utf-8") as f:
    f.writelines(json.dumps(x, ensure_ascii=False) + "\n" for x in rows)
  note = (f"recalls.jsonl: {len(rows)} scored retrievals from {os.path.basename(trace)}, "
          f"{sum(1 for x in rows if x['made'])} with the memory written next; \"made\" is by order, not a recorded link.")
  with open(f"{run}/experiment/REBUILT.txt", "a", encoding="utf-8") as f:
    f.write(f"Indexed by scripts/index_recalls.py, not written by the simulation: {note}\n")
  print(note)


if __name__ == "__main__":
  ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
  ap.add_argument("trace", help="the run's cognition trace (cognition-*.jsonl)")
  ap.add_argument("run", help="the saved run's folder under storage/")
  a = ap.parse_args()
  main(a.trace, a.run)
