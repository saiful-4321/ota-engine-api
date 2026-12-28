class VerteilEndpoints:
    """
    Verteil Direct Connect (VDC) API v4 paths, relative to the supplier's base_url.
    Taken from Verteil's own Postman collection ("Verteil VDC v4 - Complete E2E Scenarios").
    """
    TOKEN = "/oauth2/token"

    SHOP = "/air/v4/offers:shop"
    PRICE = "/air/v4/offers:price"
    REFUND_QUOTE = "/air/v4/offers:refundQuote"        # a void too: the answer says VOID on the day of issue
    REPRICE_ORDER = "/air/v4/offers:repriceOrder"

    ORDER_CREATE = "/air/v4/orders:create"
    ORDER_RETRIEVE = "/air/v4/orders:retrieve"
    ORDER_CANCEL = "/air/v4/orders:cancelOrder"
    ORDER_CHANGE = "/air/v4/orders:changeOrder"
    ORDER_ACCEPT_REPRICED = "/air/v4/orders:acceptRepricedOrder"      # pays the order: the airline issues the tickets
