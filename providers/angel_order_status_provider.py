
from utils.logger import get_logger


logger = get_logger(__name__)


class AngelOrderStatusProvider:

    def __init__(self, angel_client):
        self.angel_client = angel_client

    def __call__(self, order):
        broker_order_id = str(
            order.get("broker_order_id") or ""
        ).strip()

        if not broker_order_id:
            raise ValueError("Broker order ID is missing.")

        client = self.angel_client.get_client()

        response = client.orderBook()

        if not isinstance(response, dict):
            raise RuntimeError("Invalid Angel One order-book response.")

        if not response.get("status"):
            raise RuntimeError(
                response.get("message", "Angel One order-book request failed.")
            )

        orders = response.get("data")

        if not isinstance(orders, list):
            raise RuntimeError("Invalid order-book data.")

        matched_order = next(
            (
                item for item in orders
                if str(item.get("orderid", "")).strip() == broker_order_id
            ),
            None,
        )

        if matched_order is None:
            raise RuntimeError(
                f"Order {broker_order_id} was not found in Angel One order book."
            )

        status = (
            matched_order.get("orderstatus")
            or matched_order.get("status")
        )

        if not status:
            raise RuntimeError(
                f"Order {broker_order_id} has no status in broker response."
            )

        filled_qty = matched_order.get("filledshares", 0)
        average_price = matched_order.get("averageprice", 0)

        try:
            filled_qty = int(float(filled_qty or 0))
            average_price = float(average_price or 0)
        except (TypeError, ValueError):
            raise RuntimeError(
                f"Invalid fill details for order {broker_order_id}."
            )

        if filled_qty < 0 or average_price < 0:
            raise RuntimeError(
                f"Negative fill details for order {broker_order_id}."
            )

        logger.info(
            "Angel One order status fetched: %s - %s",
            broker_order_id,
            status,
        )

        return {
            "status": str(status).strip().lower(),
            "filled_qty": filled_qty,
            "avg_price": average_price,
        }
