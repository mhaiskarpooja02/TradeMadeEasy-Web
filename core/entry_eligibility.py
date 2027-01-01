from datetime import date


ENTRY_PRICE_TOLERANCE = 2.0


class PlanLookupError(RuntimeError):
    pass


def validate_trade_plan(trade, swing_plan_repo, valid_plan_ids, today):
    plan_id = trade.get("swing_plan_id")
    result = {
        "eligible": False,
        "plan_id": plan_id,
        "plan": None,
        "reason": "",
        "checks": {},
    }

    if plan_id is None:
        result["checks"]["plan_exists"] = (
            "FAILED",
            False,
            "Trade has no linked swing plan ID.",
        )
        result["reason"] = "Trade has no linked swing plan."
        return result

    try:
        plan = swing_plan_repo.fetch_by_id(plan_id)
    except Exception as exc:
        raise PlanLookupError(str(exc)) from exc
    if plan is not None and not isinstance(plan, dict):
        try:
            plan = dict(plan)
        except (TypeError, ValueError):
            pass
    exists = isinstance(plan, dict)
    result["plan"] = plan if exists else None
    result["checks"]["plan_exists"] = (
        "PASSED" if exists else "FAILED",
        exists,
        "Linked swing plan was found."
        if exists else "Linked swing plan was not found.",
    )

    if not exists:
        result["reason"] = "Linked swing plan was not found."
        return result

    plan_status = str(plan.get("status") or "").strip().upper()
    plan_approved = plan_status == "APPROVED"
    result["checks"]["plan_approved"] = (
        "PASSED" if plan_approved else "FAILED",
        plan_approved,
        f"Swing plan status is {plan_status or 'UNKNOWN'}.",
    )

    expiry_value = plan.get("expiry_date")
    try:
        expiry_date = (
            date.fromisoformat(str(expiry_value)[:10])
            if expiry_value else None
        )
        plan_not_expired = (
            expiry_date is None or expiry_date >= today
        )
        expiry_reason = (
            "Swing plan has no expiry date."
            if expiry_date is None
            else f"Swing plan expiry date is {expiry_date.isoformat()}."
        )
    except (TypeError, ValueError):
        plan_not_expired = False
        expiry_reason = "Swing plan expiry date is invalid."

    result["checks"]["plan_not_expired"] = (
        "PASSED" if plan_not_expired else "FAILED",
        plan_not_expired,
        expiry_reason,
    )

    valid_ids = {str(value) for value in (valid_plan_ids or ())}
    plan_id_is_valid = str(plan_id) in valid_ids
    result["checks"]["plan_in_valid_approved_set"] = (
        "PASSED" if plan_id_is_valid else "FAILED",
        plan_id_is_valid,
        "Plan is in the repository's valid approved plan set."
        if plan_id_is_valid
        else "Plan is absent from the repository's valid approved plan set.",
    )

    if not plan_approved or not plan_not_expired or not plan_id_is_valid:
        result["reason"] = (
            "Linked swing plan is not currently valid and approved."
        )
        return result

    symbol = str(trade.get("symbol") or "").strip().upper()
    latest_plan_id = (
        swing_plan_repo.get_latest_approved_plan_id_by_symbol(symbol)
    )
    latest_match = (
        latest_plan_id is not None
        and str(latest_plan_id).strip() == str(plan_id).strip()
    )
    result["checks"]["latest_approved_plan"] = (
        "PASSED" if latest_match else "FAILED",
        latest_match,
        "Trade links to the latest approved plan."
        if latest_match
        else "Trade does not link to the latest approved plan.",
    )

    if not latest_match:
        result["reason"] = (
            "Trade does not match the latest approved swing plan."
        )
        return result

    result["eligible"] = True
    return result
