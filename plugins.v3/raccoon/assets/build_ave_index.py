"""Build the AVEntertainments code -> product-id index from Common
Crawl archives. Runs on the NAS host (its route to
data.commoncrawl.org answers in ~1s; the Oracle VPS's route stalls
for minutes). A page's own product code is read from its bigcover
image URL - exactly one per detail page, language-independent.
"""
import gzip
import io
import json
import os
import re
import time
import urllib.request

UA = {"User-Agent": "Mozilla/5.0 (compatible; personal-archive/1.0)"}
DATA = "https://data.commoncrawl.org/"
OUT = "/tmp/ave-cc-index.json"


def get(url, timeout=45, headers=None):
    req = urllib.request.Request(url, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


coll = json.loads(get("https://index.commoncrawl.org/collinfo.json",
                      timeout=60).decode("utf-8", "replace"))
ids = [c["id"] for c in coll][::6]
print("querying", len(ids), "indexes", flush=True)

records = {}
for idx in ids:
    url = (f"https://index.commoncrawl.org/{idx}-index"
           "?url=aventertainments.com/dvd/detail*&output=json")
    lines = None
    for attempt in range(2):
        try:
            lines = get(url, timeout=90).decode(
                "utf-8", "replace").splitlines()
            break
        except Exception as exc:
            print(f"  {idx} attempt {attempt + 1}: {exc}", flush=True)
            if "404" in str(exc):
                break  # zero captures in this crawl - deterministic
            time.sleep(8)
    if not lines:
        continue
    got = 0
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        m = re.search(r"[?&]pro=(\d+)", rec.get("url", ""))
        if not m or rec.get("status") != "200":
            continue
        pro = m.group(1)
        got += 1
        old = records.get(pro)
        if old is None or rec.get("timestamp", "") > old.get("timestamp", ""):
            records[pro] = rec
    print(f"  {idx}: {got} records, unique pros {len(records)}",
          flush=True)
    time.sleep(1)

mapping = {}
if os.path.exists(OUT):
    mapping = json.load(open(OUT, encoding="utf-8"))
have_pros = {str(v) for v in mapping.values()}
todo = {p: r for p, r in records.items() if p not in have_pros}
print(f"fetching {len(todo)} pages (already have {len(mapping)} "
      f"codes)...", flush=True)

fails = 0
for n, (pro, rec) in enumerate(sorted(todo.items()), 1):
    try:
        start = int(rec["offset"])
        end = start + int(rec["length"]) - 1
        raw = get(DATA + rec["filename"], timeout=45,
                  headers={"Range": f"bytes={start}-{end}"})
        text = gzip.GzipFile(fileobj=io.BytesIO(raw)).read().decode(
            "utf-8", "replace")
    except Exception:
        fails += 1
        continue
    m = re.search(r"bigcover/dvd1([a-z0-9][a-z0-9-]*)\.webp", text)
    if m:
        mapping[m.group(1).upper()] = int(pro)
    if n % 50 == 0:
        print(f"  {n}/{len(todo)} fetched, mapped {len(mapping)}, "
              f"fails {fails}", flush=True)
        with open(OUT, "w", encoding="utf-8") as fh:
            json.dump(mapping, fh, ensure_ascii=False, indent=0,
                      sort_keys=True)
    time.sleep(0.15)

with open(OUT, "w", encoding="utf-8") as fh:
    json.dump(mapping, fh, ensure_ascii=False, indent=0, sort_keys=True)
print(f"DONE: {len(mapping)} codes mapped, {fails} fetch failures")
for probe in ("LAFBD-41", "SMBD-115", "LAF-41", "SMD-115"):
    print(f"  {probe}: {mapping.get(probe)}")
