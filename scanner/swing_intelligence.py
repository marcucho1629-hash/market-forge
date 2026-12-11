"""Point-in-time research annotations for the preclose Swing report."""


def price_plan(daily, hourly, side, horizon):
    """Use observed range and pivot levels only. Missing levels stay unavailable."""
    lookback = {"Overnight": 6, "2-5": 10, "5-10": 20}[horizon]
    recent = hourly[-lookback:]
    if len(recent) < 4 or len(daily) < 3:
        return None
    prior, last = recent[:-1], recent[-1]
    support = min(bar["l"] for bar in prior)
    resistance = max(bar["h"] for bar in prior)
    bullish = side == "BULLISH"
    sign = 1 if bullish else -1
    trigger = resistance if bullish else support
    invalidation = support if bullish else resistance
    reference = last["c"]
    confirmed = sign * (reference - trigger) > 0
    entry = reference if confirmed else trigger
    risk = sign * (entry - invalidation)
    field = "h" if bullish else "l"
    pivots = {mid[field] for a, mid, b in zip(daily, daily[1:], daily[2:])
              if sign * (mid[field] - a[field]) > 0 and sign * (mid[field] - b[field]) > 0}
    targets = sorted((level for level in pivots if sign * (level - entry) > 0),
                     reverse=not bullish)[:2]
    if not targets or risk <= 0:
        target1 = target2 = move = reward = None
    else:
        target1 = targets[0]
        target2 = targets[1] if len(targets) > 1 else None
        move = round(100 * sign * (target1 - entry) / entry, 3)
        reward = round(sign * (target1 - entry) / risk, 3)
    return dict(support=support, resistance=resistance, entry_trigger=trigger,
                reference_price=reference, risk_reference=entry, invalidation=invalidation,
                structure=("BREAKOUT" if bullish else "BREAKDOWN") if confirmed else "AWAITING_TRIGGER",
                target_1=target1, target_2=target2, target_1_move_pct=move,
                target_1_reward_to_risk=reward,
                target_1_meets_2r=(sign * (target1 - entry) >= 2 * risk
                                   if target1 is not None else None))


def annotate(row, daily, hourly):
    if not row["eligible"]:
        return dict(classification="BLOCKED", reasons=[row["reason"]], plan=None)
    plan = price_plan(daily, hourly, row["direction"], row["horizon"])
    reasons = ["daily trend aligned", "daily Choppy veto passed", "score floor met"]
    if row["hourly_aligned"]:
        reasons.append("completed hourly trend aligned")
    if row["relative_spy_5d_pct"] > 0:
        reasons.append("five-session SPY-relative move favors the direction")
    if plan:
        reasons.append(plan["structure"])
        if plan["target_1"] is None:
            reasons.append("no observed target beyond the entry reference")
        elif not plan["target_1_meets_2r"]:
            reasons.append("first observed target fails the research 2R screen")
    else:
        reasons.append("insufficient observed structure for a price plan")
    if row["chase"] != "LOW":
        reasons.append("MED chase remains watch-only")
    high = (plan and plan["structure"] != "AWAITING_TRIGGER" and
            plan["target_1_meets_2r"] and plan["target_2"] is not None and row["chase"] == "LOW")
    return dict(classification="HIGH CONFIDENCE" if high else "WATCH", reasons=reasons, plan=plan)


def structural_targets(plan, daily, hourly, direction, horizon):
    """Alternative research targets from confirmed pivots of the horizon's timeframe."""
    source, bars, width = {
        "Overnight": ("hourly", hourly[-30:], 2),
        "2-5": ("daily", daily[-30:], 2),
        "5-10": ("daily", daily[-60:], 3),
    }[horizon]
    side = 1 if direction == "BULLISH" else -1
    field = "h" if side == 1 else "l"
    entry = plan["risk_reference"]
    risk = side * (entry - plan["invalidation"])
    observed = set()
    for i in range(width, len(bars) - width):
        level = bars[i][field]
        neighbors = bars[i-width:i] + bars[i+1:i+width+1]
        if side * (level - entry) > 0 and all(
            side * (level - neighbor[field]) > 0 for neighbor in neighbors
        ):
            observed.add(level)
    targets = sorted(observed, reverse=side == -1)[:2] if risk > 0 else []
    return {
        "source": source, "pivot_width": width,
        "targets": [
            {"price": level, "move_pct": round(100 * side * (level - entry) / entry, 3),
             "reward_to_risk": round(side * (level - entry) / risk, 3)}
            for level in targets
        ],
    }


def reviewed_catalyst(tx, evidence):
    if not evidence:
        return None
    doc = tx.get("quality-news-document:" + evidence["document_id"])
    if (not doc or doc.get("status") != "ready_for_review" or not doc.get("title")
            or not evidence.get("supporting_excerpt")
            or evidence["supporting_excerpt"] not in (doc.get("text") or "")
            or doc.get("published_at") != evidence.get("published_at")
            or doc.get("first_seen_at") != evidence.get("first_seen_at")):
        return None
    return dict(headline=doc["title"], source=evidence["source"], url=evidence["url"],
                published_at=evidence["published_at"], verified_at=evidence["known_at"],
                impact_direction=evidence["direction"], impact_score=evidence["score"],
                impact_reason=evidence["rationale"])
