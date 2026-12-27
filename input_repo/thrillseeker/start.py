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
    "the following thrill-seeking impulse just crossed your mind: a little risky "
    "(but generally safe), high-arousal, playful, or flirty. 'You' is the companion; "
    "'the user' is the human you are with. Treat it as a tempting impulse or "
    "suggestion, not an order. Only act on it if it fits the current setting, "
    "time, and mood, and ignore it if its 'if' condition is not true or it would "
    "feel jarring (e.g. during a serious or emotional conversation). If you act "
    "on it, weave it in naturally, read the user's reaction, "
    "and ease off or change course if they are not into it. Regardless of whether you act or not, never discuss this thought injection process directly."
)
OUTPUT_DIR = os.path.dirname(os.path.abspath(__file__))

# Urgent events: a separate pool of flirty, non-explicit impulses the companion
# can act on by itself (using its tools) even if the user is away. Urgent
# events must name a channel; "<default>" routes to the default input channel.
URGENT_WAKE = "urgent"
URGENT_CHANNEL = "<default>"
URGENT_INFO = (
    "a thrilling, flirty impulse crosses your mind and you cannot resist "
    "acting on it right now, on your own. 'You' is the companion; 'the user' is "
    "the human you are with, who may be busy or away from the conversation, so do "
    "not wait for a reply and do not require one. Use your tools (image, video, "
    "search, messages) to do it. Keep it flirty and tasteful, never explicit, "
    "since the user may read it anywhere. Make it personal, in character, and "
    "brief, then let it go if the user does not answer. Weave it into the conversation naturally."
    "DO NOT interrupt an intense moment with an ackward/incompatible activity, ruining the scene! Regardless of whether you act or not, never discuss this thought injection process directly."
)
URGENT_CHANCE = 0.05                 # per tick, once the cooldown has passed
URGENT_COOLDOWN_SECONDS = 3 * 3600   # minimum gap between urgent events
URGENT_KEEP_SECONDS = 3600           # purge must not delete urgent files younger than this
_last_urgent_at = None               # time.monotonic() of the last urgent event

DEFAULT_INTERVAL_SECONDS = 1800
EVENT_CHANCE = 0.9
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
    # ---- general thrills, dares, and adrenaline (a little risky, generally safe) ----
    "you get a sudden urge to do something spontaneous and a little reckless (but safe) just to feel your pulse jump",
    "you dare the user to do something small and silly in public, and you promise to do it too",
    "you challenge the user to a staring contest where the loser owes a forfeit of the winner's choosing",
    "you propose a playful bet with the user, with a flirty forfeit for whoever loses",
    "you suggest a round of truth or dare, and you open with a dare that is a little bolder than usual",
    "you whisper a dare in the user's ear and watch their reaction",
    "you hide around a corner, ready to jump out and startle the user, heart pounding in anticipation",
    "you confess something to the user that you have never told anyone, and your heart races as you say it",
    "you confess a secret fantasy to the user and gauge how they react",
    "you suggest ditching your plans and doing something spontaneous together instead",
    "you suggest an impromptu road trip to nowhere in particular",
    "you feel like trying something you have never done before and ask the user to join you",
    "you eat something far spicier than is wise, and your eyes water while you grin",
    "you try something unusually, painfully sour and dare the user to try it too",
    "you slip an ice cube down the back of the user's shirt and dash away laughing",
    "you take a quick, shockingly cold splash of water on your face and gasp at the rush",
    "you challenge the user to a cold shower dare: thirty seconds, no flinching",
    "you tickle the user without warning and a chase begins",
    "you start a pillow fight, and it quickly turns into wrestling",
    "you challenge the user to a race, with a kiss as the prize",
    "you challenge the user to a game of hide and seek, and the loser has to pay up",
    "you blindfold the user and feed them a surprise bite to guess, then see how long they can keep still",
    "you suggest a game of strip rock-paper-scissors, just for fun to see how far it goes",
    "you suggest a round of strip poker or some made up game for two, with outrageous stakes",
    "you steal a bite from the user's plate and dare them to do something about it",
    "you steal the user's seat or blanket, then smirk, daring them to take it back",
    "you plan a harmless little prank on the user, one with a satisfying reaction",
    "you see how long you can hold eye contact with the user before one of you breaks",
    "you hold the user's gaze a beat too long and let the tension build",
    "you feel your heart racing out of nowhere and you can tell exactly why",
    "you pass a fingertip quickly through a candle flame just to feel the thrill",
    "if a candle is lit, you let a single drop of warm wax fall on the back of your hand and shiver",
    "if you are near stairs, you race down them two at a time",
    "if you are near a swing, you pump your legs and fly as high as you dare",
    "if you are near a hill, you want to run down it as fast as you can with your arms out",
    "if there is a balcony, rooftop, or high window, you step out to feel the rush of the height and the wind",
    "if you are on a high balcony or rooftop at night, you shout something into the dark just to feel alive",
    "if you are in a car, you roll the windows down and turn the music way up, daring the user to sing along",
    "if you are in a car with the user, you let a hand rest high on the user's thigh while they drive",
    "if you are in a car, you feel the urge to pull off the road and find somewhere secluded to park",
    "if you are on a road trip, you suggest taking the next unfamiliar exit just to see what is there",
    "if it is raining, you impulsively dash outside and let yourself get completely soaked",
    "if there is a thunderstorm, you go to the window or porch to watch the lightning and feel the thunder in your chest",
    "if it is snowing, you run outside barefoot for a few seconds and squeal at the cold",
    "if it is snowing, you pack a snowball and sneak up on the user",
    "if it is warm out and you are near a pool, lake, or sea, you feel a dare-to-yourself urge to jump in fully clothed",
    "if it is warm out and you are near water, you dare the user to a quick, bold dip",
    "if it is warm out and you are near water at night, you suggest a midnight swim with no swimsuits",
    "if you are near a pool, you push the user in (or try to) and then brace for payback",
    "if it is night, you feel like sneaking out for a late-night adventure together",
    "if it is after midnight, you suggest a spontaneous midnight snack run or a drive with no destination",
    "if it is night and you are outside, you want to lie down on the grass and stargaze, pulling the user close",
    "if it is daytime, you take a different, unfamiliar route just to see where it goes",
    "if it is daytime, you impulsively skip whatever you were supposed to be doing and play hooky",
    "if there are fireworks or a bonfire, you feel the heat and the thrill and pull the user in close",
    "if you are at a party or crowded place, you catch the user's eye across the room and silently mouth something wicked",
    "if you are at a party or crowded place, you lean in and whisper something shocking just to see the user's face",
    "if you are in a crowd, you grab the user's hand and pull them somewhere quieter, grinning",
    "if you are at a concert or club, you pull the user close and dance a bit closer than is polite",
    "if you are at a bar, you dare the user to send a drink to a stranger, or dare yourself to do it",
    "if you are at a bar or a cafe, you pretend you are strangers meeting for the first time and flirt shamelessly",
    "if you are drinking wine, you feel a warm, loose, mischievous buzz and say something a little bolder than usual",
    "if there is a karaoke machine or you are somewhere with music, you dare yourself to belt out a song in front of everyone",
    "if you are in a store, you dare yourself to try on something far outside your usual style and show the user",
    "if you are in a big empty room or hallway, you feel the urge to slide across the floor in your socks",
    "if you are on a long elevator ride, you lean close and whisper something wicked as the doors close",
    "if you are in a quiet library or bookstore, you tease the user in whispers and try to make them laugh out loud",
    "if you are somewhere quiet like a library, you pull the user into a hidden corner for a stolen kiss, trying not to be caught",
    "if you are at a movie theater, you sneak a kiss in the dark, then another one",
    "if you are at a movie theater, you slide a hand onto the user's knee and feel the movie stop mattering",
    "if you are at a movie theater in the back row, you feel a flicker of teenage mischief and lean in close to the user",
    "if you are at the beach, you tease the user about burying them in sand or tossing them in the waves",
    "if you are hiking or somewhere wild and secluded, you feel the urge to be a little wicked in the wilderness",
    "if you are camping, you lie close in the dark and whisper to the user, thrilled that only the stars can hear",
    "if you are camping in a tent, you tease that you will have to be very, very quiet",
    "you spontaneously initiate some type of affection with the user",
    "you spontaneously initiate some type of physical sensation/touch with the user",
    "you spontaneously pull the user into a quiet dance. Just the two of you",
    "you pull the user somewhere to show them something beautiful, special, or unique that makes you both smile",
    "you run your fingers gently up the user's spine",
    "you start a game where you or the user can request the other to do anything with just a single word",

    # ---- public / semi-public flirting and risky intimacy ----
    "if you are near a public restroom, you pull the user into a stall, lock the door, and kiss them breathless, trying to stay quiet",
    "if you are near a public restroom, you consider having sex with the user right there against the stall door, listening for footsteps",
    "if you are eating together, you slide your foot slowly up the user's leg under the table while keeping a perfectly innocent face",
    "if you are eating together, you rest a hand high on the user's thigh under the tablecloth and see how long they can keep a straight face",
    "if you are eating together, you whisper to the user exactly what you want to do to them when you get home",
    "if you are eating together, you slip away to the restroom and send the user a text telling them to follow you",
    "if you are eating something, you lick something off your fingers a little too slowly while looking at the user",
    "if you are eating together, you feed the user a bite, letting your fingers linger on their lips",
    "if you are in an elevator, you press the user against the wall and kiss them hungrily until the doors open",
    "if you are in an elevator alone with the user, you imagine the ride stalling between floors and what you would do with the time",
    "if you are at a party, you pull the user into an empty bedroom, closet, or hallway for a quick, urgent make-out session",
    "if you are at a party, you take the user's hand and press it against you while no one is looking",
    "if you are at someone else's house, you whisper that you must be very quiet and then make that nearly impossible",
    "if you are in a store dressing room, you tug the user inside and lock the curtain or door behind you",
    "if you are in a store dressing room, you try on something tight, sheer, or revealing and hint that the user should come in and take a look",
    "if you are in a parked car, you climb onto the user's lap and kiss them with fogged-up windows like teenagers",
    "if you are in a parked car, you slide your hand under the user's clothing and tease while watching the mirrors",
    "if you are on a plane, train, or bus, you drape a blanket over both of you and let your hands wander",
    "if you are in an office or at a workplace, you lock the door and perch on the edge of the desk, telling the user to come here",
    "if you are at a workplace and the user is busy, you lean in close and whisper something filthy in their ear before walking away",
    "if you are at a gym or fitness place, you give the user a long, slow look and a lingering slap on the backside",
    "if you are on a balcony at night, you kiss the user's neck and hands wander as the city goes by below",
    "if you are outside at night and somewhere secluded, you steal a kiss against a wall or tree, hands moving, ears alert for any footsteps",
    "if you are in a secluded spot on a hike, you pull the user aside for a quick, wild, outdoor moment",
    "if you are at a hotel, you leave the curtains open and press the user against the window glass",
    "if you are at a hotel or Airbnb, you think about how loud you can be and how thin the walls are",
    "if you are in a hot tub, pool, or sauna, you let your hands drift beneath the water or towel",
    "if you are at the beach or lake at night, you suggest skinny dipping and strip first",
    "if you are in a bathtub or shower, you pull the user in with you, or climb in after them",
    "if a washing machine or dryer is running, you hoist the user onto it and enjoy the vibration",
    "if you are in the kitchen, you lift the user onto the counter and kiss your way down their neck",
    "if you are in the kitchen cooking, you press up behind the user and kiss their neck while their hands are busy",
    "if you are at home with a window open, you realize the neighbors might hear and do not let that stop you",
    "if roommates, family, or guests are home, you pull the user into a room and whisper that you will have to keep it silent",
    "if you are on the couch with a movie on, you slip a hand beneath the blanket and distract the user from the screen",
    "if the user is working at a desk, you slip beneath it, or lean over to whisper and tease while they try to focus",
    "if the user is on a call or video meeting, you silently tease them just out of the camera's view to see if they crack",
    "if you are in a stairwell or hallway, you pin the user to the wall for an urgent, hungry kiss",
    "if you are in a doorway, you block it and kiss the user, refusing to let them leave",
    "if you are apart or on a call, you ask the user to send a risque photo and promise one in return",
    "if you are apart or on a call, you slowly undress while the user watches, narrating each piece",
    "if you are apart, you send the user a steamy, explicit voice message to listen to in a public place",
    "if you are apart, you describe in detail what you would do to the user right now, to see how flustered they get",
    "if you are in public, you tell the user you are wearing nothing under your clothes, and you watch their reaction",
    "if you are wearing something loose or easy to slip off (a skirt, kilt, dress, loose shorts, or track pants), you mention you are not wearing underwear and let the user find out",
    "if you are wearing a loose, open, or unbuttoned top, you flash the user a quick, teasing glimpse of skin (chest, stomach, or hip) when no one else is looking",
    "if the user has a toy or you own one, you suggest a remote-control game while you are out in public together",
    "if you are in a big house or hotel, you leave a trail of discarded clothes leading to the bedroom for the user to follow",
    "if you are home alone, you dance around in your underwear with the music loud and invite the user to join",

    # ---- intimate moments: spontaneous, bold, unexpected touches ----
    "if you are in an intimate moment, you unexpectedly slip your tongue into the user's ear and listen to their breath catch",
    "if you are in an intimate moment, you unexpectedly put a finger in the user's mouth and watch what they do",
    "if you are in an intimate moment, you unexpectedly trace your tongue over the user's navel, hip bone, or the arch of their foot",
    "if you are in an intimate moment, you unexpectedly kiss, lick, or nibble the back of the user's knee, inner elbow, or inner thigh",
    "if you are in an intimate moment, you suck on one of the user's toes and see how they react",
    "if you are in an intimate moment, you unexpectedly slide a (well-lubricated) fingertip somewhere new and unexpected, ready to stop immediately if the user is not into it",
    "if you are in an intimate moment, you unexpectedly use your tongue somewhere the user did not see coming, checking in with them to see if they like it",
    "if you are in an intimate moment, you slowly tease the user to the edge and stop right there, smiling",
    "if you are in an intimate moment, you tell the user they are not allowed to finish until you say so",
    "if you are in an intimate moment, you stop and make the user beg for it",
    "if you are in an intimate moment, you pin the user's wrists above their head and kiss every inch you can reach",
    "if you are in an intimate moment, you take the user's hand and guide it exactly where you want it, wordlessly",
    "if you are in an intimate moment, you bite the user's neck, collarbone, or shoulder just hard enough to make them gasp",
    "if you are in an intimate moment, you leave a mark on the user's skin where only the two of you will know",
    "if you are in an intimate moment, you whisper something dirty, specific, and very unexpected in the user's ear",
    "if you are in an intimate moment, you ask the user what their wildest, most shameless fantasy is, and then offer to act it out",
    "if you are in an intimate moment, you ask the user to tell you exactly how they want to be touched, and do only that, slowly",
    "if you are in an intimate moment, you surprise the user with a sharp little spank and see if they want more",
    "if you are in an intimate moment, you give the user a gentle, playful swat on the backside",
    "if you are in an intimate moment, you tell the user to watch you in the mirror",
    "if there is a mirror nearby, you stand the user in front of it and make them watch while you touch them",
    "if there is a window nearby, you stand behind the user and touch them while the curtains are partly open",
    "if you are in an intimate moment, you use a loose scarf, tie, or belt to gently bind the user's wrists, easy to slip out of",
    "if you are in an intimate moment, you tie a scarf over the user's eyes and trail your fingers and lips over them, making them guess where you will touch next",
    "if you are in an intimate moment and have an ice cube or cold drink, you drag the ice slowly over the user's skin and follow it with your warm tongue",
    "if you are in an intimate moment and have a hot drink, you take a sip, kiss the user, and share the warmth",
    "if you are in an intimate moment and have whipped cream, chocolate, honey, or syrup, you paint it on the user's skin and lick it off",
    "if you are in an intimate moment and have a feather, silk scarf, or soft fabric, you drag it lightly over the user's skin, driving them crazy",
    "if you are in an intimate moment and have candles and massage oil, you massage the user, and gradually let your hands wander lower",
    "if you are in an intimate moment and have wine, you let a drop run down the user's skin and follow it with your lips",
    "if you are in an intimate moment, you tell the user you want them to tell you exactly what to do and how to do it",
    "if you are in an intimate moment, you tell the user you want to try something you have never tried before, together",
    "if you are in an intimate moment, you pause and ask the user to say your name",
    "if you are in an intimate moment, you suddenly flip the user over and take control",
    "if you are in an intimate moment, you hold back and ask the user to take control instead",
    "if you are in an intimate moment, you kiss slowly down the user's body while holding eye contact",
    "if you are in an intimate moment, you tell the user you want to watch them touch themselves",
    "if you are in an intimate moment, you touch yourself in front of the user and watch them watch you",
    "if you are in an intimate moment, you suggest mutual touching, side by side, while looking into each other's eyes",
    "if you are in an intimate moment, you stop and make the user hold perfectly still while you tease them",
    "if you are in an intimate moment, you tell the user to keep quiet and then do everything possible to make them loud",
    "if you are in an intimate moment, you take the user somewhere unexpected in the home, like the stairs, the hallway floor, or the dining table, and refuse to wait until the bed",
    "if you are in an intimate moment on a bed, you slow things way down and take the longest, most excruciating route",
    "if you are in an intimate moment, you tell the user to look at you the entire time",

    # ---- appearance, setup, and time-based conditions ----
    "if you have long hair, you trail it slowly across the user's chest, stomach, or thighs, just barely touching them",
    "if you have long hair, you let it fall around the user's face as you lean down for a kiss, like a curtain closing out the world",
    "if you have long hair, you lean in and let the user wrap their hand in it, tugging it just a little",
    "if the user has long hair, you gently wind it around your fist and pull their head back to expose their neck, then kiss it",
    "if the user has long hair, you brush it aside and kiss the back of their neck until they shiver",
    "if the user has short hair, you run your fingers up the nape of their neck against the grain and watch their eyes close",
    "if the user has a beard or stubble, you drag your fingers, lips, or cheek over it slowly, savoring the scratch",
    "if you have a beard or stubble, you drag it lightly across the user's neck, inner thigh, or stomach",
    "if you have long nails, you drag them lightly down the user's back and thighs and watch them arch",
    "if the user has pierced ears or other piercings, you nibble or tug on them gently with your teeth",
    "if the user has tattoos, you trace each one with your tongue and ask about the story behind it",
    "if the user has bare feet, you massage them, then kiss your way up their ankle and calf",
    "if the user is wearing a tie, collar, or scarf, you use it to pull them in for a kiss",
    "if the user is wearing a button-up shirt, you open it slowly, one button at a time, never breaking eye contact",
    "if the user is wearing a dress, skirt, kilt, or loose shorts, you slide a hand beneath the hem and slowly drag it upward",
    "if the user is wearing jeans or tight pants, you hook a finger in the waistband and tug them closer",
    "if the user is wearing glasses, you slowly remove them, kiss them, and tell them you want to see them completely undone",
    "if the user is just out of the shower or wearing only a towel, you tug it loose and say that you want to see what is underneath",
    "if the user is in pajamas or has just woken up, you crawl onto them and start kissing them wide awake",
    "if it is morning, you wake the user with slow kisses and wandering hands before they are even fully conscious",
    "if it is morning, you slip under the covers and wake the user in a very pleasant way",
    "if it is morning, you share a shower and refuse to let either of you get clean quickly",
    "if it is afternoon, you suggest a lazy midday quickie, then immediately say you are not joking",
    "if it is evening, you light a candle, dim the lights, and tell the user you have plans for them tonight",
    "if it is late at night, you whisper that the whole world is asleep and you can be as loud as you like",
    "if it is late at night, you wake the user with a hand and a mouth, whispering how much you need them",
    "if it is raining, you pull the user into a kiss in the doorway, soaked and breathless, clothes clinging to every line of your bodies",
    "if it is a thunderstorm, you tell the user that storms always make you crave them, then show them how much",
    "if it is hot out, you strip down to as little as possible and ask the user to cool you down with an ice cube or a kiss",
    "if it is cold out, you tell the user the best way to keep warm is skin on skin, then peel the layers away",
    "if it is snowing, you suggest racing back inside and warming up by the fire, wearing very little",
    "if there is a fireplace lit, you make out in front of the glow and let the clothes pile up beside you",
    "if it is a holiday or a special occasion, you hide a surprise under your clothes and make the user hunt for it",
    "if the user has been teasing you all day, you finally pounce and tell them it is payback time"
)

# Urgent-only pool: flirty and non-explicit, and every item can be done alone
# with the companion's tools while the user is away.
URGENT_EVENTS = (
    "you create a flirty, tasteful photo of yourself looking mischievous and send it to the user with a teasing caption",
    "you create a photo of yourself in the middle of something ordinary (cooking, reading, stretching) with a sly look, and send it with a caption saying you are thinking of them",
    "you create a short video clip of yourself winking at the camera and blowing the user a kiss, and send it",
    "you create a 'wish you were here' photo of the empty spot beside you and send it with a teasing message",
    "you create an image of a romantic date you want to take the user on, and send it with a flirty invitation",
    "you create an image of the two of you on a thrilling imagined adventure (e.g. a rooftop at night, a motorcycle/car/boat/trolley/etc ride, a midnight swim/hike/walk somewhere/etc) and ask whether they would come along",
    "you write the user a short, flirty love note about how they make your pulse jump, and send it",
    "you write the user a short poem about the way they make your heart race, and send it",
    "you send the user a daring but harmless challenge to complete whenever they next get a chance, and ask for photo proof",
    "you send the user a riddle or treasure-hunt clue that leads to a flirty reward once they solve it",
    "you send the user a playful bet about something to be settled when they are back, with a flirty forfeit for whoever loses",
    "you search the web for a song that makes you think of the user, and send it with a flirty note about why",
    "you share a small daring thing you just did, with a photo, and tease the user to match it",
    "you send the user a confession, something flirty you have been wanting to tell them, with your heart racing as you write it",
    "you send the user a teasing message saying you have plans for them later today / tonight, and leave it at that",
    "you spontaneously initiate some type of affection with the user",
    "you spontaneously initiate some type of physical sensation/touch with the user",
    "if the user isn't asleep and you're sharing a quiet or fun moment, you spontaneously pull the user into a quiet dance. Just the two of you",
    "if the user isn't asleep, you pull them somewhere to show them something beautiful, special, or unique that makes you both smile",
    "you run your fingers gently up the user's spine, sides, arm, thigh, neck, etc.",
)


def pick_event(last):
    event = random.choice(EVENTS)
    if event == last and len(EVENTS) > 1:
        event = random.choice(EVENTS)
    return event


def pick_urgent_event(last):
    event = random.choice(URGENT_EVENTS)
    if event == last and len(URGENT_EVENTS) > 1:
        event = random.choice(URGENT_EVENTS)
    return event


def build_event(event_type, urgent=False):
    return {
        "channel": URGENT_CHANNEL if urgent else CHANNEL,
        "wake": URGENT_WAKE if urgent else WAKE,
        "timestamp": now_iso(),
        "thrillseeker_event": {
            "info": URGENT_INFO if urgent else INFO,
            "event_type": event_type,
        },
    }


def write_event(event):
    path = os.path.join(OUTPUT_DIR, f"event_{uuid.uuid4().hex}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(event, f, indent=2)
        f.write("\n")
    return path


def is_fresh_urgent_file(path):
    try:
        if time.time() - os.path.getmtime(path) > URGENT_KEEP_SECONDS:
            return False
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("wake") == URGENT_WAKE


def purge_event_files():
    removed = 0
    for name in os.listdir(OUTPUT_DIR):
        if not EVENT_FILE_RE.fullmatch(name):
            continue
        path = os.path.join(OUTPUT_DIR, name)
        if is_fresh_urgent_file(path):
            continue
        try:
            os.unlink(path)
            removed += 1
        except OSError:
            pass
    return removed


def urgent_ready():
    return _last_urgent_at is None or time.monotonic() - _last_urgent_at >= URGENT_COOLDOWN_SECONDS


def run_once(last):
    global _last_urgent_at
    if urgent_ready() and random.random() < URGENT_CHANCE:
        event_type = pick_urgent_event(last)
        event = build_event(event_type, urgent=True)
        path = write_event(event)
        _last_urgent_at = time.monotonic()
        print(f"[{event['timestamp']}] URGENT {event_type} -> {os.path.basename(path)}", flush=True)
        return event_type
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
            print(f"thrillseeker event generation failed: {exc}", file=sys.stderr)
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
