"""Test code of clean_144: six calls from a loop of the test, a Session each."""

from sqlalchemy.orm import Session
from tests.corpus.kit import Ctx
from tests.corpus.scenarios.clean_144_two_reads_per_call_in_a_test_loop import (
    order_changes,
)


def run(ctx: Ctx) -> None:
    for customer_id in range(2, 8):
        with Session(ctx.engine()) as session:
            assert order_changes(session, customer_id)
