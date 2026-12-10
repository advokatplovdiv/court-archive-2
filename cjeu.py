"""Сваля практиката на Съда на ЕС (Съд и Общ съд) от официалния отворен достъп на Службата за публикации на ЕС.

Списък: SPARQL на publications.europa.eu (CELEX, вид, дата, ECLI), година по година от най-новата назад до 2006 г.
Текст: CELLAR (publications.europa.eu/resource/celex/<CELEX>) на български; ако няма - на английски, после на френски.
Данни: data/cjeu/<година>/*.jsonl.gz, състояние: state/cjeu.json
"""
import datetime as dt
import gzip
import io
import json
import os
import re
import subprocess
import time
import zipfile
from pathlib import Path

import requests
from bs4 import BeautifulSoup

FIRST_YEAR = 2006
TYPES = {"JUDG": "Решение", "ORDER": "Определение", "OPIN_AG": "Заключение на генералния адвокат",
         "VIEW_AG": "Становище на генералния адвокат"}
LANGS = [("bul", "bg"), ("eng", "en"), ("fra", "fr")]
PAUSE = float(os.environ.get("PAUSE", "0.7"))
MAX_MINUTES = float(os.environ.get("MAX_MINUTES", "320"))
COMMIT_EVERY = 30 * 60

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data" / "cjeu"
STATE_FILE = ROOT / "state" / "cjeu.json"
RUN_ID = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
T0 = time.time()
LAST_COMMIT = time.time()
SPARQL = "https://publications.europa.eu/webapi/rdf/sparql"

S = requests.Session()
S.headers["User-Agent"] = "court-archive (archive of published court acts)"


def log(*a):
    print(*a, flush=True)


def time_left():
    return MAX_MINUTES * 60 - (time.time() - T0)


def list_year(year):
    q = f"""PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
SELECT DISTINCT ?celex ?type ?date ?ecli WHERE {{
  ?w cdm:resource_legal_id_celex ?celex .
  ?w cdm:work_has_resource-type ?t .
  BIND(STRAFTER(STR(?t), 'resource-type/') AS ?type)
  ?w cdm:work_date_document ?date .
  OPTIONAL {{ ?w cdm:case-law_ecli ?ecli }}
  FILTER(?date >= '{year}-01-01'^^xsd:date && ?date <= '{year}-12-31'^^xsd:date)
  FILTER(STRSTARTS(STR(?celex), '6'))
  FILTER(?type IN ({", ".join(repr(t) for t in TYPES)}))
}}"""
    for attempt in range(4):
        try:
            r = S.get(SPARQL, params={"query": q, "format": "application/sparql-results+json"}, timeout=300)
            if r.status_code == 200:
                rows = r.json()["results"]["bindings"]
                out = {}
                for b in rows:
                    c = b["celex"]["value"]
                    out[c] = {"celex": c, "type": b["type"]["value"],
                              "act_kind": TYPES.get(b["type"]["value"], b["type"]["value"]),
                              "act_date": b["date"]["value"][:10],
                              "ecli": b.get("ecli", {}).get("value", "")}
                return list(out.values())
            log("  SPARQL", r.status_code)
        except (requests.RequestException, ValueError) as e:
            log("  SPARQL грешка:", e)
        time.sleep(30 * (attempt + 1))
    return None


def html_to_text(raw):
    soup = BeautifulSoup(raw, "html.parser")
    for t in soup(["script", "style"]):
        t.decompose()
    t = soup.get_text("\n").replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r" *\n *", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def fetch_text(celex):
    for lang3, lang2 in LANGS:
        try:
            r = S.get(f"https://publications.europa.eu/resource/celex/{celex}",
                      headers={"Accept": "application/xhtml+xml, text/html;q=0.9",
                               "Accept-Language": lang3}, timeout=120, allow_redirects=True)
            time.sleep(PAUSE)
        except requests.RequestException as e:
            log("  мрежова грешка:", e)
            time.sleep(20)
            continue
        if r.status_code != 200 or not r.content:
            continue
        data = r.content
        ctype = r.headers.get("Content-Type", "")
        if "zip" in ctype or data[:2] == b"PK":
            try:
                z = zipfile.ZipFile(io.BytesIO(data))
                names = [n for n in z.namelist() if n.lower().endswith((".html", ".xhtml", ".htm"))]
                if not names:
                    continue
                data = z.read(names[0])
            except zipfile.BadZipFile:
                continue
        text = html_to_text(data.decode("utf-8", errors="ignore"))
        if len(text) > 500:
            return text, lang2
    return None, ""


class Store:
    def __init__(self):
        self.done = set()
        for ids in DATA.glob("*/*.ok.ids"):
            self.done.update(ids.read_text().split())
        self.files = {}
        log(f"cjeu: вече свалени {len(self.done)}")

    def add(self, rec):
        y = rec["act_date"][:4]
        if y not in self.files:
            d = DATA / y
            d.mkdir(parents=True, exist_ok=True)
            self.files[y] = (gzip.open(d / f"{RUN_ID}.jsonl.gz", "at", encoding="utf-8"),
                             open(d / f"{RUN_ID}.ok.ids", "a"))
        gz, ids = self.files[y]
        gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
        gz.flush()
        ids.write(rec["celex"] + "\n")
        ids.flush()
        self.done.add(rec["celex"])

    def flush(self):
        for gz, ids in self.files.values():
            gz.close()
            ids.close()
        self.files = {}


def push_safe(msg):
    subprocess.run(["git", "add", "-A", "data/cjeu", "state"], cwd=ROOT)
    if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=ROOT).returncode == 0:
        return
    subprocess.run(["git", "commit", "-q", "-m", msg], cwd=ROOT)
    for i in range(6):
        subprocess.run(["git", "pull", "-q", "--rebase", "-X", "theirs"], cwd=ROOT)
        if subprocess.run(["git", "push", "-q"], cwd=ROOT).returncode == 0:
            return
        time.sleep(10 * (i + 1))
    log("ВНИМАНИЕ: не успях да запиша в GitHub")


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"year": dt.date.today().year, "backfill_done": False}


def save_state(st):
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, indent=1))


def process_year(year, store, st):
    global LAST_COMMIT
    acts = list_year(year)
    if acts is None:
        return False
    new = [a for a in acts if a["celex"] not in store.done]
    log(f"cjeu {year}: документи {len(acts)}, нови {len(new)}")
    for a in sorted(new, key=lambda x: x["act_date"], reverse=True):
        if time_left() < 300:
            return False
        text, lang = fetch_text(a["celex"])
        if not text:
            with open(ROOT / "state" / "cjeu_failed.txt", "a", encoding="utf-8") as f:
                f.write(a["celex"] + "\n")
            continue
        store.add(dict(a, court="cjeu", lang=lang, text=text, fetched=dt.date.today().isoformat()))
        if time.time() - LAST_COMMIT > COMMIT_EVERY:
            store.flush()
            save_state(st)
            push_safe(f"cjeu: междинно записване {RUN_ID}")
            LAST_COMMIT = time.time()
    return True


def main():
    (ROOT / "state").mkdir(exist_ok=True)
    st = load_state()
    store = Store()
    if st.get("backfill_done"):
        process_year(dt.date.today().year, store, st)
    while not st.get("backfill_done") and time_left() > 300:
        y = st["year"]
        if y < FIRST_YEAR:
            st["backfill_done"] = True
            break
        if not process_year(y, store, st):
            break
        st["year"] = y - 1
        save_state(st)
    store.flush()
    save_state(st)
    push_safe(f"cjeu: {RUN_ID}")
    log(f"cjeu: следваща година {st['year']}, свалени общо {len(store.done)}")


if __name__ == "__main__":
    main()
