"""A Commander Bracket hint computed from the published bracket rules (#171).

**What it is.** The lowest of Wizards' five Commander Brackets a deck's contents allow, worked out by the Vault from the things
Wizards' published rules name, each listed with its inputs and the rule behind it. It is a **floor**, not a placement and not a
power score: Wizards says the brackets are about what players intend and expect, "a tool to guide pregame conversations", and a
deck can sit above its floor. The answer is labelled ``computed`` (by the Vault) and carries Wizards' pages as its sources.

**The rules used (Wizards' update of 2026-12-14, read on 2026-12-19; the current text is on the pages in ``SOURCES``, checked every
night by a conformance test).** The five brackets are Exhibition, Battlecruiser, Clash, High-Power and Unlimited; the old Brackets 4
and 5 were merged into the new Bracket 5, and a new Bracket 4 sits between Clash and it.

* Game Changers (Wizards' list, flagged by Scryfall): none in Brackets 1 and 2, up to three in Bracket 3, up to six in Bracket 4, any
  number in 5. One to three set a floor of 3, four to six a floor of 4, more than six a floor of 5.
* Permanent Fast Mana (one of the five categories Wizards sorts the Game Changers into, listed in ``PERMANENT_FAST_MANA``; Scryfall
  does not carry the categories): none in Bracket 3, up to three in Bracket 4. One to three set a floor of 4, more a floor of 5.
  Sol Ring is not one ("not counted as Permanent Fast Mana").
* Mass land denial (Wizards, Feb 2025: cards that destroy, exile or bounce several lands, keep lands tapped or change the mana several
  lands make; Dec 2026: "No mass land denial" in Brackets 1 to 4): any such card sets a floor of 5. Found by the text rules in
  ``vault.role_rules``; Wizards publishes examples and a description, not a list.
* Extra turns (Wizards, Dec 2026: "No intent to take multiple extra turns" in Brackets 1 to 3, and "following the rule of no more than
  one extra-turn card per deck will generally get you there"): two or more extra-turn cards set a floor of 4. One sets none; whether
  the deck plans to recur it cannot be seen from the list, so it is said in ``NOT_COMPUTED``.
* Two-card combos (Wizards, Dec 2026: "No two-card combos" in Brackets 1 to 3; "If you want two-card combos, you need to move up to
  Bracket 4"): a two-card combo that Commander Spellbook says is infinite or wins the game sets a floor of 4.
* Tutors: **no floor.** Wizards removed the tutor limits from the brackets in Oct 2025 ("rely on Game Changers to catch the most
  efficient tutors"). Tutors are listed for information only; the efficient ones are already counted as Game Changers.

What it cannot see is listed in ``NOT_COMPUTED`` and repeated in every answer.
"""

from __future__ import annotations

from datetime import date

RULES_READ = date(2026, 12, 19)
SOURCES = [
    {"source": "Wizards of the Coast", "what": "Commander format page: the five brackets and the Game Changers list and limits",
     "url": "https://magic.wizards.com/en/formats/commander"},
    {"source": "Wizards of the Coast", "what": "Introducing Commander Brackets Beta (Feb 2025): mass land denial, extra turns, two-card combos by bracket",
     "url": "https://magic.wizards.com/en/news/announcements/introducing-commander-brackets-beta"},
    {"source": "Wizards of the Coast", "what": "Commander Brackets Beta Update (Oct 2025): expectations per bracket, tutor limits removed",
     "url": "https://magic.wizards.com/en/news/announcements/commander-brackets-beta-update-october-21-2025"},
    {"source": "Wizards of the Coast", "what": "Commander Brackets Beta Update (Dec 2026): renamed brackets, Game Changer and Permanent Fast Mana limits, combos and extra turns",
     "url": "https://magic.wizards.com/en/news/announcements/commander-brackets-beta-update-december-14-2026"},
]
# Wizards' "Permanent Fast Mana" Game Changers (the Commander format page, read 2026-12-19; the conformance test compares the page)
PERMANENT_FAST_MANA = frozenset({
    "Ancient Tomb", "Chrome Mox", "Gaea's Cradle", "Gemstone Caverns", "Grim Monolith", "Lion's Eye Diamond", "Mana Vault",
    "Mishra's Workshop", "Mox Amber", "Mox Diamond", "Mox Opal", "Serra's Sanctum",
})
PROVENANCE_ORIGIN = ("Commander Brackets and Game Changers: the commander format page, and the Feb 2025, Oct 2025 and Dec 2026 bracket announcements "
                     "(the pages are listed in vault.brackets.SOURCES)")
NOT_COMPUTED = [
    "intent: a deck can sit above its floor",
    "whether the deck plans to recur its one extra-turn card (only the number of extra-turn cards is counted)",
    "two-card combos Commander Spellbook does not list",
    "mass land denial worded in a way the text rules do not recognise",
    "how well tuned a deck is: Bracket 5 is about building to win, which card counts cannot show",
]
LABEL = ("Computed by the Vault from Wizards' published Commander Bracket rules: the lowest bracket this deck's contents allow. "
         "A floor, not a placement and not a power score.")
FLOOR_MEANS = {1: "nothing found rules out Bracket 1 (Exhibition), which is about theme and intent more than contents",
               2: "not Bracket 1 (Exhibition); at least Bracket 2 (Battlecruiser)",
               3: "at least Bracket 3 (Clash)",
               4: "at least Bracket 4 (High-Power): Bracket 3 and below do not allow this",
               5: "Bracket 5 (Unlimited): Bracket 4 and below do not allow this"}
RULE = {
    "game_changers": "Wizards: no Game Changers in Brackets 1 and 2, up to three in Bracket 3, up to six in Bracket 4, any number in Bracket 5",
    "fast_mana": "Wizards: no Permanent Fast Mana Game Changers in Bracket 3, up to three in Bracket 4, any number in Bracket 5 (Sol Ring is not one)",
    "mass_land_denial": "Wizards: no mass land denial in Brackets 1 to 4",
    "extra_turns": "Wizards: no intent to take multiple extra turns in Brackets 1 to 3; as a rule of thumb, no more than one extra-turn card",
    "two_card_combos": "Wizards: no two-card combos in Brackets 1 to 3",
    "tutors": "Wizards removed tutor limits from the brackets in Oct 2025; shown for information, no floor",
}


def game_changer_floor(count: int) -> int | None:
    """The floor the number of Game Changers alone sets: 3 for one to three, 4 for four to six, 5 above six."""
    return 5 if count > 6 else 4 if count > 3 else 3 if count else None


def _group(rule: str, cards: list[dict], floor: int | None) -> dict:
    return {"count": sum(c.get("quantity", 1) for c in cards), "cards": cards, "floor": floor, "rule": rule}


def hint(game_changers: list[dict], land_denial: list[dict], extra_turns: list[dict], tutors: list[dict], combos: dict | None) -> dict:
    """The hint from the inputs: each a list of ``{"name", "quantity", ...}`` cards; ``combos`` is the two-card combos found
    (``{"checked": True, "combos": [...]}``), or ``{"checked": False, "reason": ...}`` / None when they were not asked for."""
    n_gc = sum(c["quantity"] for c in game_changers)
    fast = [c for c in game_changers if c["name"] in PERMANENT_FAST_MANA]
    n_fast = sum(c["quantity"] for c in fast)
    n_turns = sum(c.get("quantity", 1) for c in extra_turns)
    inputs = {
        "game_changers": _group(RULE["game_changers"], game_changers, game_changer_floor(n_gc)),
        "fast_mana": _group(RULE["fast_mana"], fast, 5 if n_fast > 3 else 4 if n_fast else None),
        "mass_land_denial": _group(RULE["mass_land_denial"], land_denial, 5 if land_denial else None),
        "extra_turns": _group(RULE["extra_turns"], extra_turns, 4 if n_turns > 1 else None),
        "tutors": _group(RULE["tutors"], tutors, None),
    }
    if combos and combos.get("checked"):
        found = combos["combos"]
        inputs["two_card_combos"] = {"checked": True, "count": len(found), "combos": found, "floor": 4 if found else None,
                                     "rule": RULE["two_card_combos"],
                                     "note": "Two-card combos Commander Spellbook says are infinite or win the game; its own tag on each is shown as given."}
    else:
        reason = (combos or {}).get("reason") or "not asked for: pass include_combos to send the deck to Commander Spellbook"
        inputs["two_card_combos"] = {"checked": False, "count": None, "combos": [], "floor": None, "rule": RULE["two_card_combos"], "reason": reason}
    floors = [(i["floor"], name) for name, i in inputs.items() if i["floor"]]
    floor = max((f for f, _ in floors), default=1)
    why = [f"{name.replace('_', ' ')} ({inputs[name]['count']}) sets a floor of {f}" for f, name in sorted(floors, reverse=True)]
    if not inputs["two_card_combos"]["checked"]:
        why.append("two-card combos were not checked, so the floor may be higher")
    return {"label": LABEL, "floor": floor, "floor_means": FLOOR_MEANS[floor], "why": why or ["no checked input sets a floor above 1"],
            "inputs": inputs, "rules_read_on": RULES_READ.isoformat(), "not_computed": NOT_COMPUTED,
            "sources": "Wizards' Commander Brackets pages, listed in this answer's provenance (read on rules_read_on)"}
