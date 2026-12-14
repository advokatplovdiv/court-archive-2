"""Проверка на всички court-archive* на 4 часа (Колио 12.12). Праща имейл само ако нещо е спряло.
Без state: докладва неуспешните пускания, приключили в последните WINDOW часа, и работите,
които не са тръгвали от STALE до STALE+WINDOW часа (така всяко спиране се съобщава веднъж)."""
import os, json, datetime as dt, urllib.request, urllib.error

OWNER = "advokatplovdiv"
WINDOW = float(os.environ.get("WINDOW_HOURS", "4"))
STALE = float(os.environ.get("STALE_HOURS", "8"))
SKIP_REPOS = {"court-archive-template"}
SKIP_WF = ("mail test", "monitor")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
NOW = dt.datetime.now(dt.timezone.utc)


def api(path, token=True):
    h = {"Accept": "application/vnd.github+json"}
    if token and TOKEN:
        h["Authorization"] = f"Bearer {TOKEN}"
    try:
        with urllib.request.urlopen(urllib.request.Request("https://api.github.com" + path, headers=h), timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if token and TOKEN and e.code in (401, 403, 404):
            return api(path, False)       # публичните хранилища се четат и без ключ
        raise


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def hours(t):
    return (NOW - t).total_seconds() / 3600


def check():
    problems = []
    repos = [r for r in api(f"/users/{OWNER}/repos?per_page=100&type=owner")
             if r["name"].startswith("court-archive") and r["name"] not in SKIP_REPOS and not r["archived"]]
    for repo in sorted(repos, key=lambda r: r["name"]):
        name = repo["name"]
        since = (NOW - dt.timedelta(hours=WINDOW)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pauses = [c["commit"]["message"] for c in api(f"/repos/{OWNER}/{name}/commits?since={since}&per_page=100")
                  if c["commit"]["message"].startswith("ПАУЗА")]
        if pauses:                         # скриптът е в пауза (сайтът отказва), а пускането още „върви“
            problems.append(f"{name}: {len(pauses)} x ПАУЗА в последните {WINDOW:.0f} ч ({pauses[0][:60]})\n  https://github.com/{OWNER}/{name}/commits/main")
        wf_state = {w["id"]: w["state"] for w in api(f"/repos/{OWNER}/{name}/actions/workflows?per_page=100")["workflows"]}
        runs_all = [r for r in api(f"/repos/{OWNER}/{name}/actions/runs?per_page=100")["workflow_runs"]
                    if wf_state.get(r["workflow_id"]) == "active"]   # изключените (готовите) не се следят
        by_wf = {}
        for r in runs_all:                 # по-новите първи
            if not r["name"].lower().startswith(SKIP_WF) and r["event"] in ("schedule", "workflow_dispatch"):
                by_wf.setdefault(r["name"], []).append(r)
        for wfname, runs in by_wf.items():
            wf = {"name": wfname}
            active = [r for r in runs if r["status"] != "completed"]
            done = [r for r in runs if r["status"] == "completed" and r["conclusion"] != "cancelled"]
            for r in done:
                if r["conclusion"] not in ("success", "skipped") and hours(ts(r["updated_at"])) <= WINDOW:
                    problems.append(f"{name} / {wf['name']}: пускане #{r['run_number']} - {r['conclusion']}\n  {r['html_url']}")
            if not active and done:
                h = hours(ts(done[0]["updated_at"]))
                stale = 26 if wfname.startswith("Daily") else STALE   # дневното върви веднъж на 24 ч
                if stale <= h < stale + WINDOW:
                    problems.append(f"{name} / {wf['name']}: не върви от {h:.0f} ч (последно #{done[0]['run_number']} - {done[0]['conclusion']})\n  {done[0]['html_url']}")
            # Виси = задача, която реално работи над 7 ч (14.12). Броим от тръгването на задачата,
            # не от създаването на пускането: пусканията чакат на опашка (concurrency) часове, без да висят.
            for r in active:
                if r["status"] != "in_progress":
                    continue
                try:
                    jobs = api(f"/repos/{OWNER}/{name}/actions/runs/{r['id']}/jobs?per_page=20")["jobs"]
                except Exception:
                    continue
                started = [ts(j["started_at"]) for j in jobs if j.get("status") == "in_progress" and j.get("started_at")]
                if started and hours(min(started)) > 7:
                    problems.append(f"{name} / {wf['name']}: пускане виси над 7 ч\n  {r['html_url']}")
                    break
    return problems, len(repos)


def mail(subject, body):
    sender, to, pw = (os.environ.get(k, "") for k in ("MAIL_FROM", "MAIL_TO", "GMAIL_APP_PASSWORD"))
    if not (sender and to and pw):
        print("няма данни за имейл")
        return
    import smtplib
    from email.mime.text import MIMEText
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"], msg["From"], msg["To"] = subject, sender, to
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=60) as s:
        s.login(sender, pw)
        s.send_message(msg)
    print("изпратен имейл")


if __name__ == "__main__":
    probs, n = check()
    print(f"{n} хранилища, проблеми: {len(probs)}")
    print("\n".join(probs))
    if probs:
        mail(f"Архив: {len(probs)} спрели/неуспешни", "\n\n".join(probs) + "\n\nhttps://github.com/" + OWNER)
