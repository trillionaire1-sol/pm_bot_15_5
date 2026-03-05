#!/usr/bin/env python3.13
"""Send periodic Telegram reports for bot PnL parsed from bot.log.

Parses lines like:
- "SOL overlap window ended (period 1772515800), ..."
- "SOL resolved: ... | period PnL=10.81"
- "Period PnL: 10.81 | Cumulative PnL: 42.85"

For each "Period PnL" block, this script reports:
- timestamp (period unix seconds converted to datetime)
- market (BTC/ETH/SOL/...)
- period PnL
- cumulative PnL
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
from urllib import parse, request

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover
    ZoneInfo = None


OVERLAP_ENDED_RE = re.compile(
    r"^(?P<market>[A-Z]+) overlap window ended \(period (?P<period>\d+)\),"
)
RESOLVED_RE = re.compile(r"^(?P<market>[A-Z]+) resolved: .+\| period PnL=(?P<period_pnl>-?\d+(?:\.\d+)?)")
PERIOD_LINE_RE = re.compile(
    r"^Period PnL:\s*(?P<period_pnl>-?\d+(?:\.\d+)?)\s*\|\s*Cumulative PnL:\s*(?P<cumulative>-?\d+(?:\.\d+)?)"
)


@dataclass
class PnlEvent:
    line_no: int
    market: str
    period_unix: Optional[int]
    period_pnl: float
    cumulative_pnl: float


def parse_events(log_path: Path) -> List[PnlEvent]:
    events: List[PnlEvent] = []
    latest_period_by_market: Dict[str, int] = {}
    current_market: Optional[str] = None

    with log_path.open("r", encoding="utf-8", errors="replace") as f:
        for line_no, raw in enumerate(f, start=1):
            line = raw.strip()

            m = OVERLAP_ENDED_RE.match(line)
            if m:
                latest_period_by_market[m.group("market")] = int(m.group("period"))
                continue

            m = RESOLVED_RE.match(line)
            if m:
                current_market = m.group("market")
                continue

            m = PERIOD_LINE_RE.match(line)
            if m and current_market:
                market = current_market
                period_unix = latest_period_by_market.get(market)
                events.append(
                    PnlEvent(
                        line_no=line_no,
                        market=market,
                        period_unix=period_unix,
                        period_pnl=float(m.group("period_pnl")),
                        cumulative_pnl=float(m.group("cumulative")),
                    )
                )
                current_market = None

    return events


def to_datetime_str(period_unix: Optional[int], tz_name: str) -> str:
    if period_unix is None:
        return "unknown"

    tz = timezone.utc
    if ZoneInfo is not None:
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc

    dt = datetime.fromtimestamp(period_unix, tz=tz)
    return dt.strftime("%Y-%m-%d %H:%M:%S %Z")


def format_report(events: List[PnlEvent], tz_name: str) -> str:
    now = datetime.now(timezone.utc)
    header = f"PnL Report @ {now.strftime('%Y-%m-%d %H:%M:%S UTC')}"

    if not events:
        return header + "\nNo new PnL entries in this interval."

    lines = [header]
    for ev in events:
        dt_str = to_datetime_str(ev.period_unix, tz_name)
        lines.append(
            f"{dt_str} | {ev.market} | Period PnL: {ev.period_pnl:+.2f} | Cumulative PnL: {ev.cumulative_pnl:+.2f}"
        )
    return "\n".join(lines)


def send_telegram_message(token: str, chat_id: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = parse.urlencode({"chat_id": chat_id, "text": text}).encode("utf-8")
    req = request.Request(url, data=payload, method="POST")
    with request.urlopen(req, timeout=20) as resp:  # nosec B310
        if resp.status != 200:
            raise RuntimeError(f"Telegram API returned HTTP {resp.status}")


def load_state(state_file: Path) -> int:
    if not state_file.exists():
        return 0
    try:
        data = json.loads(state_file.read_text(encoding="utf-8"))
        return int(data.get("last_sent_line_no", 0))
    except Exception:
        return 0


def save_state(state_file: Path, last_sent_line_no: int) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"last_sent_line_no": last_sent_line_no}, indent=2),
        encoding="utf-8",
    )


def run_once(log_path: Path, state_file: Path, tz_name: str, token: str, chat_id: str, dry_run: bool) -> None:
    events = parse_events(log_path)
    last_sent_line_no = load_state(state_file)
    new_events = [e for e in events if e.line_no > last_sent_line_no]

    msg = format_report(new_events, tz_name)

    if dry_run:
        print(msg)
    else:
        send_telegram_message(token, chat_id, msg)

    max_line = last_sent_line_no
    if events:
        max_line = max(max_line, events[-1].line_no)
    save_state(state_file, max_line)


def main() -> int:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    log_file = Path(os.getenv("LOG_FILE", "bot.log")).resolve()
    state_file = Path(os.getenv("STATE_FILE", ".state/telegram_pnl_reporter.json")).resolve()
    tz_name = os.getenv("REPORT_TIMEZONE", "UTC").strip() or "UTC"
    interval_seconds = int(os.getenv("REPORT_INTERVAL_SECONDS", "900"))
    dry_run = os.getenv("DRY_RUN", "false").lower() in {"1", "true", "yes"}
    run_once_only = os.getenv("RUN_ONCE", "false").lower() in {"1", "true", "yes"}

    if not log_file.exists():
        print(f"Log file not found: {log_file}", file=sys.stderr)
        return 1

    if not dry_run and (not token or not chat_id):
        print("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required unless DRY_RUN=true", file=sys.stderr)
        return 1

    while True:
        try:
            run_once(log_file, state_file, tz_name, token, chat_id, dry_run)
        except Exception as e:
            err_msg = f"PnL reporter error: {e}"
            print(err_msg, file=sys.stderr)
            if not dry_run and token and chat_id:
                try:
                    send_telegram_message(token, chat_id, err_msg)
                except Exception:
                    pass

        if run_once_only:
            return 0

        time.sleep(max(interval_seconds, 60))


if __name__ == "__main__":
    raise SystemExit(main())
