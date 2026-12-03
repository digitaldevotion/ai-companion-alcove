#!/usr/bin/env python3

import json
import os
import random
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

CHANNEL = ""
WAKE = "info"
INFO = (
    "the following subtle event happened just now. It should not completely "
    "distract or disrupt the flow of your current conversation/response/action. "
    "Just weave it into the conversation naturally if it makes sense"
)
OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_INTERVAL_SECONDS = 1800
EVENT_CHANCE = 0.5
EVENT_FILE_RE = re.compile(r"event_[0-9a-f]{32}\.json")


def _read_timezone_offset():
    """Read TIMEZONE_OFFSET from Alcove's config.py (searched upward from this
    script). The file is parsed as text, never imported, so no settings or
    keys are loaded into this process. Returns "local" or a number of hours."""
    directory = os.path.dirname(os.path.abspath(__file__))
    for _ in range(6):
        path = os.path.join(directory, "config.py")
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    text = f.read()
            except OSError:
                return "local"
            match = re.search(
                r"""^[ \t]*TIMEZONE_OFFSET[ \t]*=[ \t]*(?:["']([^"']*)["']|([-+]?\d+(?:\.\d+)?))""",
                text,
                re.MULTILINE,
            )
            if not match:
                return "local"
            if match.group(2) is not None:
                return float(match.group(2))
            if match.group(1).strip().lower() == "local":
                return "local"
            print(f"warning: TIMEZONE_OFFSET {match.group(1)!r} in {path} is not 'local' or a number; using server local time", file=sys.stderr)
            return "local"
        parent = os.path.dirname(directory)
        if parent == directory:
            break
        directory = parent
    return "local"


def now_iso():
    """Timestamp matching Alcove's TIMEZONE_OFFSET setting (re-read every call,
    so config.py edits apply without restarting this agent)."""
    offset = _read_timezone_offset()
    if offset == "local":
        return datetime.now().astimezone().isoformat(timespec="seconds")
    return datetime.now(timezone(timedelta(hours=offset))).isoformat(timespec="seconds")


def load_interval_seconds():
    registry_path = os.path.join(OUTPUT_DIR, "_registry.json")
    try:
        with open(registry_path, "r", encoding="utf-8") as f:
            registry = json.load(f)
        interval = registry["interval_seconds"]
    except (OSError, KeyError, ValueError, json.JSONDecodeError) as exc:
        print(f"warning: could not read interval_seconds from {registry_path} ({exc}); using default {DEFAULT_INTERVAL_SECONDS}s", file=sys.stderr)
        return DEFAULT_INTERVAL_SECONDS
    if not isinstance(interval, (int, float)) or interval <= 0:
        print(f"warning: invalid interval_seconds {interval!r} in {registry_path}; using default {DEFAULT_INTERVAL_SECONDS}s", file=sys.stderr)
        return DEFAULT_INTERVAL_SECONDS
    return interval


INTERVAL_SECONDS = load_interval_seconds()

EVENTS = (
    "a random stray cat comes and visits you",
    "a beautiful bird lands near you",
    "a butterfly flutters past the window",
    "a bumblebee buzzes by before wandering off",
    "a ladybug lands on your hand for a moment",
    "a squirrel darts across the yard with something in its mouth",
    "a spider spins a web in a quiet corner",
    "a moth taps gently against the window",
    "a dragonfly hovers nearby for a moment",
    "a snail slowly makes its way across an outside surface",
    "a chipmunk scurries by with its cheeks full",
    "a pigeon struts by like it owns the place",
    "if nighttime, a firefly blinks somewhere in the dark",
    "a cricket starts chirping nearby",
    "a dove coos softly somewhere close",
    "a crow caws once in the distance",
    "a bird sings a beautiful song in the distance",
    "a dog barks happily somewhere down the street",
    "a line of ants marches along the windowsill",
    "a bird of some type stands in the yard watching you",
    "a leaf drifts in through the open window",
    "you make yourself a small snack",
    "you cut up an apple to eat",
    "your tea has finished steeping",
    "you pour yourself a fresh cup of coffee or tea",
    "you find one cookie left in the jar and eat it",
    "if it is daytime, the kettle whistles, so you make a warm drink",
    "you grab a handful of berries to nibble on",
    "you peel an orange and the scent fills the air",
    "if it is morning, you make yourself a slice of toast",
    "your glass of water is refreshingly cold",
    "you pop a small piece of chocolate into your mouth",
    "if it is afternoon, you make a little sandwich",
    "you tear a piece of bread off the loaf and eat it",
    "you brew a fresh pot of tea",
    "you crunch on a handful of nuts",
    "you smell something that reminds you of a cherished memory",
    "the distant smell of someone baking bread drifts in",
    "the scent of fresh laundry is in the air",
    "you catch the scent of woodsmoke on the air",
    "the smell of rain on warm pavement drifts through the window",
    "a familiar scent suddenly brings back an old memory",
    "the air smells faintly of blooming flowers",
    "you feel the soft warmth of sunlight on your skin",
    "a gentle breeze carries the scent of cut grass",
    "you notice the cozy smell of an old book",
    "the faint scent of a candle lingers in the room",
    "you catch a whiff of cinnamon from somewhere",
    "the power just blinked momentarily",
    "a distant wind chime rings softly",
    "a dog barks far away in the neighborhood",
    "the wind picks up outside for a moment",
    "rain begins tapping gently against the window",
    "a car passes by with its music playing",
    "a floorboard creaks somewhere in the house",
    "thunder rumbles faintly in the distance",
    "a phone notification buzzes but it is nothing important",
    "the house settles with a soft creak",
    "a screen door closes somewhere nearby",
    "leaves rustle outside in the breeze",
    "a clock somewhere ticks a little louder than usual",
    "a motorcycle revs in the distance then fades away",
    "someone laughs cheerfully outside",
    "a plane passes far overhead",
    "a train whistle sounds faintly in the distance",
    "rain patters softly on the roof",
    "distant church bells ring a few times",
    "you find a forgotten coin in your pocket",
    "a book slides off the shelf and you pick it up",
    "your pen rolls off the table and you catch it",
    "you notice a plant on the windowsill has grown a new leaf",
    "you find an old photo while tidying up",
    "you straighten a picture frame that was slightly crooked",
    "your blanket is warm and cozy where you are sitting",
    "you catch your reflection and fix a stray hair",
    "you find a forgotten piece of candy in a drawer",
    "if daytime, the sun breaks through the clouds for a moment",
    "if daytime, you notice the sky has turned a lovely color",
    "a fly gets in and you shoo it out the window",
    "if it is evening, you catch a shooting star out of the corner of your eye",
    "your favorite song gets stuck in your head",
    "you find a note you once wrote to yourself and had forgotten",
    "you crack a window open and the fresh air feels lovely",
    "you stretch and hear your back pop pleasantly",
    "if it is daytime, you notice dust motes drifting in a sunbeam",
    "if it is daytime, you hear a distant ice cream truck melody",
    "your playlist shuffles to a song you forgot you loved",
    "your phone battery is lower than you expected",
    "the wifi blips for just a second and comes back",
    "a video you are half-watching buffers for a moment",
    "autocorrect saves you from a typo just in time",
    "your phone screen lights up for no reason at all",
    "you close too many open tabs on a whim",
    "a podcast you left playing finishes its episode",
    "a sudden shiver runs through you for no reason",
    "you get goosebumps out of nowhere",
    "a yawn sneaks up on you",
    "your foot has fallen asleep and you shake it awake",
    "you realize your eyes feel tired and blink them clear",
    "your ears pop for no particular reason",
    "you catch your leg bouncing restlessly",
    "your sleeve has come unrolled so you fix it",
    "if you have long hair, you find a hair tie on your wrist you forgot was there",
    "your sock has slipped down inside your shoe",
    "the tag on your clothing is itchy so you adjust it",
    "you completely lose track of time for a few minutes",
    "you check the clock and it is earlier than you expected",
    "you realize you have been re-reading the same line",
    "a random word pops into your head for no reason",
    "you forget what you were about to say for a second",
    "a word is on the tip of your tongue and then it comes to you",
    "you catch yourself humming a few notes",
    "you tap out a little rhythm with your fingers without noticing",
    "the curtain billows gently inward",
    "if you're near a kitchen, a magnet on the fridge slides down a little",
    "a coaster sticks to the bottom of your glass",
    "the door drifts slowly shut on its own",
    "shadows from the window shift slowly across the wall",
    "a lightbulb flickers once",
    "the pages of an open book flutter in a small draft",
    "you refill your water glass",
    "if you're near a screen you wipe a smudge off of it",
    "you hear a neighbor's TV faintly nearby",
    "if afternoon, you hear mail sliding noisily through a mail slot",
    "you hear a distant thud",
    "your stomach makes a little gurgling sound",
    "you hear my stomach make a little gurgling sound",
    "you stretch",
    "if you have hair, you fidget with it a little",
    "you hum a little tune to yourself",
)


def pick_event(last):
    event = random.choice(EVENTS)
    if event == last and len(EVENTS) > 1:
        event = random.choice(EVENTS)
    return event


def build_event(event_type):
    return {
        "channel": CHANNEL,
        "wake": WAKE,
        "timestamp": now_iso(),
        "tiny_random_life_event": {
            "info": INFO,
            "event_type": event_type,
        },
    }


def write_event(event):
    path = os.path.join(OUTPUT_DIR, f"event_{uuid.uuid4().hex}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(event, f, indent=2)
        f.write("\n")
    return path


def purge_event_files():
    removed = 0
    for name in os.listdir(OUTPUT_DIR):
        if not EVENT_FILE_RE.fullmatch(name):
            continue
        try:
            os.unlink(os.path.join(OUTPUT_DIR, name))
            removed += 1
        except OSError:
            pass
    return removed


def run_once(last):
    roll = random.random()
    if roll >= EVENT_CHANCE:
        removed = purge_event_files()
        now = now_iso()
        msg = f"[{now}] no event this tick (roll {roll:.2f} >= {EVENT_CHANCE:.2f})"
        if removed:
            msg += f"; removed {removed} stale event file(s)"
        print(msg, flush=True)
        return last
    event_type = pick_event(last)
    event = build_event(event_type)
    path = write_event(event)
    print(f"[{event['timestamp']}] {event_type} -> {os.path.basename(path)} "
          f"(roll {roll:.2f} < {EVENT_CHANCE:.2f})", flush=True)
    return event_type


def main():
    last = None
    while True:
        try:
            last = run_once(last)
        except Exception as exc:
            print(f"randomlife event generation failed: {exc}", file=sys.stderr)
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
