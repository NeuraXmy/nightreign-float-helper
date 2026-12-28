"""Best-effort parsing of Steam's English public profile recent-game cards."""

import json
import re
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import urlsplit

_HOURS = r"((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)"


class _ProfileParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.divs: list[set[str]] = []
        self.target = False
        self.details: list[str] = []
        self.minutes: list[int] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div":
            classes = set(attrs.get("class", "").split())
            self.divs.append(classes)
            if "recent_game" in classes:
                self.target = False
                self.details = []
        if tag == "a" and any("game_info" in c for c in self.divs):
            url = urlsplit(attrs.get("href", ""))
            if url.hostname == "steamcommunity.com" and url.path.rstrip("/") == "/app/2622380":
                self.target = True

    def handle_data(self, data):
        if any("recent_game" in c for c in self.divs) and any("game_info_details" in c for c in self.divs):
            self.details.append(data)

    def handle_endtag(self, tag):
        if tag != "div" or not self.divs:
            return
        classes = self.divs.pop()
        if "recent_game" in classes and self.target:
            details = " ".join(self.details)
            match = re.search(rf"(?<![\d.,]){_HOURS}\s+(?:hrs?|hours?) on record\b", details)
            if not match:
                match = re.search(rf"(?:总时数|總時數)\s*{_HOURS}\s*(?:小时|小時)", details)
            if match:
                self.minutes.append(int(Decimal(match[1].replace(",", "")) * 60))


def parse_public_playtime(raw_data: bytes) -> int | None:
    """Return displayed (rounded by Steam) total minutes, never assume missing = 0."""
    parser = _ProfileParser()
    parser.feed(raw_data.decode("utf-8"))
    parser.close()
    return parser.minutes[0] if len(parser.minutes) == 1 else None


class _GamesListParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_script = False
        self.lists: list[list] = []

    def handle_starttag(self, tag, attrs):
        self.in_script = tag == "script"

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if not self.in_script:
            return
        match = re.search(r"(?m)^\s*(?:var\s+)?g_rgGames\s*=\s*(?=\[)", data)
        if match:
            games, _ = json.JSONDecoder().raw_decode(data, match.end())
            self.lists.append(games)


def parse_games_playtime(raw_data: bytes) -> int | None:
    """Read total hours from the public games list's embedded game records."""
    parser = _GamesListParser()
    parser.feed(raw_data.decode("utf-8"))
    parser.close()
    if len(parser.lists) != 1:
        return None
    rows = [
        game for game in parser.lists[0] if isinstance(game, dict) and str(game.get("appid")) == "2622380"
    ]
    if len(rows) != 1:
        return None
    hours = str(rows[0].get("hours_forever", "")).strip()
    return int(Decimal(hours.replace(",", "")) * 60) if re.fullmatch(_HOURS, hours) else None
