
import math
from numbers import Real

from fastapi import APIRouter, HTTPException, Request

from repositories.settings_repository import SettingsRepository


router = APIRouter()


# Only database-backed configuration fields editable through this page.
EDITABLE_FIELDS = {
    "total_capital": float,
    "max_swing_capital": float,
    "max_per_trade_capital": float,
    "max_open_trades": int,
    "qty_gt_100": int,
    "qty_gt_200": int,
    "qty_gt_500": int,
    "qty_gt_700": int,
    "qty_gt_1000": int,
    "qty_gt_1500": int,
    "qty_gt_2000": int,
}


# Display-only fields. These cannot be modified through this API.
READ_ONLY_FIELDS = {
    "id",
    "trade_mode",
    "available_swing_capital",
    "target_sl_mode",
    "fixed_target_percent",
    "fixed_sl_percent",
    "updated_on",
}


def _finite_number(value, field):
    """Convert a numeric value and reject invalid or non-finite values."""

    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{field} must be numeric.")

    try:
        converted = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{field} must be a valid number.")

    if not math.isfinite(converted):
        raise ValueError(f"{field} must be a finite number.")

    return converted


def validate_updates(data):
    """Validate fields submitted by the configuration page."""

    if not isinstance(data, dict) or not data:
        raise ValueError("No configuration values supplied.")

    unknown = set(data) - set(EDITABLE_FIELDS)

    if unknown:
        raise ValueError(
            f"Unsupported configuration fields: {sorted(unknown)}"
        )

    updates = {}

    for field, value in data.items():
        expected_type = EDITABLE_FIELDS[field]

        numeric_value = _finite_number(value, field)

        if expected_type is int:
            if not numeric_value.is_integer():
                raise ValueError(
                    f"{field} must be a whole number."
                )

            converted = int(numeric_value)

        else:
            converted = numeric_value

        if converted < 0:
            raise ValueError(
                f"{field} cannot be negative."
            )

        if field == "total_capital" and converted <= 0:
            raise ValueError(
                "Total capital must be greater than zero."
            )

        if field == "max_open_trades" and converted < 1:
            raise ValueError(
                "Maximum open trades must be at least 1."
            )

        updates[field] = converted

    return updates


def validate_complete_settings(settings):
    """Validate the complete resulting editable configuration."""

    try:
        total = _finite_number(
            settings["total_capital"],
            "total_capital",
        )

        swing = _finite_number(
            settings["max_swing_capital"],
            "max_swing_capital",
        )

        per_trade = _finite_number(
            settings["max_per_trade_capital"],
            "max_per_trade_capital",
        )

    except KeyError as exc:
        raise ValueError(
            f"Missing required configuration field: {exc.args[0]}"
        )

    # Capital relationships.
    if total <= 0:
        raise ValueError(
            "Total capital must be greater than zero."
        )

    if swing < 0 or swing > total:
        raise ValueError(
            "Maximum swing capital must be between zero and total capital."
        )

    if per_trade < 0 or per_trade > swing:
        raise ValueError(
            "Maximum per trade capital cannot exceed maximum swing capital."
        )

    # Maximum open trades.
    try:
        max_open_trades = _finite_number(
            settings["max_open_trades"],
            "max_open_trades",
        )
    except KeyError:
        raise ValueError(
            "Maximum open trades is required."
        )

    if (
        not max_open_trades.is_integer()
        or max_open_trades < 1
    ):
        raise ValueError(
            "Maximum open trades must be a positive whole number."
        )

    # Quantity thresholds.
    quantity_fields = (
        "qty_gt_100",
        "qty_gt_200",
        "qty_gt_500",
        "qty_gt_700",
        "qty_gt_1000",
        "qty_gt_1500",
        "qty_gt_2000",
    )

    for field in quantity_fields:
        try:
            value = _finite_number(settings[field], field)
        except KeyError:
            raise ValueError(
                f"Missing required configuration field: {field}"
            )

        if not value.is_integer() or value < 0:
            raise ValueError(
                f"{field} must be a non-negative whole number."
            )

    # Deliberately do not validate available_swing_capital here.
    # Capital reservation and reconciliation workflows own that value.
    # Target/SL settings are also excluded because they are read-only.


@router.get("/api/config/trading")
async def get_trading_configuration():
    repo = None

    try:
        repo = SettingsRepository()
        settings = repo.get_settings()

        return {
            "success": True,
            "settings": settings,
            "editable_fields": sorted(EDITABLE_FIELDS),
            "read_only_fields": sorted(READ_ONLY_FIELDS),
        }

    except Exception:
        raise HTTPException(
            status_code=500,
            detail="Unable to read trading configuration.",
        )

    finally:
        if repo is not None:
            repo.close()


@router.put("/api/config/trading")
async def update_trading_configuration(request: Request):
    repo = None

    try:
        # Parse request.
        try:
            data = await request.json()
        except Exception:
            raise HTTPException(
                status_code=400,
                detail="Invalid JSON request.",
            )

        # Validate submitted editable fields.
        updates = validate_updates(data)

        # Load existing configuration.
        repo = SettingsRepository()
        current = repo.get_settings()

        # Validate the complete resulting configuration.
        resulting = dict(current)
        resulting.update(updates)

        validate_complete_settings(resulting)

        # Persist only explicitly editable fields.
        repo.update_settings(updates)

        # Return persisted configuration.
        saved = repo.get_settings()

        return {
            "success": True,
            "message": "Trading configuration updated successfully.",
            "settings": saved,
        }

    except HTTPException:
        raise

    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
        )

    except Exception:
        raise HTTPException(
            status_code=500,
            detail=(
                "Unable to update trading configuration. "
                "Check application logs."
            ),
        )

    finally:
        if repo is not None:
            repo.close()
