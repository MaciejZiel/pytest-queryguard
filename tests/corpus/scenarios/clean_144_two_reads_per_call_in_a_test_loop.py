"""CLEAN: a loop of the test calls a function that reads on two lines per call.

From pretalx's suite: a test releases six schedule versions in a loop, and
each release reads the talks of the new schedule and of the one before it,
on lines of their own. Here each call compares the orders of a customer with
those of the customer before it: two lazy loads and two lookups per call, on
separate lines, each call in a Session of its own as each release is a
request of its own in production. Six passes run each line six times, but
no call runs a line twice: the application does a fixed amount of work per
call, and the repetition is the test code's (``queryguard_test_code``). The
test body is in ``testside/clean_144_two_reads_per_call_in_a_test_loop.py``.
"""

from sqlalchemy.orm import Session

from ..domains import shop
from ..kit import CLEAN

VERDICT = CLEAN
KINDS = frozenset()
KNOWN = {
    "strict": "strict mode raises at the lazy load, before later loads show "
    "that each call of the test's loop reads each line once",
}
TEST_SIDE = "clean_144_two_reads_per_call_in_a_test_loop"
setup = shop.setup


def order_changes(session: Session, customer_id: int) -> set[int]:
    """The totals that differ between a customer's orders and the previous one's."""
    current = session.get(shop.Customer, customer_id)
    previous = session.get(shop.Customer, customer_id - 1)
    assert current is not None and previous is not None
    new = {order.total for order in current.orders}
    old = {order.total for order in previous.orders}
    return new ^ old
