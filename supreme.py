"""Сваля решенията и определенията на ВКС и ВАС, ден по ден от най-новото назад до 2015 г.

Използване:  python supreme.py vks   или   python supreme.py vas

ВКС: търсене на vks.bg (spisak-aktove.jsp) по ден и вид акт; текстът е на pregled-akt.jsp.
ВАС: търсенето на sac.justice.bg (wp-json/vas/v1/edis/search); текстът е на портала info-adc.justice.bg.

Данните: data/<vks|vas>/<година>/*.jsonl.gz, състоянието: state/<vks|vas>.json
"""
import datetime as dt
import gzip
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup

SRC = sys.argv[1] if len(sys.argv) > 1 else "vks"
START_LIMIT = dt.date(2010, 1, 1) if SRC == "vas" else dt.date(2015, 1, 1)   # ВАС: назад до 2010 (Колио, 12.12)
UPDATE_DAYS = 21
PAUSE = float(os.environ.get("PAUSE", "2.0" if SRC == "vas" else "1.0"))   # ВАС: 2 сек (Колио 12.12), на 1 сек сървърът спира да дава текстове
MAX_MINUTES = float(os.environ.get("MAX_MINUTES", "320"))
COMMIT_EVERY = 30 * 60

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data" / SRC
STATE_FILE = ROOT / "state" / f"{SRC}.json"
RUN_ID = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
T0 = time.time()
LAST_COMMIT = time.time()
LAST_STAT = time.time()
STAT = {"ok": 0, "fail": 0}
FAIL_STREAK = 0
ACT_FAILS = 0            # поредни актове без текст
FAIL_LIMIT = 10          # след толкова поредни грешки - пауза
FAIL_PAUSE = 15 * 60     # пауза 15 минути (ВКС)
RETRY_FIRST = 2 * 60     # ВАС: първа пауза 2 минути и проба
RETRY_NEXT = 10 * 60     # ВАС: после на 10 минути, докато тръгне
PAUSED_MIN = 0           # минути пауза в това пускане (>0 -> пускането завършва като неуспешно)
PENDING = []             # ВАС: акти без текст в това пускане - досвалят се, щом сървърът тръгне

S = requests.Session()
S.headers["User-Agent"] = "court-archive (archive of published court acts)"


LOGFILE = os.environ.get("LOGFILE")


def log(*a):
    msg = " ".join(str(x) for x in a)
    if LOGFILE:
        with open(LOGFILE, "a", encoding="utf-8") as f:
            f.write(dt.datetime.now().strftime("%Y-%m-%d %H:%M ") + msg + "\n")
    else:
        print(msg, flush=True)


# --- работа само когато компютърът не се ползва (Windows, IDLE_MINUTES>0) ---
IDLE_MINUTES = float(os.environ.get("IDLE_MINUTES", "0"))


def idle_seconds():
    try:
        import ctypes

        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
        li = LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(li)
        ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li))
        return (ctypes.windll.kernel32.GetTickCount() - li.dwTime) / 1000.0
    except Exception:
        return 1e9


def wait_idle():
    if IDLE_MINUTES <= 0:
        return
    paused = False
    while idle_seconds() < IDLE_MINUTES * 60:
        if not paused:
            log("пауза - компютърът се ползва")
            paused = True
        time.sleep(30)
    if paused:
        log("продължавам")


def time_left():
    return MAX_MINUTES * 60 - (time.time() - T0)


def note_result(ok):
    """Брои поредните грешки; след FAIL_LIMIT поредни прави пауза FAIL_PAUSE."""
    global FAIL_STREAK
    if ok:
        FAIL_STREAK = 0
        return
    FAIL_STREAK += 1
    if FAIL_STREAK >= FAIL_LIMIT:
        log(f"  {FAIL_STREAK} поредни грешки - пауза {FAIL_PAUSE // 60} минути")
        time.sleep(FAIL_PAUSE)
        FAIL_STREAK = 0


def get(url, **kw):
    wait_idle()
    for attempt in range(4):
        try:
            r = S.get(url, timeout=120, **kw)
            time.sleep(PAUSE)
            note_result(r.status_code < 400)
            return r
        except requests.RequestException as e:
            log("  мрежова грешка:", e)
            note_result(False)
            time.sleep(15 * (attempt + 1))
    return None


def post(url, data):
    wait_idle()
    for attempt in range(4):
        try:
            r = S.post(url, data=data, timeout=120)
            time.sleep(PAUSE)
            note_result(r.status_code < 400)
            return r
        except requests.RequestException as e:
            log("  мрежова грешка:", e)
            note_result(False)
            time.sleep(15 * (attempt + 1))
    return None


def decode(r):
    enc = r.encoding
    if not enc or enc.lower() in ("iso-8859-1", "latin-1"):
        enc = r.apparent_encoding or "utf-8"
    return r.content.decode(enc, errors="ignore")


def clean(t):
    t = t.replace("\r", "").replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r" *\n *", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


COMPOSITION = re.compile(r"в\s+(?:следния\s+)?състав\s*:?(.{0,400}?)(?:при\s+секретар|при\s+участието|с\s+участието|изслуша|като\s+разгледа|разгледа)",
                         re.S | re.I)


def composition(text):
    m = COMPOSITION.search(text[:4000])
    return re.sub(r"\s+", " ", m.group(1)).strip(" ,.") if m else ""


# ---------------- ВКС ----------------

VKS = "https://www.vks.bg"
VKS_KINDS = {"15": "Решение", "17": "Определение"}
VKS_DEPTS = ["1-во гр.", "1-во нак.", "1-во тър.", "2-ро гр.", "2-ро нак.", "2-ро тър.", "3-то гр.",
             "3-то нак.", "4-то гр.", "4-А гр.", "4-Б гр.", "5-то гр.", "Петчленен състав"]
VKS_CAP = 245


def vks_list(day, kind, dept="empty"):
    data = {"AktNo": "", "AktNoOtGodina": f"{day.year}", "AktNoOtMesec": f"{day.month:02d}",
            "AktNoOtDen": f"{day.day:02d}", "AktNoDoGodina": f"{day.year}",
            "AktNoDoMesec": f"{day.month:02d}", "AktNoDoDen": f"{day.day:02d}",
            "AktVid": kind, "AktVidDelo": "empty", "AktOtdelenie": dept,
            "AktFraziVAnotacia": "", "AktDumiVSadarjanie": ""}
    r = post(f"{VKS}/spisak-aktove.jsp", data)
    if r is None or r.status_code != 200:
        return None
    soup = BeautifulSoup(decode(r), "html.parser")
    out = []
    for a in soup.find_all("a", href=re.compile(r"pregled-akt")):
        href = urljoin(f"{VKS}/", a["href"])
        q = parse_qs(urlparse(href).query)
        label = a.get_text(" ", strip=True)
        m = re.search(r"№\s*(\d+)\s*/\s*(\d\d\.\d\d\.\d{4})\s*по\s+дело\s*№\s*(\d*)\s*/?\s*(\d{4})?", label)
        ann = a.find_parent().get_text(" ", strip=True) if a.find_parent() else ""
        out.append({
            "id": f"{q.get('type', [''])[0]}-{q.get('id', [''])[0]}",
            "url": href,
            "act_kind": VKS_KINDS.get(kind, kind),
            "act_no": m.group(1) if m else "",
            "act_date": m.group(2) if m else day.strftime("%d.%m.%Y"),
            "case_no": (m.group(3) or "") if m else "",
            "case_year": (m.group(4) or "") if m else "",
            "label": label,
            "annotation": ann[len(label):].strip() if ann.startswith(label) else "",
        })
    return out


def vks_day(day):
    acts = []
    for kind in VKS_KINDS:
        rows = vks_list(day, kind)
        if rows is None:
            note_failed(day, kind)
            continue
        if len(rows) >= VKS_CAP:           # лимит на резултатите - по отделения
            rows = []
            for dept in VKS_DEPTS:
                r2 = vks_list(day, kind, dept)
                if r2 is None:
                    note_failed(day, f"{kind}/{dept}")
                else:
                    if len(r2) >= VKS_CAP:
                        note_failed(day, f"{kind}/{dept} лимит")
                    rows += r2
        acts += rows
    return acts


def vks_text(act):
    r = get(act["url"])
    if r is None or r.status_code != 200:
        return None
    soup = BeautifulSoup(decode(r), "html.parser")
    for t in soup(["script", "style", "nav", "header", "footer"]):
        t.decompose()
    text = clean(soup.get_text("\n"))
    i = text.find("Съдебен акт")
    if 0 <= i < 1500:
        text = text[i + len("Съдебен акт"):].strip()
    return text


# ---------------- ВАС ----------------

VAS_DOC = "https://sac.justice.bg/wp-json/vas/v1/edis/document"
VAS_API = "https://sac.justice.bg/wp-json/vas/v1/edis/search"


def vas_day(day):
    acts, offset = [], 0
    d = day.isoformat()
    while True:
        r = get(VAS_API, params={"inst": "all", "q": "съд", "ot_data": d, "do_data": d,
                                 "limit": 50, "offset": offset})
        if r is None or r.status_code != 200:
            note_failed(day, f"offset {offset}")
            break
        try:
            js = r.json()
        except ValueError:
            note_failed(day, f"json offset {offset}")
            break
        docs = js.get("documents", {})
        items = docs.get("items", [])
        for it in items:
            kind = (it.get("doc_type") or "").strip()
            if it.get("kind") != "act":
                continue
            if not (kind.startswith("Решение") or kind.startswith("Определение")):
                continue
            acts.append({
                "id": str(it.get("id")),
                "url": it.get("portal_url", ""),
                "act_kind": kind,
                "act_no": str(it.get("doc_number") or ""),
                "act_date": it.get("doc_date") or d,
                "case_no": str(it.get("reference_no") or ""),
                "case_year": str(it.get("year") or ""),
                "case_type": it.get("case_type", ""),
            })
        total = docs.get("total_documents") or docs.get("count") or 0
        offset += len(items)
        if not items or offset >= total:
            break
    return acts


def vas_cut(text):
    m = re.search(r"\n\s*(Р\s*Е\s*Ш\s*Е\s*Н\s*И\s*Е|О\s*П\s*Р\s*Е\s*Д\s*Е\s*Л\s*Е\s*Н\s*И\s*Е)", "\n" + text)
    if m and m.start() < 3000:
        text = ("\n" + text)[m.start():].strip()
    return re.split(r"\nПроектът е осъществен с финансовата подкрепа", text)[0].strip()


def vas_text(act):
    if not act["url"]:
        return None
    # 1) бързо: текстът от API на sac.justice.bg
    r = get(VAS_DOC, params={"url": act["url"]})
    if r is not None and r.status_code == 200:
        try:
            js = r.json()
        except ValueError:
            js = {}
        t = js.get("text") or ""
        if not t and js.get("html"):
            soup = BeautifulSoup(js["html"], "html.parser")
            for x in soup(["script", "style"]):
                x.decompose()
            t = soup.get_text("\n")
        t = vas_cut(clean(t))
        if len(t) >= 300:
            return t
    # 2) резервно: порталът info-adc
    r = get(act["url"])
    if r is None or r.status_code != 200:
        return None
    soup = BeautifulSoup(decode(r), "html.parser")
    for t in soup(["script", "style"]):
        t.decompose()
    text = clean(soup.get_text("\n"))
    m = re.search(r"\n\s*(Р\s*Е\s*Ш\s*Е\s*Н\s*И\s*Е|О\s*П\s*Р\s*Е\s*Д\s*Е\s*Л\s*Е\s*Н\s*И\s*Е)", text)
    if m and m.start() < 3000:
        text = text[m.start():].strip()
    text = re.split(r"\nПроектът е осъществен с финансовата подкрепа", text)[0].strip()
    return text


# ---------------- общо ----------------


# ---------- имейл при пауза (Gmail; данните са в secrets на хранилището) ----------
LAST_MAIL = 0.0


def send_alert(subject, body, force=False):
    """Праща имейл; най-много един на час, освен ако force."""
    global LAST_MAIL
    sender = os.environ.get("MAIL_FROM", "")
    to = os.environ.get("MAIL_TO", "")
    pw = os.environ.get("GMAIL_APP_PASSWORD", "")
    if not (sender and to and pw):
        log("  (няма данни за имейл - не пращам)")
        return
    if not force and time.time() - LAST_MAIL < 3600:
        return
    try:
        import smtplib
        from email.mime.text import MIMEText
        repo = os.environ.get("GITHUB_REPOSITORY", "архив")
        run = os.environ.get("GITHUB_RUN_ID", "")
        link = f"https://github.com/{repo}/actions/runs/{run}" if run else ""
        msg = MIMEText(f"{body}\n\nХранилище: {repo}\n{link}\n", "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = sender
        msg["To"] = to
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as smtp:
            smtp.login(sender, pw)
            smtp.send_message(msg)
        LAST_MAIL = time.time()
        log("  изпратен имейл:", subject)
    except Exception as e:  # noqa
        log("  имейлът не тръгна:", e)

RETRY = {}               # ден -> колко пъти е опитван наново (пази се в state)


def note_failed(day, what):
    RETRY.setdefault(day.isoformat(), 0)
    (ROOT / "state").mkdir(exist_ok=True)
    with open(ROOT / "state" / f"{SRC}_failed.txt", "a", encoding="utf-8") as f:
        f.write(f"{day.isoformat()}\t{what}\n")


class Store:
    def __init__(self):
        self.done = set()
        for ids in DATA.glob("*/*.ok.ids"):
            self.done.update(ids.read_text().split())
        self.files = {}
        log(f"{SRC}: вече свалени {len(self.done)} акта")

    def add(self, rec):
        y = rec["act_date"][-4:] if re.search(r"\d{4}$", rec["act_date"]) else rec["act_date"][:4]
        if y not in self.files:
            d = DATA / y
            d.mkdir(parents=True, exist_ok=True)
            self.files[y] = (gzip.open(d / f"{RUN_ID}.jsonl.gz", "at", encoding="utf-8"),
                             open(d / f"{RUN_ID}.ok.ids", "a"))
        gz, ids = self.files[y]
        gz.write(json.dumps(rec, ensure_ascii=False) + "\n")
        gz.flush()
        ids.write(rec["id"] + "\n")
        ids.flush()
        self.done.add(rec["id"])

    def flush(self):
        for gz, ids in self.files.values():
            gz.close()
            ids.close()
        self.files = {}


def push_safe(msg):
    if os.environ.get("NO_GIT"):
        return
    subprocess.run(["git", "add", "-A", "data", "state"], cwd=ROOT)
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
    return {"cursor": dt.date.today().isoformat(), "backfill_done": False}


def save_state(st):
    if SRC == "vas":
        st["retry_days"] = dict(sorted(RETRY.items(), reverse=True))
    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1))


def tick(store, st):
    """Ред в дневника на 10 минути и записване в GitHub на 30 минути, независимо от успеха."""
    global LAST_COMMIT, LAST_STAT
    now = time.time()
    if now - LAST_STAT > 600:
        log(f"  състояние: ден {st.get('cursor')}, свалени {STAT['ok']}, неуспели {STAT['fail']}"
            f" (от началото на пускането)")
        LAST_STAT = now
    if now - LAST_COMMIT > COMMIT_EVERY:
        store.flush()
        save_state(st)
        push_safe(f"{SRC}: междинно записване {RUN_ID}")
        LAST_COMMIT = time.time()


def act_result(ok, a=None, texter=None, store=None, st=None):
    """Поредни актове без текст (сървърът връща празно).
    ВКС: след FAIL_LIMIT - пауза FAIL_PAUSE.
    ВАС: след FAIL_LIMIT - пауза 2 мин и проба; ако пак е празно - на 10 мин, докато тръгне;
    после досваля неуспелите от пускането."""
    global ACT_FAILS, PAUSED_MIN
    if ok:
        ACT_FAILS = 0
        return
    ACT_FAILS += 1
    if ACT_FAILS < FAIL_LIMIT:
        return
    if SRC != "vas":
        log(f"  {ACT_FAILS} поредни акта без текст - пауза {FAIL_PAUSE // 60} минути")
        time.sleep(FAIL_PAUSE)
        ACT_FAILS = 0
        return
    wait = RETRY_FIRST
    while True:
        if time_left() < wait + 300:
            log("  сървърът не дава текстове, а времето свършва - неуспелите остават за следващото пускане")
            send_alert(f"Архив: СПРЯ - {SRC.upper()} - сървърът още не дава текстове",
                       f"Паузи общо {PAUSED_MIN} минути, времето на пускането свърши.\n"
                       f"Следващото пускане по график ще продължи.", force=True)
            return
        log(f"  {ACT_FAILS} поредни акта без текст - пауза {wait // 60} минути и проба")
        send_alert(f"Архив: ПАУЗА - {SRC.upper()} - сървърът не дава текстове",
                   f"{ACT_FAILS} поредни акта без текст (ден {st.get('cursor')}).\n"
                   f"Скриптът чака 2 минути, после пробва на всеки 10 минути, докато тръгне.")
        tick(store, st)
        time.sleep(wait)
        PAUSED_MIN += wait // 60
        text = get_text(a, texter)
        if text is not None:
            break
        wait = RETRY_NEXT
    log("  сървърът пак дава текстове - продължавам и досвалям неуспелите")
    ACT_FAILS = 0
    save_act(a, text, store)
    STAT["fail"] -= 1
    retry_pending(texter, store, st)


def get_text(a, texter):
    for attempt in range(4):
        text = texter(a)
        if text is not None and len(text) >= 300:
            return text
        time.sleep(5 * (attempt + 1))
    return None


def save_act(a, text, store):
    rec = dict(a, court=SRC, composition=composition(text), text=text,
               fetched=dt.date.today().isoformat())
    store.add(rec)
    STAT["ok"] += 1


def retry_pending(texter, store, st):
    global PENDING
    items, PENDING = PENDING, []
    got = 0
    for day, a in items:
        if a["id"] in store.done:
            continue
        if time_left() < 300:
            PENDING.append((day, a))
            continue
        text = get_text(a, texter)
        if text is None:
            PENDING.append((day, a))
            continue
        save_act(a, text, store)
        STAT["fail"] -= 1
        got += 1
        tick(store, st)
    log(f"  досвалени {got} от {len(items)} неуспели")


def process_day(day, store, st):
    lister, texter = (vks_day, vks_text) if SRC == "vks" else (vas_day, vas_text)
    acts = lister(day)
    new = [a for a in acts if a["id"] not in store.done]
    log(f"{SRC} {day}: актове {len(acts)}, нови {len(new)}")
    for a in new:
        if time_left() < 300:
            return False
        text = get_text(a, texter)
        if text is None:
            note_failed(day, f"кратък текст {a['id']}")
            STAT["fail"] += 1
            PENDING.append((day, a))
            act_result(False, a, texter, store, st)
            tick(store, st)
            continue
        save_act(a, text, store)
        act_result(True)
        tick(store, st)
    tick(store, st)
    return True


def retry_old_days(store, st):
    """ВАС: в началото на пускането минава наново дните с неуспели актове (до 3 пъти на ден)."""
    if "retry_days" not in st:      # първи път: дните от state/vas_failed.txt
        f = ROOT / "state" / f"{SRC}_failed.txt"
        if f.exists():
            for line in f.read_text(encoding="utf-8").splitlines():
                d = line.split("\t")[0]
                if re.match(r"\d{4}-\d\d-\d\d$", d):
                    RETRY.setdefault(d, 0)
    else:
        RETRY.update(st["retry_days"])
    for d in sorted(RETRY, reverse=True):
        if time_left() < 600:
            break
        n = RETRY.pop(d)
        if n >= 3:
            log(f"{SRC} {d}: неуспелите не тръгват след 3 опита - оставям ги")
            continue
        log(f"{SRC} {d}: наново за неуспелите (опит {n + 1})")
        fails = STAT["fail"]
        if not process_day(dt.date.fromisoformat(d), store, st) or STAT["fail"] > fails:
            RETRY[d] = n + 1
    save_state(st)


def main():
    (ROOT / "pid.txt").write_text(str(os.getpid()))
    st = load_state()
    store = Store()
    if SRC == "vas":
        retry_old_days(store, st)
    if st.get("backfill_done") and dt.date.fromisoformat(st["cursor"]) >= START_LIMIT:
        st["backfill_done"] = False       # границата е преместена назад - продължава от курсора
        log(f"{SRC}: нова граница {START_LIMIT}, продължавам назад от {st['cursor']}")
    if st.get("backfill_done") or SRC == "vas":   # ВАС: новите актове и докато тегли назад
        for k in range(UPDATE_DAYS):
            if not process_day(dt.date.today() - dt.timedelta(days=k), store, st):
                break
    while not st.get("backfill_done") and time_left() > 300:
        day = dt.date.fromisoformat(st["cursor"])
        if day < START_LIMIT:
            st["backfill_done"] = True
            log(f"{SRC}: обхождането назад приключи")
            break
        if not process_day(day, store, st):
            break
        st["cursor"] = (day - dt.timedelta(days=1)).isoformat()
        save_state(st)
    store.flush()
    save_state(st)
    push_safe(f"{SRC}: {RUN_ID}" + (f" (паузи {PAUSED_MIN} мин)" if PAUSED_MIN else ""))
    log(f"{SRC}: следващ ден назад {st['cursor']}, свалени общо {len(store.done)}")
    if PAUSED_MIN:
        log(f"ВНИМАНИЕ: сървърът не даваше текстове, паузи общо {PAUSED_MIN} мин - пускането се отбелязва като неуспешно")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
