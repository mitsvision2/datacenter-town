"""Model calls the dashboard needs, run as a child process so the dashboard never
imports utils.py or holds an API key (see translator/dashboard.py, _is_reflection's note).

  python dashboard_llm.py embed  < ["text", ...]          -> [[float, ...], ...]
  python dashboard_llm.py label  < [["memory", ...], ...] -> ["topic name", ...]
  python dashboard_llm.py name_topics < [["memory", ...], ...] -> ["topic name", ...] (Ollama when it's up, like ask)
  python dashboard_llm.py question < ["stance_question"]   -> [[float, ...]] (the probe's question)
  python dashboard_llm.py argue  < ["memory", ...]          -> ["pro" | "against" | "neutral" | null, ...]
  python dashboard_llm.py backend < null                    -> "ollama" | "openai"
  python dashboard_llm.py local_embed < ["text", ...]       -> [[float, ...], ...] (Ollama's space, not the memories' saved one)
  python dashboard_llm.py ask < {"question", "memories"}    -> {"answer", "backend"}
  python dashboard_llm.py key < null                        -> {"ok": true} | {"ok": false, "error": "<exception class>"}

DASH_LLM picks who answers ask and name_topics: "ollama", "openai", or "auto" (the default: Ollama when it's running
on this machine). embed, label, question and argue always use OpenAI: embed's vectors must match the
memories' saved ones, and label and argue are priced by its models.

Run from reverie/backend_server. Calls go through llm.client, so they are priced and
logged in logs/api_usage.jsonl like the simulation's own, and use its embedding model,
which is what makes a search's vector comparable to the memories' saved ones.
"""
import json
import os
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# The backend's logging writes to stdout, and its handlers take hold of it on import: only the
# answer may go there, so everything else is pointed at stderr before anything is imported.
_answer, sys.stdout = sys.stdout, sys.stderr

OLLAMA = "http://localhost:11434"
# DASH_EMBED picks the local embedding model (nomic-embed-text, mxbai-embed-large, embeddinggemma; ollama pull it first).
OLLAMA_EMBED, OLLAMA_CHAT = os.environ.get("DASH_EMBED", "nomic-embed-text"), "mistral"


def chat_completion(*a, **k):  # imported only when OpenAI is asked, so the local backend works without a key
  from llm.client import chat_completion as f
  return f(*a, **k)


def get_embedding_vector(text):
  from llm.client import get_embedding_vector as f
  return f(text)


def _ollama(path, body, timeout):
  req = urllib.request.Request(OLLAMA + path, json.dumps(body).encode(), {"Content-Type": "application/json"})
  with urllib.request.urlopen(req, timeout=timeout) as r:
    return json.load(r)


def ollama_up(timeout=0.5):
  try:
    with urllib.request.urlopen(OLLAMA + "/api/tags", timeout=timeout):
      return True
  except OSError:
    return False


def backend(_=None, up=ollama_up):
  want = os.environ.get("DASH_LLM", "auto")
  if want in ("ollama", "openai"):
    return want
  return "ollama" if up() else "openai"

EMBED_THREADS = 8  # ~2,900 memories in a couple of minutes, well under the API's rate limit

LABEL_PROMPT = (
  "Below are memories from residents of a small town, all grouped together because they "
  "are about the same thing, with the words that most set them apart from other groups. Name what they share "
  "in 1 to 3 plain words, as a short topic label (for example: Water use). Reply with the label only.\n\n{memories}")

NAME_PROMPT = (
  "Each numbered group below holds memories from residents of a small town, grouped because they are about "
  "the same thing, with the key words that most set it apart from the other groups. Name what each group shares in 1 to 3 plain words, as a short topic label (for example: "
  "Water use, Local hiring, Forum prep). Name what the memories are about, not who is in them. Make the labels tell "
  "the groups apart. Reply with one heading per line, "
  "numbered the same, and nothing else.\n\n{groups}")

SHORTEN_PROMPT = (
  "Shorten each numbered topic label to one to three words, like a tag: keep what it is about, drop filler such as "
  "'discussions', 'community', 'datacenter proposal' unless it is the point. Use whole words, no abbreviations. "
  "Each must differ from the others. "
  "Reply with the short labels, numbered the same, and nothing else.\n\n{labels}")


def embed(texts):
  with ThreadPoolExecutor(EMBED_THREADS) as pool:
    return list(pool.map(get_embedding_vector, texts))


def _heading(name):
  # The first line, less any "(...)" aside, cut to five words: the model doesn't always keep to the brief.
  line = re.sub(r"\s*\(.*?(\)|$)", "", (name or "").strip().split("\n")[0]).strip().strip('"*').strip(".")
  line = re.split(r"[,;:]| - ", line)[0]  # "Community Concerns, particularly..." -> "Community Concerns"
  words = line.split()[:5]
  while words and words[-1].lower() in ("and", "or", "of", "in", "for", "the", "with", "to", "on", "about", "&"):
    words.pop()
  return " ".join(words)


def _group(g, n=12, cut=200):
  # A group is its memories, or {"words": its telling words, "memories": [...]} (BERTopic's way: words and examples).
  g = g if isinstance(g, dict) else {"words": "", "memories": g}
  return (f"Key words: {g['words']}\n" if g.get("words") else "") + "\n".join(f"- {m[:cut]}" for m in g["memories"][:n])


def label(groups):
  def one(memories):
    text = _group(memories)
    return _heading(chat_completion([{"role": "user", "content": LABEL_PROMPT.format(memories=text)}],
                                    temperature=0, max_tokens=20))
  with ThreadPoolExecutor(EMBED_THREADS) as pool:
    return list(pool.map(one, groups))


NAME_PER_CALL = 15  # topics per Ollama call: six short samples each stays well inside its 8k context


def name_topics(groups):
  # The map's and Focus's topics: named by whoever answers ask (Mistral when Ollama runs), so naming costs nothing.
  if backend() == "openai":
    return label(groups)
  # Many topics a call: Ollama runs calls one at a time, so this is ~2x faster than a call each, and
  # seeing the groups together makes the names tell them apart.
  out = []
  for at in range(0, len(groups), NAME_PER_CALL):
    chunk = groups[at:at + NAME_PER_CALL]
    text = "\n\n".join(f"{i + 1}.\n" + _group(g, 6, 120) for i, g in enumerate(chunk))
    # A lone group gets the one-topic prompt: asked for a numbered list of one, Mistral invents more groups.
    prompt = LABEL_PROMPT.format(memories=text[3:]) if len(chunk) == 1 else NAME_PROMPT.format(groups=text)
    reply = _ollama("/api/chat", {"model": OLLAMA_CHAT, "stream": False, "options": {"temperature": 0, "num_ctx": 8192},
                                  "messages": [{"role": "user", "content": prompt}]}, timeout=80)["message"]["content"]
    if len(chunk) == 1:
      out.append(_heading(reply))
      continue
    names = [_numbered(reply, cut=False).get(i, "") for i in range(len(chunk))]
    # Mistral writes headings, not the short tags asked for; asked only to shorten its own, it does.
    short = _numbered(_ollama("/api/chat", {"model": OLLAMA_CHAT, "stream": False, "options": {"temperature": 0, "num_ctx": 8192},
                                            "messages": [{"role": "user", "content": SHORTEN_PROMPT.format(labels="\n".join(
                                              f"{i + 1}. {n}" for i, n in enumerate(names)))}]}, timeout=80)["message"]["content"])
    out += [short.get(i) or n for i, n in enumerate(names)]  # a missing name sends the dashboard back to words
  return out


def _numbered(reply, cut=True):
  got = {}
  for line in reply.splitlines():
    n, _, name = line.strip().partition(".")
    if n.isdigit():
      got[int(n) - 1] = _heading(name) if cut else name.strip()
  return got


def question(_):
  # The question the stance probe embeds to pick a reading's memories (opinion_probe.py).
  from persona.prompt_template.run_gpt_prompt import STANCE_QUESTION
  return embed([STANCE_QUESTION])


ARGUE_PROMPT = (
  "Each numbered line is a memory of a resident of a small town where a datacenter has been "
  "proposed. For each, say whether the memory itself argues for building the datacenter (pro), "
  "against it (against), or neither (neutral). Reply with one word per line, numbered the same, "
  "and nothing else.\n\n{memories}")
ARGUE_PER_CALL = 20
ARGUE_WORDS = {"pro", "against", "neutral"}


def argue(texts):
  def one(batch):
    lines = "\n".join(f"{i + 1}. {t[:300]}" for i, t in enumerate(batch))
    reply = chat_completion([{"role": "user", "content": ARGUE_PROMPT.format(memories=lines)}],
                            model="gpt-4o-mini", temperature=0, max_tokens=8 * len(batch))
    got = {}
    for line in (reply or "").splitlines():
      n, _, word = line.partition(".")
      if n.strip().isdigit():
        got[int(n) - 1] = word.strip().lower()
    return [got.get(i) if got.get(i) in ARGUE_WORDS else None for i in range(len(batch))]
  batches = [texts[i:i + ARGUE_PER_CALL] for i in range(0, len(texts), ARGUE_PER_CALL)]
  with ThreadPoolExecutor(EMBED_THREADS) as pool:
    return [a for b in pool.map(one, batches) for a in b]


LOCAL_BATCH = 64


def local_embed(texts):
  if os.environ.get("DASH_LLM") == "openai":
    raise SystemExit("local embedding is off (DASH_LLM=openai)")
  out = []
  for i in range(0, len(texts), LOCAL_BATCH):
    out += _ollama("/api/embed", {"model": OLLAMA_EMBED, "input": texts[i:i + LOCAL_BATCH]}, timeout=600)["embeddings"]
  return out


ASK_PROMPT = (
  "Below are numbered memories of residents of a small town where a datacenter has been proposed. "
  "{question}\n\nAnswer in at most 5 sentences about the patterns you see across these memories, "
  "not any single one. Cite the memories that show each point by their number in brackets, like [3]. "
  "Use only what the memories say.\n\n{memories}")


def ask(item):
  lines = "\n".join(f"[{i + 1}] {m[:300]}" for i, m in enumerate(item["memories"]))
  messages = [{"role": "user", "content": ASK_PROMPT.format(question=item["question"], memories=lines)}]
  who = backend()
  if who == "ollama":
    reply = _ollama("/api/chat", {"model": OLLAMA_CHAT, "messages": messages, "stream": False,
                                  "options": {"temperature": 0}}, timeout=300)["message"]["content"]
  else:
    reply = chat_completion(messages, temperature=0, max_tokens=400)
  if not reply:
    raise SystemExit("no answer")
  return {"answer": reply.strip(), "backend": who}


def key(_):
  """Whether the simulation's embedding key works, before a run is started: listing models is free and not logged."""
  try:
    from llm import client as c  # imports utils.py, which may be missing or broken
    g = vars(c)
    compat = g.get("embedding_provider", "openai").lower() == "openai_compatible"
    c._openai_client(base_url=g.get("openai_compatible_base_url") or None if compat else None,
                     api_key=(g.get("openai_compatible_api_key") if compat else None) or g.get("openai_api_key")).models.list()
    return {"ok": True}
  except Exception as e:  # the class only: the message can quote part of the key
    return {"ok": False, "error": type(e).__name__}


if __name__ == "__main__":
  job, items = sys.argv[1], json.load(sys.stdin)
  jobs = {"embed": embed, "label": label, "question": question, "argue": argue,
          "backend": backend, "local_embed": local_embed, "ask": ask, "name_topics": name_topics, "key": key}
  json.dump(jobs[job](items), _answer)
