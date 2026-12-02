"""
Kalshi <-> Polymarket matching, with the guards learned the hard way
(price bets only match price bets; dollar levels must agree).
"""

STOP = {"will", "the", "be", "on", "in", "by", "at", "to", "a", "of", "or",
        "and", "above", "below", "reach", "hit", "price", "market", "any",
        "before", "after", "end", "jan", "january", "dec", "december", "1", "31"}
PRICE_WORDS = {"exceed", "above", "below", "reach", "hit", "dip", "price",
               "close", "high", "low", "between", "range"}


def price_levels(title):
    t = title.lower().replace(",", "").replace("$", " $")
    out = set()
    for w in t.split():
        w = w.strip("?.()")
        mult = 1
        if w.endswith("k"):
            w, mult = w[:-1], 1000
        w = w.lstrip("$")
        try:
            v = float(w) * mult
        except ValueError:
            continue
        if 2000 <= v <= 2100 and mult == 1:
            continue
        if v >= 100:
            out.add(v)
    return out


def fingerprint(title):
    t = title.lower().replace("$", " ").replace(",", "")
    return {w.strip("?.()") for w in t.split()} - STOP - {""}


def same_kind(a, b):
    a, b = a.lower(), b.lower()
    ap = bool(price_levels(a)) or any(w in a.split() for w in PRICE_WORDS)
    bp = bool(price_levels(b)) or any(w in b.split() for w in PRICE_WORDS)
    if ap != bp:
        return False
    la, lb = price_levels(a), price_levels(b)
    return not (la and lb and not (la & lb))


def match(k_titles: dict, p_titles: dict, threshold):
    """k_titles: ticker->title, p_titles: cid->title. Returns ticker->(cid, score).
    Each Poly market goes to its single best Kalshi match only."""
    pf = {cid: fingerprint(t) for cid, t in p_titles.items()}
    best_for_p = {}
    for tk, kt in k_titles.items():
        kf = fingerprint(kt)
        if not kf:
            continue
        for cid, f in pf.items():
            if not f or not same_kind(kt, p_titles[cid]):
                continue
            score = len(kf & f) / len(kf | f)
            if score >= threshold and score > best_for_p.get(cid, ("", 0))[1]:
                best_for_p[cid] = (tk, score)
    out = {}
    for cid, (tk, score) in best_for_p.items():
        if score > out.get(tk, ("", 0))[1]:
            out[tk] = (cid, score)
    return out
