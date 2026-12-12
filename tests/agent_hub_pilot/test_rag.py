"""Compare the repository candidate with the real local bridge on an isolated synthetic corpus."""
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from statistics import median
import subprocess
import sys
import unittest
from tempfile import mkdtemp
from time import perf_counter_ns
from uuid import uuid4

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
if not __package__:
    sys.path[:0] = [str(REPO), str(REPO / "src")]

from memory_palace_p1.store.core_store import CoreMemoryStore
from phase2.runtime.context_filter import INDEX_META_NAME, build_pointer_index
from phase2.runtime.incremental_index import sync_incremental_index
from phase2.runtime.search_bridge import search
from phase2.runtime.snapshot import current_snapshot

RUN_ID = "pilot-t3-eval-run"
DAILY = ("好累啊", "摸摸头", "在干嘛", "看看屏幕", "饿了", "哈哈", "晚安", "帮我看看", "卡住了", "无聊")
# Each positive control has a unique marker in the source, absent from the query.
CONTROLS = {
    "之前推荐过的像素瓦片工坊 PixelTileStudio 自动拼图工具是什么？":
        ("FIXTURE_ALPHA", "像素瓦片工坊 PixelTileStudio 是自动拼图工具。", ("PixelTileStudio", "拼图")),
    "Coopanion 0.2.27 的内置形象测试桌宠有哪些配色？":
        ("FIXTURE_BETA", "Coopanion 0.2.27 的内置形象测试桌宠有绿色和紫色两种配色。", ("测试桌宠", "0.2.27")),
    "宏村明信片里提到的白墙黑瓦、月沼是什么？":
        ("FIXTURE_GAMMA", "宏村明信片提到的白墙黑瓦、月沼都是景物。", ("宏村", "月沼")),
}


def build_fixture(work):
    runs, corpus, store = work / "synthetic-runs", work / "corpus", work / "index"
    anchors = {}
    # Hard negatives really occur in the corpus. No-match shortcuts would mask false positives.
    texts = [*DAILY, *(f"{marker} {text}" for marker, text, _ in CONTROLS.values())]
    for day, text in enumerate(texts, 1):
        run_id = f"r-209901{day:02d}-010000-test"
        folder = runs / run_id
        folder.mkdir(parents=True)
        event = {
            "type": "qq.message", "source": "qqbot", "origin": "external",
            "senderKey": "private:fixture-peer", "ts": f"2099-01-{day:02d}T01:00:00Z",
            "cursor": day, "text": text,
        }
        with (folder / "events.jsonl").open("x", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")
        if text.startswith("FIXTURE_"):
            anchors[text.split()[0]] = (run_id, f"{run_id}/events.jsonl", 1)
    result = sync_incremental_index(runs, corpus, store)
    if result["status"] != "rebuilt":
        raise AssertionError(f"Failed to publish fresh synthetic fixture: {result['status']}")
    return store, corpus / "messages.jsonl", anchors


def emit(data):
    print(json.dumps(data, ensure_ascii=False), flush=True)


# perf_counter_ns uses a common clock across processes on the Windows pilot.
_MEASURE = """\
from time import perf_counter_ns
entry = perf_counter_ns()
import json
import sys
from phase2.runtime.search_bridge import search
loaded = perf_counter_ns()
request = json.load(sys.stdin)
ready = perf_counter_ns()
result = search(request)
done = perf_counter_ns()
print(json.dumps([result, entry, loaded, ready, done]))
"""


def timed_search(request, env):
    payload = json.dumps(request)
    command = [sys.executable, "-B", "-c", _MEASURE]
    start = perf_counter_ns()
    child = subprocess.run(command, input=payload, capture_output=True, check=True,
                           cwd=REPO, env=env, encoding="utf-8", timeout=30)
    end = perf_counter_ns()
    result, entry, loaded, ready, done = json.loads(child.stdout)
    return result, {
        "launch_to_entry_ms": (entry - start) / 1e6,
        "imports_ms": (loaded - entry) / 1e6,
        "input_ms": (ready - loaded) / 1e6,
        "search_ms": (done - ready) / 1e6,
        "output_and_exit_ms": (end - done) / 1e6,
        "total_ms": (end - start) / 1e6,
    }


def plain_path(path):
    for location in (*reversed(path.parents), path):
        info = location.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise RuntimeError(f"Refusing reparse point: {location}")
    return info


def manifest(store, corpus):
    result = {}

    def walk(directory):
        yield directory
        for path in sorted(directory.iterdir()):
            info = plain_path(path)
            if stat.S_ISDIR(info.st_mode):
                yield from walk(path)
            elif stat.S_ISREG(info.st_mode):
                yield path
            else:
                raise RuntimeError(f"Unexpected filesystem entry: {path}")

    for path in [*walk(store), *walk(corpus.parent), *walk(store.parent / "synthetic-runs")]:
        info = plain_path(path)
        if stat.S_ISDIR(info.st_mode):
            result[str(path)] = {"kind": "directory", "mtime_ns": info.st_mtime_ns}
            continue
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"Expected a regular file: {path}")
        with path.open("rb") as stream:
            digest = sha256()
            while block := stream.read(1024 * 1024):
                digest.update(block)
        current = plain_path(path)
        fingerprint = (info.st_size, info.st_mtime_ns, info.st_ino)
        if fingerprint != (current.st_size, current.st_mtime_ns, current.st_ino):
            raise RuntimeError(f"File changed while hashing: {path}")
        result[str(path)] = {"kind": "file", "size": info.st_size,
                             "mtime_ns": info.st_mtime_ns, "sha256": digest.hexdigest()}
    return result


def save_manifest(work, stage, data):
    path = work / f"t3-manifest-{stage}.json"
    payload = json.dumps(data, sort_keys=True, indent=2, ensure_ascii=False).encode("utf-8")
    with path.open("xb") as stream:
        stream.write(payload)
    emit({"manifest_stage": stage, "path": str(path), "sha256": sha256(payload).hexdigest(),
          "files": sum(entry["kind"] == "file" for entry in data.values()),
          "directories": sum(entry["kind"] == "directory" for entry in data.values())})


class ShortQueryRegression(unittest.TestCase):
    """Share one immutable fixture, but report each query as its own regression."""

    @classmethod
    def setUpClass(cls):
        cls.work = Path(mkdtemp(prefix="mp-pilot-rag-", dir=os.environ.get("AH_PILOT_WORK"))).resolve()
        plain_path(cls.work)
        nonce = uuid4().hex
        with (cls.work / "fixture-id").open("x", encoding="ascii") as stream:
            stream.write(nonce)
        cls.store, cls.corpus, cls.anchors = build_fixture(cls.work)
        cls.before = manifest(cls.store, cls.corpus)
        save_manifest(cls.work, "before", cls.before)
        cls.settings = {
            "max_injection_chars": 1500, "recent_window_turns": 10, "prune_chunk_size": 6,
            "relevance_threshold": 6, "top_k": 3, "timeout_ms": 1500,
            "always_prune": True, "enabled": True, "startup_incremental_index": False,
        }
        # Resolve once for the independent export checks. Both clients still get logical roots.
        snap = current_snapshot(cls.store, cls.corpus.parent)
        if snap is None:
            raise AssertionError("Expected a published snapshot")
        cls.index = build_pointer_index(snap.index / INDEX_META_NAME, snap.data / "messages.jsonl")
        cls.memories = CoreMemoryStore(snap.index).list_all()
        cls.by_id = {item.memory_id: item for item in cls.memories}
        cls.queries = [*DAILY, *CONTROLS]
        env = {key: os.environ[key] for key in ("PATH", "SystemRoot", "PATHEXT") if key in os.environ}
        env.update(TEMP=str(cls.work), TMP=str(cls.work), LOCALAPPDATA=str(cls.work),
                   PYTHONPATH=os.pathsep.join((str(REPO / "src"), str(REPO))),
                   PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        cls.env = env
        cls.timings = []
        cls.hook = subprocess.run(
            ["node", str(HERE / "run_rag_hook.mts")],
            cwd=cls.work, env=env,
            input=json.dumps({"queries": cls.queries, "runId": RUN_ID, "nonce": nonce}),
            encoding="utf-8", capture_output=True, timeout=60,
        )

    @classmethod
    def tearDownClass(cls):
        after = manifest(cls.store, cls.corpus)
        save_manifest(cls.work, "after", after)
        emit({"read_only_manifest_equal": cls.before == after})
        if cls.timings:
            emit({"cold_python_samples": len(cls.timings), "medians": {
                key: round(median(row[key] for row in cls.timings), 3) for key in cls.timings[0]
            }})
        if cls.before != after:
            raise AssertionError("Synthetic store or provenance corpus changed")

    def setUp(self):
        self.assertEqual(self.store, self.work / "index")
        self.assertEqual(self.corpus, self.work / "corpus" / "messages.jsonl")
        self.assertEqual(self.hook.returncode, 0, self.hook.stderr)
        hook_rows = json.loads(self.hook.stdout)
        self.assertEqual([row["query"] for row in hook_rows], self.queries)
        self.host = {row["query"]: row for row in hook_rows}
        config = json.loads((self.work / "hook.json").read_text(encoding="utf-8"))
        self.assertEqual(Path(config.pop("repo_root")), REPO)
        self.assertEqual(Path(config.pop("store_root")), self.store)
        self.assertEqual(Path(config.pop("corpus_messages_path")), self.corpus)
        self.assertEqual(config, {**self.settings, "python_exe": "python"})
        self.assertFalse(any(RUN_ID in item.run_ids for item in self.index.memories.values()))
        self.assertEqual(set(self.by_id), set(self.index.memories))
        self.assertEqual(len(self.memories), len(DAILY) + len(CONTROLS))

    def check_query(self, query):
        host = self.host[query]
        request = {
            "query": query, "store_root": str(self.store), "corpus_messages_path": str(self.corpus),
            "current_run_id": RUN_ID, "relevance_threshold": self.settings["relevance_threshold"],
            "top_k": self.settings["top_k"], "max_injection_chars": self.settings["max_injection_chars"],
        }
        response = search(request)
        # This is an independent cold Python process. Lazy imports in search count toward search_ms.
        cold, timing = timed_search(request, self.env)
        self.timings.append(timing)
        self.assertTrue(all(duration >= 0 for duration in timing.values()))
        self.assertEqual({**cold, "latency_ms": response["latency_ms"]}, response)
        text = response["injected_text"]
        emit({"query": query, "reason": response["reason"], "score": response["relevance_score"],
              "cold_python": timing,
              "accepted": response["accepted"], "expected": query in CONTROLS, "hook": host})
        self.assertTrue(response["ok"], response["reason"])
        self.assertEqual(response["dedup_mode"], "run_fallback")
        self.assertEqual(response["excluded_overlap_count"], 0)
        self.assertEqual(response["llm_api_calls"], 0)
        self.assertEqual(response["embedding_api_calls"], 0)
        self.assertTrue(host["placementOK"])
        self.assertEqual(host["injectedChars"], response["injected_chars"])
        self.assertEqual(host["hash"], sha256(text.encode("utf-8")).hexdigest() if text else None)
        self.assertEqual(host["event"]["injectedChars"] if host["event"] else 0, host["injectedChars"])
        if query in DAILY:
            self.assertFalse(response["accepted"], f"Unwanted recall for {query}")
            self.assertEqual(host["injectedChars"], 0)
            self.assertEqual(host["ephemeralCount"], 0)
            return

        marker, _, terms = CONTROLS[query]
        coordinate = self.anchors[marker]
        matches = [(mid, ref["msg_uid"]) for mid, item in self.index.memories.items()
                   for ref in item.source_refs
                   if (ref["run_id"], ref["source_file"], ref["source_line"]) == coordinate]
        self.assertEqual(len(matches), 1, coordinate)
        mid, uid = matches[0]
        self.assertEqual(self.by_id[mid].source_slices, [uid])
        self.assertTrue(response["accepted"], query)
        self.assertEqual(host["ephemeralCount"], 1)
        self.assertIn(mid, response["hit_memory_ids"])
        self.assertIn(uid, response["retrieved_msg_uids"])
        for term in (*terms, marker):
            self.assertIn(term.casefold(), self.by_id[mid].content.casefold())
            self.assertIn(term.casefold(), text.casefold())


def query_case(query):
    def check(self):
        self.check_query(query)

    return check


for number, query in enumerate(DAILY, 1):
    setattr(ShortQueryRegression, f"test_daily_{number:02d}", query_case(query))
for query, (marker, _, _) in CONTROLS.items():
    setattr(ShortQueryRegression, f"test_control_{marker.lower()}", query_case(query))


if __name__ == "__main__":
    unittest.main(verbosity=2)
