"""Remove expired MP3s that neither edition's RSS references."""

import argparse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET

import config

JST = timezone(timedelta(hours=9))
FEEDS = ("feed.xml", "feed_deep.xml")
# Keep the original episode shown in the deployment documentation.
PROTECTED_AUDIO = {Path("episodes/episode_1_20260217.mp3")}
AUDIO_PATTERNS = {
    "episodes": re.compile(r"episode_[0-9]+_([0-9]{8})\.mp3"),
    "episodes_deep": re.compile(r"deep_[0-9]+_([0-9]{8})\.mp3"),
}


def referenced_names(root: Path) -> set[str]:
    names = set()
    for feed in FEEDS:
        tree = ET.parse(root / feed).getroot()
        items = tree.findall("channel/item")
        if tree.tag != "rss" or not items:
            raise ValueError(f"{feed}: RSS has no episodes")
        for item in items:
            enclosures = item.findall("enclosure")
            if not enclosures:
                raise ValueError(f"{feed}: episode has no enclosure")
            for enclosure in enclosures:
                url = enclosure.get("url", "").strip()
                name = unquote(urlsplit(url).path).rsplit("/", 1)[-1]
                if not name:
                    raise ValueError(f"{feed}: enclosure has no filename")
                names.add(name)
    return names


def find_candidates(root: Path, today: date, retention_days: int) -> list[Path]:
    if retention_days <= 0:
        raise ValueError("retention_days must be positive")
    cutoff = today - timedelta(days=retention_days)
    referenced = referenced_names(root)
    candidates = []
    for subdir, pattern in AUDIO_PATTERNS.items():
        folder = root / subdir
        if folder.is_symlink() or not folder.is_dir():
            continue
        for audio in sorted(folder.iterdir()):
            match = pattern.fullmatch(audio.name)
            if (
                not match
                or audio.name in referenced
                or audio.relative_to(root) in PROTECTED_AUDIO
                or audio.is_symlink()
                or not audio.is_file()
            ):
                continue
            stamp = match[1]
            try:
                day = date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:]))
            except ValueError:
                continue
            if day < cutoff:
                candidates.append(audio)
    return candidates


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path, help="Pages worktree containing both RSS feeds")
    parser.add_argument("--apply", action="store_true", help="Delete candidates instead of listing them")
    args = parser.parse_args()
    try:
        candidates = find_candidates(args.root, datetime.now(JST).date(), config.EPISODE_RETENTION_DAYS)
    except (OSError, ET.ParseError, ValueError) as exc:
        print(f"Skipping orphan MP3 cleanup: {exc}")
        return 0

    total = 0
    for audio in candidates:
        size = audio.stat().st_size
        if args.apply:
            audio.unlink()
        total += size
        print(f"{'Removed' if args.apply else 'Would remove'} {audio.relative_to(args.root)} ({size} bytes)")
    print(f"{'Removed' if args.apply else 'Candidates'}: {len(candidates)} MP3(s), {total} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
