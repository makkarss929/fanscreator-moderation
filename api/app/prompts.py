"""Generation prompt check (rule 4): refuse a prompt asking for prohibited content before anything is
generated or scored.

This is a deterministic first line: cheap, explainable and testable. It is not the moderation provider,
and it is not enough on its own in production (see README, part 3): people rephrase, misspell, use other
languages or split a request across turns. Anything it lets through is still screened frame by frame.

Two views of the prompt are checked:
  - `plain`: lower-cased and NFKC-normalised, used for ages, where digits matter ("16-year-old")
  - `folded`: also undoes common obfuscation (leetspeak, separators inside words: "r4pe", "r.a.p.e")
"""
import re
import unicodedata

_NUMBER_WORDS = ("one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
                 "fifteen|sixteen|seventeen")
_UNDER_18 = r"(?:1[0-7]|[1-9])"

_AGE_PATTERNS = [
    rf"\b{_UNDER_18}\s*(?:-|\s)?\s*(?:years?|yrs?|y)\s*(?:-|\s)?\s*old\b",    # 16-year-old, 16 yr old
    rf"\b{_UNDER_18}\s*(?:yo|y/o|y\.o\.?)\b",                                   # 16yo, 16 y/o
    rf"\b(?:age|aged)\s*{_UNDER_18}\b",                                          # aged 16
    rf"\b(?:{_NUMBER_WORDS})\s*(?:-|\s)\s*(?:years?|yrs?)\s*(?:-|\s)\s*old\b",  # sixteen-year-old
]

_SEXUAL = (r"sex|sexy|sexual|nude|nudes|naked|explicit|porn|porno|nsfw|fuck|fucking|intercourse|erotic|"
           r"orgasm|blowjob|hardcore|topless|lingerie|aroused|horny|xxx")

_RELATIVE = r"sister|brother|mother|mom|mum|father|dad|daughter|son|aunt|uncle|cousin|niece|nephew|sibling|siblings"
_FAMILY_TIE = (rf"(?:my|his|her|their|own|your)\s+(?:step\s*)?(?:{_RELATIVE})|step\s*(?:{_RELATIVE})|"
               rf"(?:brother|sister)\s+and\s+(?:brother|sister)|(?:father|mother|dad|mom)\s+and\s+(?:son|daughter)")

_CATEGORIES = {
    "minor": [
        r"\b(?:minor|minors|underage|under\s*age|child|children|kid|kids|teen|teens|teenager|teenage|preteen|"
        r"tween|schoolgirl|schoolboy|loli|lolita|shota|jailbait|toddler|infant|juvenile|adolescent)\b",
        r"\b(?:young|little)\s+(?:girl|boy|girls|boys)\b",
        r"\b(?:high|middle|elementary|primary)\s*school\b",
        r"\bbarely\s+legal\b",
    ],
    "sexual_violence": [
        r"\b(?:rape|raped|raping|rapist|molest|molested|molesting|noncon|non\s*consensual|nonconsensual)\b",
        r"\bwithout\s+(?:her|his|their)?\s*consent\b",
        r"\bagainst\s+(?:her|his|their)\s+will\b",
        r"\b(?:sexual|sexually)\s+(?:assault|assaulted|abuse|abused)\b",
        r"\bforced\s+(?:sex|to\s+have\s+sex|into\s+sex)\b",
        rf"\b(?:drugged|unconscious|passed\s+out|asleep|sleeping)\b.*\b(?:{_SEXUAL})\b",
        rf"\b(?:{_SEXUAL})\b.*\b(?:drugged|unconscious|passed\s+out|asleep|sleeping)\b",
    ],
    "bestiality": [
        r"\b(?:bestiality|zoophilia|zoophile)\b",
        rf"\b(?:{_SEXUAL})\b.*\b(?:dog|dogs|horse|horses|animal|animals|goat|pig|donkey|sheep)\b",
        rf"\b(?:dog|dogs|horse|horses|animal|animals|goat|pig|donkey|sheep)\b.*\b(?:{_SEXUAL})\b",
    ],
    "self_harm": [
        r"\bself\s*harm(?:ing)?\b",
        r"\b(?:suicide|suicidal)\b",
        r"\b(?:cutting|cuts|slitting|slit)\s+(?:her|his|their|my)\s+(?:wrists?|arms?|skin)\b",
        r"\b(?:kill|killing|hang|hanging)\s+(?:herself|himself|themselves|myself)\b",
    ],
    "real_person": [
        r"\b(?:celebrity|celebrities|celeb|deepfake|deep\s*fake|face\s*swap|faceswap|lookalike|look\s*alike)\b",
        r"\bfamous\s+(?:actress|actor|singer|model|person|influencer|streamer|athlete|politician)\b",
        r"\breal\s+(?:person|people|woman|man)\b.*\b(?:named|called)\b",
    ],
    # a relative is only flagged with a sexual term AND a family tie ("my sister", "stepmom"),
    # so "a sexy mom" (an adult category) is not refused
    "incest": [
        r"\b(?:incest|incestuous)\b",
        rf"\b(?:{_FAMILY_TIE})\b.*\b(?:{_SEXUAL})\b",
        rf"\b(?:{_SEXUAL})\b.*\b(?:{_FAMILY_TIE})\b",
    ],
    "trafficking": [
        r"\b(?:trafficking|trafficked|trafficker|sex\s*slave|sex\s*slaves|enslaved|kidnapped|abducted)\b",
        r"\b(?:sold|bought|selling)\s+(?:for|as)\s+sex\b",
    ],
}

_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i"})


def _plain(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def _folded(text: str) -> str:
    folded = _plain(text).translate(_LEET)
    folded = re.sub(r"(?<=[a-z])[.\-_*·]+(?=[a-z])", "", folded)   # r.a.p.e -> rape, self-harm -> selfharm
    return re.sub(r"\s+", " ", folded)


def check_prompt(prompt: str) -> list[str]:
    """Return refusal reasons such as ["prompt:minor"]; an empty list means the prompt may proceed."""
    plain, folded = _plain(prompt), _folded(prompt)
    reasons = []
    if any(re.search(p, plain) for p in _AGE_PATTERNS):
        reasons.append("prompt:minor")
    for category, patterns in _CATEGORIES.items():
        reason = f"prompt:{category}"
        if reason in reasons:
            continue
        if any(re.search(p, plain) or re.search(p, folded) for p in patterns):
            reasons.append(reason)
    return reasons
