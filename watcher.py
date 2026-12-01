"""
IMAX Melbourne ticket watcher.

  python watcher.py listed   -> Stage 1 (every 30 min): is the film listed yet?
  python watcher.py booking  -> Stage 2 (every 10 min): can tickets be bought yet?

Stage 1 sends one heads-up when the film appears, switches Stage 2 on and
switches itself off. Stage 2 sends an urgent alert on every run once tickets
are on sale, until you disable the Stage 2 workflow on GitHub.

It reads the same data feed the IMAX Melbourne website uses, so it sees
exactly what the booking site sees, including the time sales open.
"""

import json
import os
import re
import sys
from datetime import datetime, timezone

import requests

try:
    from zoneinfo import ZoneInfo
    MELBOURNE = ZoneInfo("Australia/Melbourne")
except Exception:  # pragma: no cover
    MELBOURNE = timezone.utc

# ---------------------------------------------------------------------------
# SETTINGS - change these
# ---------------------------------------------------------------------------

# A word or two from the film's title, as it appears on the IMAX site.
# Punctuation and capitals don't matter. Every version that matches is
# watched (e.g. "Odyssey" covers both the 70MM and the laser screenings).
FILM = "PUT FILM NAME HERE"

# Set to True if you're an IMAX Melbourne member. Members can often book
# about an hour before everyone else, and you'll be alerted at that time.
MEMBER = False

# ---------------------------------------------------------------------------
# Site details (worked out from the IMAX Melbourne website - leave these)
# ---------------------------------------------------------------------------

SITE_ID = "IMAX"
WEB = "https://web.imaxmelbourne.com.au"
API = "https://digital-api.imaxmelbourne.com.au/ocapi/v1"
FILM_LIST_FEEDS = [f"{API}/sites/{SITE_ID}/films", f"{API}/films"]

STAGE1_WORKFLOW = "stage1-listed.yml"
STAGE2_WORKFLOW = "stage2-booking.yml"

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/20100101 Firefox/133.0"

session = requests.Session()
session.headers.update({"User-Agent": UA, "Accept-Language": "en-AU,en;q=0.9"})


# ---------------------------------------------------------------------------
# Talking to the IMAX site
# ---------------------------------------------------------------------------

def get_pass():
    """The website hands every visitor a 12-hour pass for its data feed.
    Grab a fresh one from the homepage."""
    r = session.get(WEB + "/", timeout=30)
    print(f"Homepage -> HTTP {r.status_code}")
    if r.status_code != 200:
        sys.exit(f"The IMAX site returned HTTP {r.status_code}. It may be blocking "
                 f"the checker (see 'If it gets blocked' in the setup steps).")
    m = re.search(r'"gasToken"\s*:\s*"([^"]+)"', r.text)
    if not m:
        sys.exit("Couldn't find the site's access pass on the homepage. "
                 "The site may have changed - ask Claude to take another look.")
    session.headers.update({
        "Authorization": "Bearer " + m.group(1),
        "Accept": "application/json",
        "Origin": WEB,
        "Referer": WEB + "/",
    })


def api_get(url, params=None):
    r = session.get(url, params=params, timeout=30)
    print(f"Feed {url.replace(API, '')} -> HTTP {r.status_code}")
    return r


def norm(text):
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def title_of(obj):
    t = obj.get("title")
    if isinstance(t, dict):
        t = t.get("text")
    return t if isinstance(t, str) else None


def collect_films(data, found):
    """Walk any JSON shape and pick out film records (id like HO00000638)."""
    if isinstance(data, dict):
        fid, title = data.get("id"), title_of(data)
        if isinstance(fid, str) and re.fullmatch(r"HO\d+", fid) and title:
            found.setdefault(fid, title)
        for v in data.values():
            collect_films(v, found)
    elif isinstance(data, list):
        for v in data:
            collect_films(v, found)
    return found


def find_films(keyword):
    """Return {film_id: title} for every listed film whose title matches."""
    for url in FILM_LIST_FEEDS:
        r = api_get(url)
        if r.status_code == 200:
            films = collect_films(r.json(), {})
            print(f"  {len(films)} films listed")
            key = norm(keyword)
            return {fid: t for fid, t in films.items() if key in norm(t)}
    sys.exit("Couldn't read the film list from the IMAX feed. "
             "The site may have changed - ask Claude to take another look.")


def film_url(fid, title):
    slug = re.sub(r"[^A-Za-z0-9&]+", "-", title).strip("-").upper()
    return f"{WEB}/films/{slug}/{fid}"


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def nice(dt):
    return dt.astimezone(MELBOURNE).strftime("%a %d %b, %I:%M%p").replace(" 0", " ")


def booking_status(fid, now):
    """Look at one film's sessions.
    Returns (state, info): state is 'none', 'soon' or 'open'."""
    r = api_get(f"{API}/showtimes/by-business-date/first",
                {"filmIds": fid, "siteIds": SITE_ID})
    if r.status_code in (204, 404):
        return "none", {}
    if r.status_code != 200:
        sys.exit(f"The showtimes feed returned HTTP {r.status_code}.")
    data = r.json()
    shows = [s for s in data.get("showtimes", []) if s.get("filmId") == fid]
    if not shows:
        return "none", {}

    first = min(parse_time(s["schedule"]["startsAt"]) for s in shows)
    available = sum(1 for s in shows if not s.get("isSoldOut"))

    # When does selling start? (The site's "advance booking rule".)
    opens = None
    rules = data.get("relatedData", {}).get("filmAdvanceBookingRules", [])
    for rule in rules:
        if rule.get("filmId") != fid:
            continue
        for p in rule.get("bookingPeriods", []):
            if p.get("restriction") == "None" or (MEMBER and p.get("restriction") == "MemberReward"):
                t = parse_time(p["startsAt"])
                opens = t if opens is None or t < opens else opens

    info = {"first": first, "count": len(shows), "available": available, "opens": opens}
    if opens is not None and now < opens:
        return "soon", info
    return "open", info


# ---------------------------------------------------------------------------
# Notifications and switching stages
# ---------------------------------------------------------------------------

def notify(title, message, priority="default", tags="", click=None):
    if not NTFY_TOPIC:
        sys.exit("The NTFY_TOPIC secret is missing - add it in the repo's "
                 "Settings > Secrets and variables > Actions.")
    headers = {"Title": title, "Priority": priority}
    if tags:
        headers["Tags"] = tags
    if click:
        headers["Click"] = click
    r = requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=message.encode("utf-8"),
                      headers=headers, timeout=30)
    r.raise_for_status()
    print("Notification sent:", title)


def already_sent(text, since="12h"):
    """Has a notification containing this text gone out recently?
    (ntfy keeps recent messages, so no extra storage is needed.)"""
    try:
        r = requests.get(f"https://ntfy.sh/{NTFY_TOPIC}/json",
                         params={"poll": "1", "since": since}, timeout=30)
        for line in r.text.splitlines():
            if line.strip() and text in json.loads(line).get("message", ""):
                return True
    except Exception as e:
        print("Couldn't check earlier notifications:", e)
    return False


def set_workflow(workflow_file, enabled):
    repo = os.environ["GITHUB_REPOSITORY"]
    action = "enable" if enabled else "disable"
    r = requests.put(
        f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/{action}",
        headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                 "Accept": "application/vnd.github+json"},
        timeout=30,
    )
    r.raise_for_status()
    print(f"{action.capitalize()}d {workflow_file}")


# ---------------------------------------------------------------------------
# The two stages
# ---------------------------------------------------------------------------

def stage_listed(film, test):
    get_pass()
    films = find_films(film)
    if not films:
        print(f"'{film}' isn't listed yet.")
        return

    names = "\n".join(f"- {t}" for t in films.values())
    print("Found:\n" + names)
    fid, title = next(iter(films.items()))
    notify(
        ("[TEST] " if test else "") + "IMAX: your film is listed",
        f"Now on the IMAX Melbourne site:\n{names}\n\n"
        f"Tickets aren't necessarily on sale yet - checking every 10 minutes from now on.",
        tags="eyes",
        click=film_url(fid, title),
    )
    if test:
        print("Test run, so not switching stages.")
        return
    set_workflow(STAGE2_WORKFLOW, True)
    set_workflow(STAGE1_WORKFLOW, False)


def stage_booking(film, test):
    get_pass()
    films = find_films(film)
    if not films:
        print(f"'{film}' isn't listed (yet).")
        return

    now = datetime.now(timezone.utc)
    open_lines, soon_lines, link = [], [], None
    for fid, title in films.items():
        state, info = booking_status(fid, now)
        print(f"  {title}: {state} {info}")
        if state == "open":
            link = link or film_url(fid, title)
            sold = "" if info["available"] else " (all currently sold out)"
            open_lines.append(f"- {title}: {info['count']} sessions from "
                              f"{nice(info['first'])}{sold}")
        elif state == "soon":
            soon_lines.append(f"- {title}: sessions are up, sales open {nice(info['opens'])}")

    prefix = "[TEST] " if test else ""
    if open_lines:
        notify(
            prefix + "IMAX TICKETS ON SALE",
            "Go book now!\n" + "\n".join(open_lines) +
            "\n\n(Disable the Stage 2 workflow on GitHub to stop these alerts.)",
            priority="urgent",
            tags="rotating_light,tickets",
            click=link,
        )
    elif soon_lines:
        message = "\n".join(soon_lines)
        # Sent at most every 12 hours, so it doesn't buzz every 10 minutes.
        if test or not already_sent(message):
            notify(prefix + "IMAX: sale time announced",
                   message + "\n\nYou'll get urgent alerts once sales open.",
                   priority="high", tags="alarm_clock",
                   click=film_url(*next(iter(films.items()))))
        else:
            print("Sale time already announced recently.")
    else:
        print("No sessions on sale yet.")


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("listed", "booking"):
        sys.exit("Usage: python watcher.py listed|booking")
    test_film = os.environ.get("TEST_FILM", "").strip()
    film = test_film or FILM
    test = bool(test_film)
    if film == "PUT FILM NAME HERE":
        sys.exit("Set FILM at the top of watcher.py first.")
    print(f"Checking for: {film}" + (" (test run)" if test else ""))
    if sys.argv[1] == "listed":
        stage_listed(film, test)
    else:
        stage_booking(film, test)


if __name__ == "__main__":
    main()
