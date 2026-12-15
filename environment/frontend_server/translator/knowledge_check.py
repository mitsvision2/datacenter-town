"""Checks for the knowledge map's pure parts: python -m translator.knowledge_check (from frontend_server)."""
import os
import sys
import tempfile

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "frontend_server.settings")
django.setup()
from translator import dashboard as d  # noqa: E402

# Topic names leave out words most topics share and agents' names.
names = d._topic_words([[f"Maya likes the datacenter {w} {w}"] for w in
                        ("water", "jobs", "noise", "taxes", "power", "traffic", "farms", "schools")], ["Maya Okonkwo"])
assert all("datacenter" not in n and "maya" not in n for n in names), names
assert names[0].startswith("water"), names

# A reading counts once per text, however many of that text's nodes it cites.
nodes = {"A": {"n1": {"description": "same"}, "n2": {"description": "same"}, "n3": {"description": "other"}}}
c = d._cited_counts([{"name": "A", "evidence": ["n1", "n2"]}, {"name": "A", "evidence": ["n1", "n3", "gone"]}], nodes)
assert c[("A", "same")] == 2 and c[("A", "other")] == 1, c

# The cache key changes when a memory file does.
cwd = os.getcwd()
with tempfile.TemporaryDirectory() as tmp:
  os.chdir(tmp)
  path = "storage/run/personas/A/bootstrap_memory/associative_memory/nodes.json"
  os.makedirs(os.path.dirname(path))
  open(path, "w").write("{}")
  before = d._knowledge_sig("run", ["A"])
  os.utime(path, (1, 1))
  assert d._knowledge_sig("run", ["A"]) != before
  os.chdir(cwd)
# Lens poles parse or are refused.
import importlib.util  # noqa: E402
import numpy as np  # noqa: E402
assert d._parse_pole("topic:3") == ("topic", 3) and d._parse_pole("topic:-1") == ("topic", -1)
assert d._parse_pole("point:Maya Okonkwo|node_5") == ("point", "Maya Okonkwo", "node_5")
assert d._parse_pole("text: water use ") == ("text", "water use")
assert all(d._parse_pole(s) is None for s in ("", "topic:x", "point:nobar", "text:", "other:1"))
assert d._parse_pole("points:A|n1,B|n2") == ("points", [("A", "n1"), ("B", "n2")])
assert d._parse_pole("points:") is None and d._parse_pole("points:A|") is None
# The Lens: several memories score as their mean direction; a topic as its members'; nothing on the map is None.
x = np.array([[1.0, 0.0], [0.0, 1.0], [0.6, 0.8]])
pts = [{"topic": 0}, {"topic": 0}, {"topic": 1}]
index = {("A", "n1"): 0, ("B", "n2"): 1, ("C", "n3"): 2}
v = d._pole_vector(x, pts, index, ("points", [("A", "n1"), ("B", "n2"), ("Z", "gone")]))
assert np.allclose(v, [2 ** -0.5, 2 ** -0.5]) and np.allclose(d._pole_vector(x, pts, index, ("topic", 0)), v)
assert np.allclose(d._pole_vector(x, pts, index, ("point", "C", "n3")), [0.6, 0.8])
assert d._pole_vector(x, pts, index, ("points", [("Z", "gone")])) is None and d._pole_vector(x, pts, index, ("topic", 9)) is None
# Scores line up with a points list only while the map is the same build and length.
a1 = {"params": {"built": "t1"}, "points": [1, 2]}
assert d._order_sig(a1) == d._order_sig({"params": {"built": "t1"}, "points": [3, 4]})
assert d._order_sig(a1) != d._order_sig({"params": {"built": "t2"}, "points": [1, 2]}) != d._order_sig({"params": {"built": "t1"}, "points": [1]})
assert d._cited("see [2] and [1, 3], again [2], not [9]", 5) == [2, 1, 3]

# The model script's backend choice: forced by DASH_LLM, else Ollama only when it answers.
spec = importlib.util.spec_from_file_location("dashboard_llm", os.path.join(d.BACKEND_DIR, d.LLM_SCRIPT))
llm = importlib.util.module_from_spec(spec)
real_stdout = sys.stdout
spec.loader.exec_module(llm)
sys.stdout = real_stdout  # the script points stdout at stderr on import
os.environ.pop("DASH_LLM", None)
assert llm.backend(up=lambda: False) == "openai" and llm.backend(up=lambda: True) == "ollama"
os.environ["DASH_LLM"] = "openai"
assert llm.backend(up=lambda: True) == "openai"
os.environ.pop("DASH_LLM")
print("knowledge checks pass")

# Focus scales its layout to the subset, and caches a set whatever order its keys come in.
assert d._focus_scale(40) == (5, 5) and d._focus_scale(300) == (15, 7) and d._focus_scale(4000) == (15, 100)
assert d._focus_key("s", [1], "saved", [("n1", "A"), ("n2", "B")]) == d._focus_key("s", [1], "saved", [("n2", "B"), ("n1", "A")])
assert d._focus_key("s", [1], "saved", [("n1", "A")]) != d._focus_key("s", [1], "local", [("n1", "A")])
print("focus checks pass")
