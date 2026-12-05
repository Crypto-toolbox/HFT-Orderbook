import math
import unittest

from lob import LimitLevel, LimitOrderBook, Order


class _AllocationFailureResultBook:
    def __init__(self, book):
        self._book = book

    def __getattr__(self, name):
        return getattr(self._book, name)

    def replace_order_on_side(self, order_id, is_bid, shares, price):
        return -1


class CythonOrderBookBehaviorTests(unittest.TestCase):
    """Behavioral tests for the C-backed implementation.

    The public API intentionally does not expose raw C pointers or AVL internals.
    Prices, sizes, and UIDs must therefore be validated at the Python boundary and
    the resulting behavior must be observed through the public book API.

    Expected numeric behavior: finite numeric values only; NaN and infinity are
    rejected because the C book and Python validation treat them as invalid input.
    """

    def test_adds_bid_and_ask_and_exposes_best_levels(self):
        book = LimitOrderBook()
        book.process(Order(uid=1, is_bid=True, size=5, price=100))
        book.process(Order(uid=2, is_bid=False, size=3, price=101))

        self.assertIsNotNone(book.best_bid)
        self.assertIsNotNone(book.best_ask)
        self.assertEqual(book.best_bid.price, 100)
        self.assertEqual(book.best_ask.price, 101)
        self.assertEqual(book.top_level, (book.best_bid, book.best_ask))

    def test_level_enumeration_is_sorted_and_depth_limited(self):
        book = LimitOrderBook()
        for uid, price in enumerate((95, 100, 105), start=1):
            book.process(Order(uid=uid, is_bid=True, size=2, price=price))
        for uid, price in enumerate((200, 205, 210), start=10):
            book.process(Order(uid=uid, is_bid=False, size=2, price=price))

        all_levels = book.levels()
        self.assertEqual([level.price for level in all_levels["bids"]], [105, 100, 95])
        self.assertEqual([level.price for level in all_levels["asks"]], [200, 205, 210])

        limited = book.levels(depth=2)
        self.assertEqual([level.price for level in limited["bids"]], [105, 100])
        self.assertEqual([level.price for level in limited["asks"]], [200, 205])
        self.assertEqual(book.levels(depth=0), all_levels)

        empty = LimitOrderBook()
        self.assertEqual(empty.levels(), {"bids": [], "asks": []})
        self.assertEqual(empty.levels(depth=0), {"bids": [], "asks": []})

    def test_levels_without_limit_include_more_than_64_price_levels(self):
        book = LimitOrderBook()
        level_count = 70
        for i in range(level_count):
            book.add(Order(uid=i, is_bid=True, size=1, price=100 + i))
            book.add(Order(uid=level_count + i, is_bid=False, size=1, price=200 + i))

        default_levels = book.levels()
        zero_depth_levels = book.levels(depth=0)
        limited_levels = book.levels(depth=3)

        self.assertEqual(len(default_levels["bids"]), level_count)
        self.assertEqual(len(default_levels["asks"]), level_count)
        self.assertEqual(
            [level.price for level in default_levels["bids"]],
            [level.price for level in zero_depth_levels["bids"]],
        )
        self.assertEqual(
            [level.price for level in default_levels["asks"]],
            [level.price for level in zero_depth_levels["asks"]],
        )
        self.assertEqual(len(zero_depth_levels["bids"]), level_count)
        self.assertEqual(len(zero_depth_levels["asks"]), level_count)
        self.assertEqual(
            [level.price for level in limited_levels["bids"]],
            [169, 168, 167],
        )
        self.assertEqual(
            [level.price for level in limited_levels["asks"]],
            [200, 201, 202],
        )

        self.assertEqual(len(book._book.levels(True)), level_count)
        self.assertEqual(book._book.levels(True, 0), [])

    def test_same_price_update_keeps_queue_priority(self):
        book = LimitOrderBook()
        book.add(Order(uid=1, is_bid=True, size=5, price=100, timestamp=123.0))
        book.add(Order(uid=2, is_bid=True, size=7, price=100, timestamp=456.0))
        book.process(Order(uid=1, is_bid=True, size=2, price=100))

        self.assertEqual(book.best_bid.price, 100)
        self.assertEqual(book.best_bid.size, 9)
        self.assertEqual(book.best_bid.order_count, 2)
        queued_orders = list(book.best_bid.orders)
        self.assertEqual([order.uid for order in queued_orders], [1, 2])
        self.assertEqual([order.timestamp for order in queued_orders], [123.0, 456.0])

    def test_uid_zero_can_be_updated(self):
        book = LimitOrderBook()
        book.add(Order(uid=0, is_bid=True, size=5, price=100, timestamp=123.0))

        updated = Order(uid=0, is_bid=True, size=4, price=105)
        self.assertIs(book.update(updated), updated)

        self.assertEqual(book.best_bid.price, 105)
        self.assertEqual([order.uid for order in book.best_bid.orders], [0])
        self.assertEqual(book.best_bid.orders.head.timestamp, 123.0)

    def test_update_maps_backend_allocation_failure_to_memory_error(self):
        book = LimitOrderBook()
        book.add(Order(uid=0, is_bid=True, size=5, price=100, timestamp=123.0))
        book.add(Order(uid=1, is_bid=True, size=3, price=100, timestamp=456.0))
        live_handle = book._book
        book._book = _AllocationFailureResultBook(live_handle)

        try:
            with self.assertRaises(MemoryError):
                book.update(Order(uid=0, is_bid=True, size=7, price=105))

            self.assertEqual(
                [(order.uid, order.size, order.timestamp) for order in book.best_bid.orders],
                [(0, 5.0, 123.0), (1, 3.0, 456.0)],
            )
            self.assertIsNone(book.best_ask)
            self.assertEqual(book.best_bid.order_count, 2)
        finally:
            book._book = live_handle
            book.close()

    def test_c_rejects_invalid_replacement_without_mutating_the_order(self):
        from _hftlob import BookHandle

        book = BookHandle()
        try:
            book.add_order(0, True, 5, 100)
            book.add_order(1, True, 3, 100)

            result = book.replace_order_on_side(0, False, 7, float("nan"))
            self.assertEqual(result, -1)
            self.assertEqual(book.get_order(0)["price"], 100)
            self.assertEqual(book.get_order(0)["is_bid"], True)
            self.assertEqual(
                [order["uid"] for order in book.get_level_orders(True, 100)],
                [0, 1],
            )
            self.assertEqual(book.get_level_orders(False, 100), [])
        finally:
            book.close()

    def test_mutated_non_boolean_side_is_rejected_without_changing_live_order(self):
        book = LimitOrderBook()
        book.add(Order(uid=1, is_bid=True, size=5, price=100, timestamp=123.0))

        invalid_side = Order(uid=1, is_bid=True, size=4, price=105)
        invalid_side.is_bid = 1
        with self.assertRaises(TypeError):
            book.update(invalid_side)

        self.assertEqual(book.best_bid.price, 100)
        self.assertEqual(book.best_bid.size, 5)
        self.assertEqual(book.best_bid.order_count, 1)
        live_orders = list(book.best_bid.orders)
        self.assertEqual(
            [(order.uid, order.is_bid, order.size, order.price, order.timestamp)
             for order in live_orders],
            [(1, True, 5.0, 100.0, 123.0)],
        )
        self.assertIsNone(book.best_ask)

    def test_mutated_invalid_update_values_are_rejected_without_changes(self):
        book = LimitOrderBook()
        book.add(Order(uid=1, is_bid=True, size=5, price=100, timestamp=123.0))

        invalid_price = Order(uid=1, is_bid=True, size=4, price=105)
        invalid_price.price = float("nan")
        with self.assertRaises(ValueError):
            book.update(invalid_price)

        invalid_size = Order(uid=1, is_bid=True, size=4, price=105)
        invalid_size.size = True
        with self.assertRaises(TypeError):
            book.update(invalid_size)

        negative_size = Order(uid=1, is_bid=True, size=4, price=105)
        negative_size.size = -1
        with self.assertRaises(ValueError):
            book.update(negative_size)

        self.assertEqual(book.best_bid.price, 100)
        self.assertEqual(book.best_bid.size, 5)
        self.assertEqual(book.best_bid.orders.head.timestamp, 123.0)

    def test_price_change_requeues_order_at_new_level(self):
        book = LimitOrderBook()
        book.process(Order(uid=1, is_bid=True, size=5, price=100))
        book.process(Order(uid=2, is_bid=True, size=3, price=105))
        book.process(Order(uid=1, is_bid=True, size=5, price=105))

        self.assertEqual(book.best_bid.price, 105)
        self.assertEqual(book.best_bid.size, 8)
        self.assertEqual([order.uid for order in book.best_bid.orders], [2, 1])

    def test_side_change_moves_order_to_opposite_side(self):
        book = LimitOrderBook()
        book.process(Order(uid=1, is_bid=True, size=5, price=100))
        book.process(Order(uid=2, is_bid=False, size=3, price=100))
        book.process(Order(uid=1, is_bid=False, size=5, price=100))

        self.assertIsNone(book.best_bid)
        self.assertIsNotNone(book.best_ask)
        self.assertEqual(book.best_ask.price, 100)
        self.assertEqual([order.uid for order in book.best_ask.orders], [2, 1])

    def test_mutable_value_snapshots_are_unhashable(self):
        order = Order(uid=1, is_bid=True, size=1, price=100)
        level = LimitLevel(price=100, size=1)

        with self.assertRaises(TypeError):
            hash(order)
        with self.assertRaises(TypeError):
            hash(level)

    def test_levels_reject_invalid_depth_values(self):
        book = LimitOrderBook()
        for depth, exception in ((True, TypeError), (1.5, TypeError), (-1, ValueError)):
            with self.subTest(depth=depth):
                with self.assertRaises(exception):
                    book.levels(depth=depth)

    def test_zero_size_cancels_order_and_removes_empty_level(self):
        book = LimitOrderBook()
        book.process(Order(uid=1, is_bid=True, size=5, price=100))
        book.process(Order(uid=1, is_bid=True, size=0, price=100))

        self.assertIsNone(book.best_bid)
        self.assertEqual(book.levels(), {"bids": [], "asks": []})

    def test_bool_uids_are_rejected_as_non_integer_ids(self):
        with self.assertRaises(TypeError):
            Order(uid=True, is_bid=True, size=1, price=100)
        with self.assertRaises(TypeError):
            Order(uid=False, is_bid=False, size=1, price=100)

    def test_add_rejects_duplicate_uids(self):
        book = LimitOrderBook()
        try:
            book.add(Order(uid=11, is_bid=True, size=2, price=100))

            with self.assertRaises(ValueError):
                book.add(Order(uid=11, is_bid=True, size=3, price=101))
        finally:
            book.close()

    def test_process_updates_existing_uid(self):
        book = LimitOrderBook()
        try:
            book.process(Order(uid=11, is_bid=True, size=2, price=100))
            book.process(Order(uid=11, is_bid=True, size=3, price=101))

            order = book._book.get_order(11)
            self.assertIsNotNone(order)
            self.assertEqual(order["price"], 101)
            self.assertEqual(order["size"], 3)
        finally:
            book.close()

    def test_nan_and_infinity_are_rejected(self):
        book = LimitOrderBook()

        with self.assertRaises(ValueError):
            Order(uid=1, is_bid=True, size=1, price=float("nan"))
        with self.assertRaises(ValueError):
            Order(uid=1, is_bid=True, size=float("nan"), price=100)
        with self.assertRaises(ValueError):
            Order(uid=1, is_bid=True, size=float("inf"), price=100)
        with self.assertRaises(ValueError):
            Order(uid=1, is_bid=True, size=1, price=float("inf"))

        with self.assertRaises(ValueError):
            book.process(Order(uid=2, is_bid=True, size=1, price=float("nan")))

    def test_closed_book_rejects_new_operations(self):
        book = LimitOrderBook()
        book.process(Order(uid=1, is_bid=True, size=3, price=50))
        book.close()

        with self.assertRaisesRegex(RuntimeError, "book is closed"):
            book.process(Order(uid=2, is_bid=True, size=2, price=55))
        with self.assertRaisesRegex(RuntimeError, "book is closed"):
            book.add(Order(uid=3, is_bid=False, size=2, price=60))
        with self.assertRaisesRegex(RuntimeError, "book is closed"):
            book.levels()
        self.assertIsNone(book.best_bid)
        self.assertIsNone(book.best_ask)

    def test_snapshots_are_independent_from_underlying_book_state(self):
        book = LimitOrderBook()
        book.process(Order(uid=1, is_bid=True, size=6, price=100))
        snapshot = book.best_bid
        self.assertIsNotNone(snapshot)

        book.process(Order(uid=2, is_bid=True, size=4, price=105))
        self.assertEqual(snapshot.price, 100)
        self.assertEqual(snapshot.size, 6)
        self.assertEqual(book.best_bid.price, 105)

        levels = book.levels()
        first_bid = levels["bids"][0]
        book.process(Order(uid=1, is_bid=True, size=0, price=100))
        self.assertEqual(first_bid.price, 105)

    def test_invalid_uid_ranges_rejected(self):
        with self.assertRaises(ValueError):
            Order(uid=-1, is_bid=True, size=1, price=100)
        with self.assertRaises(ValueError):
            Order(uid=(1 << 64), is_bid=True, size=1, price=100)

    def test_repeated_close_cycle_is_safe(self):
        for _ in range(3):
            book = LimitOrderBook()
            book.process(Order(uid=1, is_bid=True, size=3, price=50))
            book.close()
            self.assertIsNone(book.best_bid)
            self.assertIsNone(book.best_ask)


if __name__ == "__main__":
    unittest.main()
