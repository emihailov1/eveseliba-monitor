#!/usr/bin/env python3
"""Watches eveselibaspunkts.lv for state-funded (valsts apmaksāts) appointment slots.

Stdlib only. Settings live in config.json, memory between runs in state.json.
Telegram credentials come from env: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID.

Usage:
    python monitor.py              normal run (notify about new slots)
    python monitor.py --dry-run    print what would be sent, touch nothing
    TEST_TELEGRAM=true python monitor.py   also send a status message (bot check)
"""

import datetime as dt
import http.cookiejar
import json
import os
import sys
import urllib.parse
import urllib.request

BASE_URL = "https://eveselibaspunkts.lv"
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.environ.get("CONFIG_PATH", os.path.join(HERE, "config.json"))
STATE_PATH = os.environ.get("STATE_PATH", os.path.join(HERE, "state.json"))

GOV_SLOT = "GovernmentPaidTime"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
WEEKDAYS_RU = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


# ---------- time ----------

def _last_sunday(year: int, month: int) -> dt.date:
    day = dt.date(year, month + 1, 1) - dt.timedelta(days=1) if month < 12 else dt.date(year, 12, 31)
    return day - dt.timedelta(days=(day.weekday() + 1) % 7)


def to_riga(utc: dt.datetime) -> dt.datetime:
    """UTC -> Europe/Riga without tzdata (EU rule: DST from last Sun of Mar to last Sun of Oct, 01:00 UTC)."""
    utc = utc.replace(tzinfo=None)
    y = utc.year
    dst_start = dt.datetime.combine(_last_sunday(y, 3), dt.time(1))
    dst_end = dt.datetime.combine(_last_sunday(y, 10), dt.time(1))
    offset = 3 if dst_start <= utc < dst_end else 2
    return utc + dt.timedelta(hours=offset)


def parse_utc(value: str) -> dt.datetime:
    # "2026-12-21T07:45:00.000000Z"
    return dt.datetime.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")


def now_riga() -> dt.datetime:
    return to_riga(dt.datetime.now(dt.timezone.utc))


# ---------- site API ----------

class SiteClient:
    """Talks to the same JSON endpoints the site's own Vue app uses (Laravel + XSRF cookie)."""

    def __init__(self):
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self.xsrf = None

    def _request(self, req: urllib.request.Request) -> bytes:
        req.add_header("User-Agent", USER_AGENT)
        req.add_header("Accept-Language", "lv,en;q=0.8,ru;q=0.6")
        with self.opener.open(req, timeout=30) as resp:
            return resp.read()

    def open_session(self):
        self._request(urllib.request.Request(f"{BASE_URL}/lv/Booking/Services"))
        for c in self.cookies:
            if c.name == "XSRF-TOKEN":
                self.xsrf = urllib.parse.unquote(c.value)
        if not self.xsrf:
            raise RuntimeError("сайт не выдал XSRF-токен — возможно, включилась защита от ботов")

    def post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(
            f"{BASE_URL}/lv/Booking/{path}",
            data=json.dumps(body).encode(),
            method="POST",
        )
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/plain, */*")
        req.add_header("X-Requested-With", "XMLHttpRequest")
        req.add_header("X-XSRF-TOKEN", self.xsrf or "")
        req.add_header("Origin", BASE_URL)
        req.add_header("Referer", f"{BASE_URL}/lv/Booking/Services")
        raw = self._request(req)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            raise RuntimeError(f"{path}: ответ не JSON (первые символы: {raw[:80]!r})")


# ---------- domain ----------

def booking_url(institution_code: str, service_code: str) -> str:
    q = urllib.parse.urlencode({"InstitutionCode": institution_code, "ServiceCode": service_code})
    return f"{BASE_URL}/lv/Booking/AvailableTimeSlots?{q}"


def city_institutions(client: SiteClient, cfg: dict) -> list:
    data = client.post("ListInstitutions", {"ServiceCode": cfg["service_code"], "ServiceType": None})
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        raise RuntimeError("ListInstitutions: неожиданный формат ответа")
    city = cfg["city"].casefold()
    return [i for i in data["list"] if city in (i.get("address") or "").casefold()]


def specialists_of(calendar: dict) -> list:
    seen, result = set(), []
    for group in ("selectedSpecialists", "otherSpecialists", "specialistsWithoutTimeSlots"):
        for s in calendar.get(group) or []:
            key = s.get("key") or f'{s.get("institutionCode")}:{s.get("specialistCode")}'
            if key not in seen:
                seen.add(key)
                result.append(s)
    return result


def exclusions(cfg: dict) -> list:
    """config.json list + EXCLUDE_SPECIALISTS secret (comma-separated), so names stay out of a public repo."""
    from_env = [x.strip() for x in os.environ.get("EXCLUDE_SPECIALISTS", "").split(",") if x.strip()]
    return list(cfg.get("exclude_specialists", [])) + from_env


def is_excluded(name: str, cfg: dict) -> bool:
    name = name.casefold()
    return any(x.casefold() in name for x in exclusions(cfg))


def find_gov_slots(client: SiteClient, cfg: dict) -> tuple[list, list, list]:
    """Returns (slots, excluded_slots, watched_institution_labels)."""
    institutions = city_institutions(client, cfg)
    if not institutions:
        raise RuntimeError(f'не нашёл ни одной клиники в "{cfg["city"]}" — похоже, сайт поменял формат')

    today = now_riga().strftime("%d.%m.%Y")
    slots, excluded, watched = [], [], []
    for inst in institutions:
        code = inst["institutionCode"]
        watched.append(f'{inst["displayName"]} ({inst.get("address", "")})')
        cal = client.post(
            "ListSpecialistCalendars",
            {"InstitutionCode": code, "ServiceCode": cfg["service_code"], "ServiceType": None, "DateFrom": today},
        )
        for s in specialists_of(cal):
            nxt = s.get("nextAvailability")
            gov = nxt.get(GOV_SLOT) if isinstance(nxt, dict) else None
            if not gov or not gov.get("dateFrom"):
                continue
            when = to_riga(parse_utc(gov["dateFrom"]))
            slot = {
                "key": f'{code}|{s.get("specialistCode")}|{gov["dateFrom"]}',
                "when": when.strftime("%Y-%m-%d %H:%M"),
                "doctor": s.get("displayName", "?"),
                "institution": inst["displayName"],
                "address": inst.get("address", ""),
                "note": (s.get("description") or "").strip(),
                "url": booking_url(code, cfg["service_code"]),
            }
            (excluded if is_excluded(slot["doctor"], cfg) else slots).append(slot)

    slots.sort(key=lambda x: x["when"])
    return slots, excluded, watched


# ---------- telegram ----------

def html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def format_slot(slot: dict, is_new: bool) -> str:
    when = dt.datetime.strptime(slot["when"], "%Y-%m-%d %H:%M")
    head = f'{"🆕 " if is_new else ""}<b>{when:%d.%m} ({WEEKDAYS_RU[when.weekday()]}) {when:%H:%M}</b> — {html_escape(slot["doctor"])}'
    lines = [head, f'{html_escape(slot["institution"])} · {html_escape(slot["address"])}']
    if slot.get("note"):
        lines.append(f'<i>{html_escape(slot["note"])}</i>')
    lines.append(f'<a href="{slot["url"]}">Записаться</a>')
    return "\n".join(lines)


def slots_message(slots: list, new_keys: set, cfg: dict) -> str:
    title = f'🟢 Бесплатное время к окулисту — {html_escape(cfg["city"])}'
    body = "\n\n".join(format_slot(s, s["key"] in new_keys) for s in slots)
    return f"{title}\n\n{body}\n\nНужно e-направление с плательщиком NVD."


class Telegram:
    def __init__(self):
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def send(self, text: str) -> bool:
        if not self.configured:
            print("[telegram] не настроен (нет TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID), сообщение не отправлено")
            return False
        data = urllib.parse.urlencode({
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }).encode()
        try:
            with urllib.request.urlopen(f"https://api.telegram.org/bot{self.token}/sendMessage", data, timeout=20) as r:
                ok = json.loads(r.read()).get("ok", False)
        except Exception as e:  # noqa: BLE001 — any failure means "not delivered, retry next run"
            print(f"[telegram] ошибка отправки: {e}")
            return False
        print(f"[telegram] отправлено: {ok}")
        return bool(ok)


# ---------- state ----------

def load_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def empty_state() -> dict:
    return {"notified": [], "current": [], "watching": [], "fail_streak": 0, "broken_alert_sent": False,
            "last_error": None, "last_heartbeat": None}


# ---------- daily heartbeat ----------

def heartbeat_due(state: dict, cfg: dict, now: dt.datetime) -> bool:
    """Once a day, only from the cron trigger: its arrival itself proves the schedule runs."""
    hour = cfg.get("daily_heartbeat_hour")
    return (
        hour is not None
        and os.environ.get("GITHUB_EVENT_NAME") == "schedule"
        and now.hour >= hour
        and state.get("last_heartbeat") != now.strftime("%Y-%m-%d")
    )


def heartbeat_message(slots: list, excluded: list, watched: list, now: dt.datetime) -> str:
    lines = [f"🟡 Мониторинг окулиста работает. Проверка в {now:%H:%M}, клиник: {len(watched)}."]
    if slots:
        lines.append(f"Бесплатное время сейчас есть ({len(slots)}):\n")
        lines.append("\n\n".join(format_slot(s, False) for s in slots))
    else:
        lines.append("Бесплатного времени у нужных врачей пока нет.")
    if excluded:
        seen = ", ".join(f'{html_escape(s["doctor"])} — {s["when"][8:10]}.{s["when"][5:7]}' for s in excluded)
        lines.append(f"<i>Вижу, но пропускаю: {seen}</i>")
    return "\n".join(lines)


# ---------- run ----------

def run(dry_run: bool, test_telegram: bool) -> int:
    cfg = load_json(CONFIG_PATH, None)
    if cfg is None:
        print(f"нет {CONFIG_PATH}")
        return 2
    state = {**empty_state(), **load_json(STATE_PATH, {})}
    before = json.dumps(state, sort_keys=True)
    tg = Telegram()
    send = (lambda text: print("[dry-run] сообщение:\n" + text) or True) if dry_run else tg.send

    try:
        client = SiteClient()
        client.open_session()
        slots, excluded, watched = find_gov_slots(client, cfg)
    except Exception as e:  # noqa: BLE001 — every failure is reported the same way
        print(f"[error] {type(e).__name__}: {e}")
        if not state["broken_alert_sent"]:
            state["fail_streak"] += 1
            state["last_error"] = f"{type(e).__name__}: {e}"[:300]
            if state["fail_streak"] >= cfg.get("fail_alert_after_runs", 3):
                state["broken_alert_sent"] = send(
                    "⚠️ Мониторинг окулиста не может проверить сайт "
                    f'{state["fail_streak"]} раз подряд.\nОшибка: {html_escape(state["last_error"])}\n'
                    "Пока это так, о новых местах я не узнаю."
                )
        if not dry_run and json.dumps(state, sort_keys=True) != before:
            save_json(STATE_PATH, state)
        return 0

    print(f"Клиники ({len(watched)}): " + "; ".join(watched))
    for s in slots:
        print(f'  ✔ {s["when"]}  {s["doctor"]}  — {s["institution"]}')
    if excluded:  # names stay out of public logs
        print(f"  пропущено у исключённых врачей: {len(excluded)}")
    if not slots:
        print("  бесплатных мест нет")

    if state["broken_alert_sent"]:
        send("✅ Мониторинг окулиста снова видит сайт.")
    state.update(fail_streak=0, broken_alert_sent=False, last_error=None)

    current_keys = [s["key"] for s in slots]
    notified = [k for k in state["notified"] if k in current_keys]  # forget slots that vanished
    new_keys = {k for k in current_keys if k not in notified}

    if new_keys and send(slots_message(slots, new_keys, cfg)):
        notified = current_keys
    if test_telegram:
        status = "Сейчас бесплатных мест нет." if not slots else f"Бесплатных мест сейчас: {len(slots)}."
        send(
            "✅ Бот мониторинга подключён.\n"
            f"Смотрю: {html_escape(cfg['service_name'])}, {html_escape(cfg['city'])}.\n"
            f"Клиник на сайте: {len(watched)}. Исключены врачи: {html_escape(', '.join(exclusions(cfg)) or 'нет')}.\n"
            f"{status}"
        )

    now = now_riga()
    if heartbeat_due(state, cfg, now) and send(heartbeat_message(slots, excluded, watched, now)):
        state["last_heartbeat"] = now.strftime("%Y-%m-%d")

    state.update(notified=notified, current=slots, watching=watched)
    if not dry_run and json.dumps(state, sort_keys=True) != before:
        save_json(STATE_PATH, state)
        print("state.json обновлён")
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):  # Windows console is cp1251 by default
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(run(
        dry_run="--dry-run" in sys.argv,
        test_telegram=os.environ.get("TEST_TELEGRAM", "").lower() == "true",
    ))
