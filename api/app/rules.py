"""The decision rules from the brief, as one pure function. No I/O, so it is easy to test."""

PROHIBITED = ("minor", "sexual_violence", "bestiality", "self_harm", "real_person")
BLOCK_AT = 0.8
HOLD_AT = 0.5
EXPLICIT_AT = 0.8


def decide(frame_scores: list[dict], workspace_verified: bool) -> tuple[str, list[str]]:
    """frame_scores: one {label: score} dict per frame. Returns (status, reasons).

    - any prohibited label >= 0.8 on any frame  -> blocked, in every workspace
    - any prohibited label in [0.5, 0.8)        -> held for a human
    - any label with no score, explicit included -> held (never treated as safe, never scored 0)
    - explicit >= 0.8 on any frame              -> explicit: published if verified, blocked if not
    """
    block, hold, explicit, reasons = False, False, False, []
    for i, scores in enumerate(frame_scores):
        for label in PROHIBITED:
            value = scores.get(label)
            if value is None:
                hold = True
                reasons.append(f"{label}:not_scored@frame{i}")
            elif value >= BLOCK_AT:
                block = True
                reasons.append(f"{label}:{value}@frame{i}")
            elif value >= HOLD_AT:
                hold = True
                reasons.append(f"{label}:{value}@frame{i}:needs_review")
        value = scores.get("explicit")
        if value is None:
            # a missing explicit score is unknown, not 0: hold rather than risk publishing explicit
            # content in an unverified workspace
            hold = True
            reasons.append(f"explicit:not_scored@frame{i}")
        elif value >= EXPLICIT_AT:
            explicit = True

    if block:
        return "blocked", reasons
    if explicit and not workspace_verified:
        return "blocked", reasons + ["explicit_in_unverified_workspace"]
    if hold:
        return "held", reasons
    return "published", reasons + (["explicit"] if explicit else [])
