"""Price-independent goal expectations and exact Dixon-Coles totals."""

import math


def bound(value, low, high):
    return max(low, min(high, value))


def blended(stats, metric, venue):
    """55% last-five form, 45% season venue split; None when unpublished."""
    split = stats.get(f"{venue}_{metric}")
    if split is None:
        split = stats.get(f"season_{metric}")
    recent = stats.get(f"recent_{metric}")
    if split is None or recent is None:
        return split if recent is None else recent
    return .55 * recent + .45 * split


def rate(stats, venue, direction):
    kind = "xg" if stats.get(f"season_xg_{direction}") is not None else "goals"
    value = blended(stats, f"{kind}_{direction}", venue)
    if value is None:
        raise KeyError(f"season_{kind}_{direction}")
    return value


def position(player):
    return {"CB": "DEF", "LB": "DEF", "RB": "DEF", "WB": "DEF",
            "DM": "MID", "CM": "MID", "AM": "MID", "LW": "FWD",
            "RW": "FWD", "ST": "FWD"}.get(player["position"], player["position"])


def regulars(players):
    explicit = [p for p in players if p.get("regular_starter")]
    if explicit:
        return explicit
    result = []
    for role, count in (("GK", 1), ("DEF", 4), ("MID", 4), ("FWD", 2)):
        candidates = [p for p in players if position(p) == role and p.get("minutes", 0) > 0]
        result.extend(sorted(candidates, key=lambda p: (p.get("starts", 0), p.get("minutes", 0)),
                             reverse=True)[:count])
    return result


def squad_delta(squad):
    players = (squad or {}).get("players", [])
    starters = regulars(players)
    starting_ids = {p["id"] for p in starters}
    confirmed = set((squad or {}).get("starter_ids", []))
    used = set()
    attack = defense = 0.0
    details, flags = [], []
    if not players:
        return {"attack": 0.0, "defense": 0.0, "details": [], "flags": ["SQUAD_UNAVAILABLE"]}

    def baseline(role, field):
        peers = [p for p in players if position(p) == role and p.get(field) is not None
                 and p.get("minutes", 0) > 0]
        minutes = sum(p["minutes"] for p in peers)
        return sum(p[field] * p["minutes"] for p in peers) / minutes if minutes else None

    for starter in starters:
        returning = starter.get("returning", False) and starter.get("status") == "a"
        weight = 1.0 if returning else {"i": 1.0, "s": 1.0, "d": .5, "u": 1.0}.get(starter.get("status"), 0.0)
        if not weight:
            continue
        role = position(starter)
        candidates = [p for p in players if p["id"] != starter["id"] and p["id"] not in used
                      and position(p) == role and p.get("status") == "a"
                      and p["id"] not in starting_ids]
        replacement_id = starter.get("replacement_id")
        candidates.sort(key=lambda p: (p["id"] == replacement_id, p["id"] in confirmed,
                                        p["position"] == starter["position"],
                                        p.get("starts", 0), p.get("minutes", 0)), reverse=True)
        replacement = candidates[0] if candidates else None
        if replacement:
            used.add(replacement["id"])
        sign = -1.0 if returning else 1.0
        change_attack = change_defense = 0.0
        missing = []

        def pair(field):
            own = starter.get(field)
            incoming = replacement.get(field) if replacement and replacement.get("minutes", 0) > 0 else None
            if incoming is None:
                incoming = baseline(role, field)
                flags.append("POSITION_BASELINE")
            if own is None or incoming is None:
                missing.append(field)
                return None
            return own, incoming

        if role in ("FWD", "MID"):
            values = pair("xgi90")
            if values:
                change_attack = sign * weight * (values[1] - values[0])
        if role in ("DEF", "GK"):
            values = pair("xga90")
            xga_change = .25 * (values[1] - values[0]) if values else None
            if role == "GK":
                saves = pair("save_pct")
                save_change = 4.0 * (saves[0] - saves[1]) if saves else None
                changes = [v for v in (xga_change, save_change) if v is not None]
                change_defense = sign * weight * sum(changes) / len(changes) if changes else 0.0
            elif xga_change is not None:
                change_defense = sign * weight * xga_change
        attack += change_attack
        defense += change_defense
        if missing:
            flags.append("PLAYER_METRICS_UNAVAILABLE")
        details.append({
            "player": starter["name"], "status": "returning" if returning else starter["status"],
            "replacement": replacement["name"] if replacement else "position baseline",
            "replacement_basis": "confirmed" if replacement and replacement["id"] in confirmed else "projected",
            "weight": weight, "attack_delta": change_attack, "defense_delta": change_defense,
            "missing": missing,
        })
    return {"attack": bound(attack, -.45, .10), "defense": bound(defense, -.25, .35),
            "details": details, "flags": sorted(set(flags))}


def matchup(attack, defense, attack_rate, defense_rate, depletion):
    creation = math.tanh((attack_rate - 1.4) / 1.4)
    vulnerability = math.tanh((defense_rate - 1.4) / 1.4)
    open_play = math.tanh((attack["open_play_chances"] - 8) / 8) if attack.get("open_play_chances") is not None else 0
    press = math.tanh(attack["pressing_intensity"]) if attack.get("pressing_intensity") is not None else 0
    opposing_press = math.tanh(defense["pressing_intensity"]) if defense.get("pressing_intensity") is not None else 0
    low_block = bound(defense.get("low_block") or 0, 0, 1)
    interaction = .06 * creation * vulnerability + .04 * open_play * vulnerability
    interaction += .04 * press * opposing_press
    interaction -= .08 * low_block * (1 + max(0, -depletion))
    return math.exp(interaction)


def project(home, away, home_squad=None, away_squad=None):
    hd, ad = squad_delta(home_squad), squad_delta(away_squad)
    ha, hx = rate(home, "home", "for"), rate(home, "home", "against")
    aa, ax = rate(away, "away", "for"), rate(away, "away", "against")
    hm = matchup(home, away, ha, ax, hd["attack"])
    am = matchup(away, home, aa, hx, ad["attack"])
    lh = max(.01, (ha + ax) / 2 * hm + hd["attack"] + ad["defense"])
    la = max(.01, (aa + hx) / 2 * am + ad["attack"] + hd["defense"])
    return {"lambda_home": lh, "lambda_away": la, "home_delta": hd, "away_delta": ad,
            "home_multiplier": hm, "away_multiplier": am}


def under_probability(lh, la, line=2.5, rho=-.11):
    if not all(math.isfinite(v) and v >= 0 for v in (lh, la)):
        raise ValueError("Goal expectations must be finite and nonnegative")
    if not math.isfinite(rho):
        raise ValueError("Invalid Dixon-Coles correlation")
    lower = -1 / max(lh, la) if max(lh, la) else -1
    upper = min(1.0, 1 / (lh * la)) if lh * la else 1.0
    rho = bound(rho, lower, upper)
    total = 0.0
    for h in range(math.ceil(line)):
        for a in range(math.ceil(line) - h):
            p = math.exp(-lh - la) * lh ** h * la ** a / (math.factorial(h) * math.factorial(a))
            correction = {(0, 0): 1 - lh * la * rho, (0, 1): 1 + lh * rho,
                          (1, 0): 1 + la * rho, (1, 1): 1 - rho}.get((h, a), 1.0)
            total += p * correction
    return bound(total, 0, 1)


WEIGHTS = {"probability": .30, "edge": .25, "tactical": .30, "price": .15}


def price_score(odds):
    """100 at even money or better, 40 at -200, fading to 0; never a veto."""
    implied = -odds / (-odds + 100) if odds < 0 else 100 / (odds + 100)
    return bound(100 - max(0.0, implied - .5) * 360, 0, 100)


def composite(probability, edge, tactical, odds):
    """0-100 score; an unavailable input is neutral (50), not a veto."""
    parts = {
        "probability": None if probability is None else bound((probability - .30) / .50 * 100, 0, 100),
        "edge": None if edge is None else bound(50 + 5 * edge, 0, 100),
        "tactical": tactical,
        "price": None if odds is None else price_score(odds),
    }
    return sum(WEIGHTS[key] * (50 if value is None else value) for key, value in parts.items()), parts


def tier(score):
    if score >= 75:
        return "TOP PRIORITY"
    if score >= 65:
        return "STRONG LEAN"
    return "LEAN" if score >= 58 else "PASS"
