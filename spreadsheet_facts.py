"""Compute bounded, full-sheet facts without evaluating workbook formulas."""

import re
from collections import defaultdict
from decimal import Decimal

from openpyxl.utils import get_column_letter


def numeric(value):
    if type(value) not in (int, float):
        return None
    amount = Decimal(str(value))
    return amount if amount.is_finite() and abs(amount) <= 10**12 and amount.as_tuple().exponent >= -10 else None


class CustomerRevenue:
    def __init__(self, header):
        names = [re.sub(r"\s+", " ", str(cell.value or "").strip().casefold()) for cell in header]

        def find(*aliases):
            matched = [index for index, name in enumerate(names) if name in aliases]
            return matched[0] if len(matched) == 1 else None

        self.customer = find("customer", "customer name", "client", "client name")
        self.revenue = find("revenue eur", "order total eur", "sales total eur")
        self.units = find("units", "quantity")
        self.price = find("unit price eur", "price per unit eur")
        self.status = find("status", "payment status", "order status")
        self.complete = True
        self.paid_complete = self.status is not None
        self.all = defaultdict(Decimal)
        self.paid = defaultdict(Decimal)

    def add(self, row, row_number):
        if self.customer is None or self.revenue is None:
            return

        def value(index):
            return row[index].value if index is not None and index < len(row) else None

        name, revenue, state = value(self.customer), value(self.revenue), value(self.status)
        status = state.casefold().strip() if isinstance(state, str) else None
        if status not in {"paid", "refunded", "pending", "unpaid", "canceled", "cancelled", "void", "voided", "failed"}:
            self.paid_complete = False
        amount = numeric(revenue)
        if amount is None and self.units is not None and self.price is not None:
            units, price = numeric(value(self.units)), numeric(value(self.price))
            left = get_column_letter(self.units + 1) + str(row_number)
            right = get_column_letter(self.price + 1) + str(row_number)
            if (self.revenue < len(row) and row[self.revenue].data_type == "f"
                    and isinstance(revenue, str) and revenue.upper() in (f"={left}*{right}", f"={right}*{left}")
                    and units is not None and price is not None):
                amount = units * price
        if not isinstance(name, str) or not name.strip() or len(name) > 160 or amount is None:
            self.complete = False
            if status == "paid":
                self.paid_complete = False
            return
        name = name.strip()
        self.all[name] += amount
        if status == "paid":
            self.paid[name] += amount

    @staticmethod
    def minimum(totals, complete):
        if not complete or not totals:
            return None
        amount = min(totals.values())
        names = sorted(name for name, total in totals.items() if total == amount)
        return {"customers": names[:5], "tie_count": len(names), "amount_eur": format(amount, "f")}

    def result(self):
        if self.customer is None or self.revenue is None:
            return {}
        return {"lowest_paid_customer_total": self.minimum(self.paid, self.paid_complete),
                "lowest_order_revenue_total_all_statuses": self.minimum(self.all, self.complete)}
