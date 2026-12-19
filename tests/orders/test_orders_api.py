"""
Tests of sale order functionality API
"""

from app.shipping.models.shipping import NoShipping
from datetime import datetime, timedelta

from unittest.mock import MagicMock, patch

import requests
from tests import BaseTestCase, db
from app.models import Country
from app.addresses.models import Address
from app.currencies.models import Currency
from app.orders.models.order import Order
from app.orders.models.order_status import OrderStatus
from app.orders.models.order_product import (
    OrderProduct,
    OrderProductStatus,
    OrderProductStatusEntry,
)
from app.orders.models.subcustomer import Subcustomer
from app.orders.models.suborder import Suborder
from app.products.models import Product
from app.purchase.models import Company, PurchaseOrder
from app.settings.models import Setting
from app.shipping.models.shipping import PostponeShipping, Shipping, ShippingRate
from app.users.models.role import Role
from app.users.models.user import User


class TestOrdersApi(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()

        admin_role = Role(name="admin")
        self.user = User(
            username="user1_test_orders_api",
            email="root_test_orders_api@name.com",
            password_hash="pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576",
            enabled=True,
            roles=[Role(name="allow_create_po")],
        )
        self.admin = User(
            username="root_test_orders_api",
            email="root_test_orders_api@name.com",
            password_hash="pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576",
            enabled=True,
            roles=[admin_role],
        )
        self.try_add_entities(
            [
                self.user,
                self.admin,
                admin_role,
                Currency(code="USD", rate=0.5),
                Currency(code="EUR", rate=0.5),
                Currency(code="CZK", rate=1),
                Country(id="c1", name="country1"),
                Product(id="0000", name="Test product", price=10, weight=10),
                Shipping(id=1, name="Shipping1"),
                ShippingRate(
                    shipping_method_id=1, destination="c1", weight=1000, rate=100
                ),
                ShippingRate(
                    shipping_method_id=1, destination="c1", weight=10000, rate=200
                ),
                NoShipping(id=999),
            ]
        )

    def test_create_order(self):
        self.try_add_entities(
            [Product(id="0001", name="Product 1", price=10, weight=10)]
        )
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "1", "quantity": "1"},
                            ],
                        }
                    ],
                },
            )
        )
        self.assertEqual(res.status_code, 200)
        created_order_id = res.json["order_id"]
        order = db.session.get(Order, created_order_id)
        self.assertEqual(order.total_base_currency, 2620)
        self.assertEqual(order.shipping.name, "Shipping1")

    def test_create_weightless_order(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        self.try_add_entities([Product(id=gen_id, name="0", price=10, weight=0)])
        order = Order(id=gen_id, user=self.user, status=OrderStatus.pending)
        suborder = Suborder(order=order)
        self.try_add_entities(
            [
                Order(user=self.user),
                order,
                suborder,
                OrderProduct(suborder=suborder, product_id=gen_id, quantity=1),
            ]
        )
        suborder.get_total()

    def test_create_order_over_10_products(self):
        self.try_add_entities(
            [
                Product(id="0001", name="Product 1", price=10, weight=10),
                Product(id="0002", name="Product 2", price=10, weight=10),
                Product(id="0003", name="Product 3", price=10, weight=10),
                Product(id="0004", name="Product 4", price=10, weight=10),
                Product(id="0005", name="Product 5", price=10, weight=10),
                Product(id="0006", name="Product 6", price=10, weight=10),
                Product(id="0007", name="Product 7", price=10, weight=10),
                Product(id="0008", name="Product 8", price=10, weight=10),
                Product(id="0009", name="Product 9", price=10, weight=10),
                Product(id="0010", name="Product 10", price=10, weight=10),
                Product(id="0011", name="Product 11", price=10, weight=10),
                Product(id="0012", name="Product 12", price=10, weight=10),
                Product(id="0013", name="Product 13", price=10, weight=10),
                Product(id="0014", name="Product 14", price=10, weight=10),
                Product(id="0015", name="Product 15", price=10, weight=10),
                Product(id="0016", name="Product 16", price=10, weight=10),
                Product(id="0017", name="Product 17", price=10, weight=10),
                Product(id="0018", name="Product 18", price=10, weight=10),
                Product(id="0019", name="Product 19", price=10, weight=10),
                Product(id="0020", name="Product 20", price=10, weight=10),
            ]
        )
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "1", "quantity": "1"},
                                {"item_code": "2", "quantity": "1"},
                                {"item_code": "3", "quantity": "1"},
                                {"item_code": "4", "quantity": "1"},
                                {"item_code": "5", "quantity": "1"},
                                {"item_code": "6", "quantity": "1"},
                                {"item_code": "7", "quantity": "1"},
                                {"item_code": "8", "quantity": "1"},
                                {"item_code": "9", "quantity": "1"},
                                {"item_code": "10", "quantity": "1"},
                                {"item_code": "11", "quantity": "1"},
                                {"item_code": "12", "quantity": "1"},
                                {"item_code": "13", "quantity": "1"},
                                {"item_code": "14", "quantity": "1"},
                                {"item_code": "15", "quantity": "1"},
                                {"item_code": "16", "quantity": "1"},
                                {"item_code": "17", "quantity": "1"},
                                {"item_code": "18", "quantity": "1"},
                                {"item_code": "19", "quantity": "1"},
                                {"item_code": "20", "quantity": "1"},
                            ],
                        }
                    ],
                },
            )
        )
        self.assertEqual(res.status_code, 200)
        created_order_id = res.json["order_id"]
        order = db.session.get(Order, created_order_id)
        self.assertEqual(len(order.order_products), 21)
        self.assertEqual(len(order.suborders), 3)

    def test_create_order_overweight(self):
        self.try_add_entities(
            [Product(id="0001", name="Product 1", price=10, weight=1000)]
        )
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "1", "quantity": "11"},
                            ],
                        }
                    ],
                },
            )
        )
        self.assertEqual(res.status_code, 409)

    def test_create_order_wrong_input(self):
        res = self.try_user_operation(
            lambda: self.client.post("/api/v1/order", json={})
        )
        self.assertEqual(res.status_code, 409)
        res = self.client.post("/api/v1/order", json={"customer_name": "User1"})
        self.assertEqual(res.status_code, 409)
        res = self.client.post(
            "/api/v1/order", json={"customer_name": "User1", "address": "Address1"}
        )
        self.assertEqual(res.status_code, 409)
        res = self.client.post(
            "/api/v1/order",
            json={"customer_name": "User1", "address": "Address1", "city_eng": "City1"},
        )
        self.assertEqual(res.status_code, 409)
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
            },
        )
        self.assertEqual(res.status_code, 409)
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "zip": "0000",
            },
        )
        self.assertEqual(res.status_code, 409)
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "zip": "0000",
                "shipping": "1",
            },
        )
        self.assertEqual(res.status_code, 409)
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "zip": "0000",
                "shipping": "1",
                "phone": "1",
            },
        )
        self.assertEqual(res.status_code, 409)
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "country": "c1",
                "city_eng": "City1",
                "zip": "00001111222233334444",
                "shipping": "1",
                "phone": "1",
                "comment": None,
                "suborders": [
                    {
                        "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                        "items": [
                            {"item_code": "0000", "quantity": "1"},
                            {"item_code": "1", "quantity": "11"},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(res.status_code, 409)
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "zip": "0000",
                "shipping": "1",
                "phone": "1",
                "comment": None,
                "suborders": [
                    {
                        "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                        "items": [
                            {"item_code": "0000", "quantity": "1"},
                            {"item_code": "1", "quantity": "11"},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(res.status_code, 200)

    def test_create_order_double_product(self):
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "0000", "quantity": "1"},
                            ],
                        }
                    ],
                },
            )
        )
        self.assertEqual(res.status_code, 200)
        created_order_id = res.json["order_id"]
        order = db.session.get(Order, created_order_id)
        self.assertEqual(len(order.suborders[0].order_products), 1)
        self.assertEqual(order.suborders[0].order_products[0].quantity, 2)

    def test_handle_wrong_subcustomer_data(self):
        self.try_add_entities(
            [Product(id="0001", name="Product 1", price=10, weight=10)]
        )
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, " + "P@ssw0rd" * 5,
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "1", "quantity": "1"},
                            ],
                        }
                    ],
                },
            )
        )
        self.assertEqual(res.status_code, 400)
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "zip": "0000",
                "shipping": "1",
                "phone": "1",
                "comment": "",
                "suborders": [
                    {
                        "subcustomer": "A000, Subcustomer1, " + "P@ssw0rd",
                        "items": [
                            {"item_code": "0000", "quantity": "1"},
                            {"item_code": "1", "quantity": "1"},
                        ],
                    },
                    {
                        "subcustomer": "A001, Subcustomer2, " + "P@ssw0rd",
                        "items": [
                            {"item_code": "0000", "quantity": "1"},
                            {"item_code": "1", "quantity": ""},
                        ],
                    },
                ],
            },
        )
        self.assertEqual(res.status_code, 409)

    def test_update_subcustomer_password(self):
        self.try_add_entities(
            [Product(id="0001", name="Product 1", price=10, weight=10)]
        )
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "00000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "1", "quantity": "1"},
                            ],
                        }
                    ],
                },
            )
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Subcustomer.query.filter_by(username="A000").count(), 1)
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "zip": "0000",
                "shipping": "1",
                "phone": "1",
                "comment": "",
                "suborders": [
                    {
                        "subcustomer": "A000, Subcustomer1, 111",
                        "items": [
                            {"item_code": "0000", "quantity": "1"},
                            {"item_code": "1", "quantity": "1"},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(res.status_code, 200)
        subcustomer = Subcustomer.query.filter_by(username="A000")
        self.assertEqual(subcustomer.count(), 1)
        self.assertEqual(subcustomer.first().password, "111")

    def test_update_subcustomer_center_code(self):
        self.try_add_entities(
            [Product(id="0001", name="Product 1", price=10, weight=10)]
        )
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "00000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "subcustomer_center_code": "111",
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "1", "quantity": "1"},
                            ],
                        }
                    ],
                },
            )
        )
        assert res.status_code == 200
        assert Subcustomer.query.filter_by(username="A000").count() == 1
        assert Subcustomer.query.filter_by(username="A000").first().center_code == "111"
        
    def test_delete_order(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        order = Order(id=gen_id, user=self.user, status=OrderStatus.pending)
        order.params["p1"] = "P1"  # type: ignore
        order1 = Order(id=gen_id + "1", user=self.user, status=OrderStatus.shipped)
        order2 = Order(id=gen_id + "2", user=self.user)
        suborder = Suborder(order=order)
        self.try_add_entities(
            [
                Order(user=self.user),
                order,
                order1,
                order2,
                suborder,
                OrderProduct(suborder=suborder, product_id="0000"),
                OrderProduct(suborder=suborder, product_id="0000"),
            ]
        )
        res = self.try_admin_operation(
            lambda: self.client.delete(f"/api/v1/admin/order/{gen_id}")
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Order.query.count(), 3)
        res = self.client.delete(f"/api/v1/admin/order/{order1.id}")
        self.assertEqual(res.status_code, 409)
        self.assertEqual(Order.query.count(), 3)
        res = self.client.delete(f"/api/v1/admin/order/{order2.id}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(Order.query.count(), 2)

    def test_save_order(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        self.try_add_entities([Order(id=gen_id, user=self.user)])
        res = self.try_admin_operation(
            admin_only=True,
            operation=lambda: self.client.post(
                f"/api/v1/order/{gen_id}",
                json={
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "customer_name": "Customer1",
                    "phone": "1",
                    "zip": "1",
                    "shipping": "1",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [{"item_code": "0000", "quantity": "100"}],
                        }
                    ],
                },
            ),
        )
        self.assertEqual(res.status_code, 200)

    def test_save_order_shipping_change_blocked_when_ready_to_ship(self):
        self.try_add_entities([Shipping(id=2, name="Shipping2")])
        order = Order(user=self.user, country_id="c1", shipping_method_id=1,
                      status=OrderStatus.ready_to_ship)
        self.try_add_entity(order)
        res = self.try_admin_operation(
            admin_only=True,
            operation=lambda: self.client.post(
                f"/api/v1/order/{order.id}",
                json={
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "customer_name": "Customer1",
                    "phone": "1",
                    "zip": "1",
                    "shipping": "2",
                },
            ),
        )
        self.assertEqual(res.status_code, 409)
        db.session.expire_all()
        self.assertEqual(db.session.get(Order, order.id).shipping_method_id, 1)

    def test_save_order_no_shipping_rate(self):
        order = Order(user=self.user, country_id="c1", shipping_method_id=1)
        subcustomer = Subcustomer(name="A001", username="A001")
        suborder = Suborder(order=order, subcustomer=subcustomer)
        self.try_add_entities([
            Product(id="heavy", name="Heavy product", price=10, weight=10000),
            order,
            subcustomer,
            suborder,
        ])
        self.try_add_entities([
            OrderProduct(suborder=suborder, product_id="heavy", price=10, quantity=2),
        ])
        res = self.try_admin_operation(
            admin_only=True,
            operation=lambda: self.client.post(
                f"/api/v1/admin/order/{order.id}",
                json={
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "customer_name": "Customer1",
                    "phone": "1",
                    "zip": "1",
                    "shipping": "1",
                },
            ),
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn('error', res.get_json())

    def test_save_order_boxes_are_typed_when_signal_fires(self):
        from app.orders.signals import sale_order_boxes_changed
        order = Order(user=self.user, country_id="c1", shipping_method_id=1)
        self.try_add_entity(order)
        seen = []

        def capture(sender, **_):
            seen.extend(
                (b.quantity, b.weight, b.length, b.width, b.height)
                for b in sender.boxes)

        sale_order_boxes_changed.connect(capture)
        try:
            res = self.try_admin_operation(
                admin_only=True,
                operation=lambda: self.client.post(
                    f"/api/v1/admin/order/{order.id}",
                    json={"boxes": [{"quantity": "2", "weight": "6800",
                                     "length": "42", "width": "30",
                                     "height": "19"}]},
                ),
            )
        finally:
            sale_order_boxes_changed.disconnect(capture)
        self.assertEqual(res.status_code, 200)
        self.assertTrue(seen)
        for values in seen:
            self.assertEqual(values, (2, 6800, 42, 30, 19))

    def test_save_order_add_suborder(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        self.try_add_entities([Order(id=gen_id, user=self.user)])
        res = self.try_admin_operation(
            admin_only=True,
            operation=lambda: self.client.post(
                f"/api/v1/order/{gen_id}",
                json={
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "customer_name": "Customer1",
                    "phone": "1",
                    "zip": "1",
                    "shipping": "1",
                    "suborders": [
                        {
                            "subcustomer": "test, test, test",
                            "items": [{"item_code": "0000", "quantity": 1}],
                        }
                    ],
                },
            ),
        )
        self.assertEqual(res.status_code, 200)

    def test_create_order_from_draft(self):
        order = Order(user=self.user, status=OrderStatus.draft)
        order.params["p1"] = "P1"  # type: ignore
        subcustomer = Subcustomer(name="A000", username="A000")
        suborder = Suborder(order=order, subcustomer=subcustomer)
        self.try_add_entities(
            [
                order,
                suborder,
                subcustomer,
                OrderProduct(
                    suborder=suborder, product_id="0000", price=10, quantity=10
                ),
            ]
        )
        self.try_user_operation(
            operation=lambda: self.client.post(
                f"/api/v1/order/{order.id}",
                json={
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "customer_name": "Customer1",
                    "phone": "1",
                    "zip": "1",
                    "shipping": "999",
                    "suborders": [
                        {
                            "subcustomer": "A000",
                            "seq_num": 1,
                            "items": [{"item_code": "0000", "quantity": 3000}],
                        }
                    ],
                    "params": {"p1": "P1"},
                },
            )
        )
        o = Order.query.first()
        self.assertEqual(o.address, "Address1")

    def test_increase_order_amount_over_free_shipping_threshold(self):
        order = Order(user=self.user)
        subcustomer = Subcustomer(name="A000", username="A000")
        suborder = Suborder(order=order, subcustomer=subcustomer)
        self.try_add_entities(
            [
                order,
                suborder,
                subcustomer,
                OrderProduct(
                    suborder=suborder, product_id="0000", price=10, quantity=10
                ),
            ]
        )
        res = self.try_admin_operation(
            admin_only=True,
            operation=lambda: self.client.post(
                f"/api/v1/order/{order.id}",
                json={
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "customer_name": "Customer1",
                    "phone": "1",
                    "zip": "1",
                    "shipping": "999",
                    "suborders": [
                        {
                            "subcustomer": "A000",
                            "seq_num": 1,
                            "items": [{"item_code": "0000", "quantity": 3000}],
                        }
                    ],
                },
            ),
        )
        self.assertEqual(res.status_code, 200)
        order = db.session.get(Order, order.id)
        self.assertEqual(order.total_base_currency, 30000)

    def test_get_orders(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        order = Order(id=gen_id, user=self.user, country_id="c1", shipping_method_id=1)
        suborder = Suborder(order=order)
        self.try_add_entities(
            [
                order,
                suborder,
                OrderProduct(
                    id=10, suborder=suborder, product_id="0000", price=10, quantity=10
                ),
            ]
        )

        res = self.try_user_operation(lambda: self.client.get("/api/v1/order"))
        self.assertEqual(res.json[0]["total"], 2700)

    def test_get_orders_by_age(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        o1 = Order(id=gen_id, user=self.user, country_id="c1", shipping_method_id=1)
        o2 = Order(
            id=gen_id + "2",
            user=self.user,
            country_id="c1",
            shipping_method_id=1,
            when_created=datetime.now() - timedelta(days=2),
        )
        so1 = Suborder(order=o1)
        so2 = Suborder(order=o2)
        self.try_add_entities(
            [
                o1,
                o2,
                so1,
                so2,
                OrderProduct(
                    id=10, suborder=so1, product_id="0000", price=10, quantity=10
                ),
                OrderProduct(
                    id=20, suborder=so2, product_id="0000", price=10, quantity=20
                ),
            ]
        )

        res = self.try_admin_operation(
            lambda: self.client.get("/api/v1/admin/order?days=1")
        )
        self.assertEqual(len(res.json), 1)

    def test_get_order(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        order = Order(id=gen_id, user=self.user, user_currency_code='USD')
        suborder = Suborder(order=order)
        self.try_add_entities([Product(id=gen_id, price=10, weight=10)])
        self.try_add_entities(
            [
                order,
                suborder,
                OrderProduct(
                    suborder=suborder, product_id=gen_id, price=10, quantity=10
                ),
                Order(id=gen_id + "1", user=self.user, status=OrderStatus.pending),
            ]
        )
        res = self.try_user_operation(
            lambda: self.client.get(f"/api/v1/order/{gen_id}")
        )
        self.assertEqual(res.json["total"], 2600)
        # total_user_currency is the user-selected currency amount (USD, rate=0.5)
        self.assertAlmostEqual(res.json["total_user_currency"], 1300.0, places=2)
        self.assertEqual(res.json["user_currency_code"], 'USD')
        # total_cur1/total_cur2 are kept as backward-compat aliases for the frontend
        self.assertIn("total_cur1", res.json)
        self.assertIn("total_cur2", res.json)
        self.assertEqual(res.json["user"], self.user.username)
        self.assertEqual(len(res.json["order_products"]), 1)
        res = self.client.get("/api/v1/order")
        self.assertEqual(len(res.json), 2)
        res = self.client.get("/api/v1/order?status=pending")
        self.assertEqual(res.json[0]["status"], "pending")

    def test_get_order_products(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        subcustomer = Subcustomer()
        order = Order(
            id=gen_id,
            user_id=self.user.id,
            status=OrderStatus.pending,
            country_id="c1",
            shipping_method_id=1,
            tracking_id="T00",
            tracking_url="https://tracking.fake/T00",
        )
        suborder = Suborder(order=order, subcustomer=subcustomer)
        self.try_add_entities([order, subcustomer, suborder])

        res = self.try_user_operation(
            lambda: self.client.get("/api/v1/admin/order/product")
        )

    def test_save_order_product(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        op_id = datetime.now().microsecond
        order = Order(id=gen_id, user=self.user)
        suborder = Suborder(id=op_id, order=order)
        self.try_add_entities(
            [
                order,
                suborder,
                OrderProduct(
                    id=op_id,
                    suborder_id=op_id,
                    product_id="0000",
                    price=10,
                    quantity=10,
                    status="pending",
                ),
            ]
        )
        res = self.try_admin_operation(
            lambda: self.client.post(
                f"/api/v1/admin/order/product/{op_id}", json={"quantity": 100}
            )
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json["quantity"], 100)

        res = self.client.get(f"/api/v1/admin/order/{gen_id}")
        self.assertTrue(res.json["total_base_currency"], 1010)

    def test_get_order_product_status_history(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        subcustomer = Subcustomer()
        order = Order(
            id=gen_id,
            user_id=self.user.id,
            status="pending",
            country_id="c1",
            tracking_id="T00",
            tracking_url="https://tracking.fake/T00",
        )
        suborder = Suborder(order=order, subcustomer=subcustomer)
        self.try_add_entities(
            [
                order,
                subcustomer,
                suborder,
                OrderProduct(
                    id=10, suborder=suborder, product_id="0000", price=10, quantity=10
                ),
                OrderProductStatusEntry(
                    order_product_id=10,
                    user_id=self.admin.id,
                    when_created=datetime(2020, 1, 1, 1, 0, 0),
                    status=OrderProductStatus.pending,
                ),
            ]
        )
        res = self.try_user_operation(
            lambda: self.client.get("/api/v1/order/product/10/status/history")
        )
        res = self.client.get("/api/v1/order/product/10/status/history")
        self.assertEqual(
            res.json,
            [
                {
                    "when_created": "2020-01-01 01:00:00",
                    "set_by": "root_test_orders_api",
                    "status": "pending",
                }
            ],
        )
        res = self.client.get("/api/v1/order/product/30/status/history")
        self.assertEqual(res.status_code, 404)

    def _login_response(self, status, body):
        response = MagicMock()
        response.status_code = status
        response.json.return_value = body
        return response

    @patch("common.utils.atomy_login.requests.post")
    def test_validate_subcustomer(self, mock_post):
        setting = Setting(key="order.new.check_subcustomers", value=1, default_value=1)
        self.try_add_entities([setting])
        # The app is shared between tests: restore its config afterwards
        config_patch = patch.dict(self.app.config, {
            "ATOMY_LOGIN_URL": "http://atomy-login:8000",
            "SOCKS5_PROXY": "proxy.local:1080",
        })
        config_patch.start()
        self.addCleanup(config_patch.stop)
        mock_post.return_value = self._login_response(200, {
            "cookieHeader": "JSESSIONID=abc",
            "cookies": [{"name": "JSESSIONID", "value": "abc",
                         "domain": ".atomy.com", "path": "/"}],
            "userAgent": "Mozilla/5.0 Test",
            "warnings": ["inactive"],
            "reused": False,
        })
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order/subcustomer/validate",
                json={"subcustomer": "23426444, Mike, atomy#01"},
            )
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json["result"], "success")
        mock_post.assert_called_once()
        self.assertEqual(mock_post.call_args.args[0],
                         "http://atomy-login:8000/sessions")
        payload = mock_post.call_args.kwargs["json"]
        self.assertEqual(payload["username"], "23426444")
        self.assertEqual(payload["password"], "atomy#01")
        self.assertEqual(payload["socks5Proxy"], "socks5://proxy.local:1080")
        self.assertTrue(payload["reuse"])

        # Any non-200 response means the subcustomer isn't validated
        for status, error in (
            (401, "invalid_credentials"), (409, "registration_required"),
            (422, "captcha_failed"), (422, "login_failed"),
            (503, "browser_unavailable"), (504, "login_timeout"),
            (500, "internal_error"), (400, "invalid_request"),
        ):
            with self.subTest(status=status, error=error):
                mock_post.return_value = self._login_response(
                    status, {"error": error, "message": f"msg {error}"})
                res = self.client.post(
                    "/api/v1/order/subcustomer/validate",
                    json={"subcustomer": "23426444, Mike, wrong"},
                )
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json["result"], "failure")
                self.assertIn(f"msg {error}", res.json["message"])

        # The login service is unreachable
        mock_post.side_effect = requests.ConnectionError("refused")
        res = self.client.post(
            "/api/v1/order/subcustomer/validate",
            json={"subcustomer": "23426444, Mike, atomy#01"},
        )
        self.assertEqual(res.json["result"], "failure")
        mock_post.side_effect = None

        # Unparseable subcustomer: the service isn't called
        mock_post.reset_mock()
        res = self.client.post(
            "/api/v1/order/subcustomer/validate",
            json={"subcustomer": "test"},
        )
        self.assertEqual(res.json["result"], "failure")
        mock_post.assert_not_called()

        # The login service isn't configured
        self.app.config["ATOMY_LOGIN_URL"] = ""
        res = self.client.post(
            "/api/v1/order/subcustomer/validate",
            json={"subcustomer": "23426444, Mike, atomy#01"},
        )
        self.assertEqual(res.json["result"], "failure")
        mock_post.assert_not_called()

        # Test subcustomer isn't to be checked
        setting.value = False
        res = self.client.post(
            "/api/v1/order/subcustomer/validate",
            json={"subcustomer": "test, test, test"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json["result"], "success")
        mock_post.assert_not_called()

    def test_parse_subcustomer(self):
        from app.orders.routes.api import parse_subcustomer

        result = parse_subcustomer("test,test,test")
        self.assertEqual(result[0].password, "test")
        result = parse_subcustomer("test,test,test,")
        self.assertEqual(result[0].password, "test,")

    def test_get_orders_to_attach(self):
        postpone_shipping = PostponeShipping()
        self.try_add_entities(
            [
                postpone_shipping,
                Order(
                    shipping=postpone_shipping,
                    user=self.user,
                    status=OrderStatus.pending,
                ),
            ]
        )
        res = self.try_user_operation(
            lambda: self.client.get("/api/v1/order?to_attach")
        )
        self.assertEqual(len(res.json), 1)

    def test_postponed_orders(self):
        postpone_shipping = PostponeShipping()
        postponed_order = Order(
            shipping=postpone_shipping, user=self.user, status=OrderStatus.pending
        )
        suborder = Suborder(order=postponed_order)
        self.try_add_entities(
            [
                postpone_shipping,
                postponed_order,
                suborder,
                OrderProduct(
                    suborder=suborder, product_id="0000", price=10, quantity=10
                ),
            ]
        )
        postponed_order1 = Order(
            shipping=postpone_shipping, user=self.user, status=OrderStatus.pending
        )
        suborder1 = Suborder(order=postponed_order1)
        self.try_add_entities(
            [
                postponed_order1,
                suborder1,
                OrderProduct(
                    suborder=suborder1, product_id="0000", price=10, quantity=10
                ),
            ]
        )
        postponed_order.update_total()
        postponed_order1.update_total()
        res = self.try_admin_operation(
            admin_only=True,
            operation=lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [{"item_code": "0000", "quantity": "100"}],
                        }
                    ],
                    "attached_orders": [postponed_order.id],
                },
            ),
        )
        self.assertEqual(res.status_code, 200)
        order = db.session.get(Order, res.json["order_id"])
        self.assertEqual(len(order.attached_orders), 1)
        self.assertEqual(order.shipping_base_currency, 200)
        self.assertEqual(order.total_base_currency, 3700)
        self.client.post(
            f"/api/v1/order/{order.id}",
            json={
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "customer_name": "User1",
                "phone": "1",
                "zip": "0000",
                "shipping": "1",
                "attached_orders": [postponed_order.id, postponed_order1.id],
                "suborders": [
                    {
                        "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                        "items": [{"item_code": "0000", "quantity": "100"}],
                    }
                ],
            },
        )
        db.session.refresh(order)
        self.assertEqual(len(order.attached_orders), 2)
        self.assertEqual(order.shipping_base_currency, 200)
        self.assertEqual(order.total_base_currency, 3700)

    def test_pay_order(self):
        self.user.balance = 2600
        order = Order(user=self.user, status=OrderStatus.pending)
        suborder = Suborder(order=order)
        self.try_add_entities(
            [
                order,
                suborder,
                OrderProduct(
                    suborder=suborder,
                    product_id="0000",
                    price=10,
                    quantity=10,
                    status="purchased",
                ),
            ]
        )
        res = self.try_admin_operation(
            lambda: self.client.post(
                f"/api/v1/admin/order/{order.id}", json={"status": "shipped"}
            )
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.user.balance, 0)

    def test_create_empty_order(self):
        self.try_add_entities(
            [Product(id="0001", name="Product 1", price=10, weight=10)]
        )
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "1", "quantity": "1"},
                            ],
                        },
                        {
                            "subcustomer": "A001, Subcustomer1, P@ssw0rd",
                            "items": [{"item_code": "", "quantity": 1}],
                        },
                    ],
                },
            )
        )
        self.assertEqual(res.status_code, 200)
        created_order_id = res.json["order_id"]
        order = db.session.get(Order, created_order_id)
        self.assertEqual(len(order.suborders), 1)
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "zip": "0000",
                "shipping": "1",
                "phone": "",
                "comment": "",
                "suborders": [
                    {
                        "subcustomer": "A001, Subcustomer1, P@ssw0rd",
                        "items": [{"item_code": "", "quantity": 1}],
                    }
                ],
            },
        )
        self.assertEqual(res.status_code, 409)

    def test_finish_order_with_unfinished_products(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        self.try_add_entities(
            [
                Product(id="0001", name="Product 1", price=10, weight=10),
                Product(id="0002", name="Product 2", price=10, weight=10),
                Product(id="0003", name="Product 3", price=10, weight=10),
                Order(id=gen_id),
            ]
        )
        self.try_add_entities(
            [
                Suborder(id=gen_id, order_id=gen_id),
                OrderProduct(
                    suborder_id=gen_id,
                    product_id="0001",
                    quantity=1,
                    status=OrderProductStatus.pending,
                ),
                OrderProduct(
                    suborder_id=gen_id,
                    product_id="0002",
                    quantity=1,
                    status=OrderProductStatus.pending,
                ),
                OrderProduct(
                    suborder_id=gen_id,
                    product_id="0003",
                    quantity=1,
                    status=OrderProductStatus.pending,
                ),
            ]
        )
        res = self.try_admin_operation(
            lambda: self.client.post(
                f"/api/v1/admin/order/{gen_id}", json={"status": "shipped"}
            )
        )
        self.assertEqual(res.status_code, 409)

    def test_finish_order_with_unavailable_products(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        self.try_add_entities(
            [
                Product(id="0001", name="Product 1", price=10, weight=10, points=10),
                Product(id="0002", name="Product 2", price=10, weight=10, points=10),
                Product(id="0003", name="Product 3", price=10, weight=10, points=10),
                Order(id=gen_id, country_id="c1", shipping_method_id=1, user=self.user),
            ]
        )
        self.try_add_entities(
            [
                Suborder(id=gen_id, order_id=gen_id),
                OrderProduct(
                    suborder_id=gen_id,
                    product_id="0001",
                    quantity=1,
                    status=OrderProductStatus.purchased,
                ),
                OrderProduct(
                    suborder_id=gen_id,
                    product_id="0002",
                    quantity=1,
                    status=OrderProductStatus.purchased,
                ),
                OrderProduct(
                    suborder_id=gen_id,
                    product_id="0003",
                    quantity=1,
                    status=OrderProductStatus.unavailable,
                ),
            ]
        )
        res = self.try_admin_operation(
            lambda: self.client.post(
                f"/api/v1/admin/order/{gen_id}", json={"status": "shipped"}
            )
        )
        self.assertEqual(res.status_code, 200)
        order = db.session.get(Order, gen_id)
        self.assertEqual(order.total_base_currency, 2620)
        self.assertEqual(order.get_total_points(), 20)

    def test_delete_last_order_item_in_suborder(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        self.try_add_entities(
            [
                Product(id="0001", name="Product 1", price=10, weight=10, points=10),
                Order(id=gen_id, country_id="c1", shipping_method_id=1, user=self.user),
            ]
        )
        self.try_add_entities(
            [
                Suborder(id=gen_id, order_id=gen_id),
                OrderProduct(
                    suborder_id=gen_id,
                    product_id="0001",
                    quantity=1,
                    status=OrderProductStatus.pending,
                ),
                Suborder(id=gen_id + "2", order_id=gen_id),
                OrderProduct(
                    suborder_id=gen_id + "2",
                    product_id="0001",
                    quantity=1,
                    status=OrderProductStatus.pending,
                ),
            ]
        )

        res = self.try_admin_operation(
            admin_only=True,
            operation=lambda: self.client.post(
                f"/api/v1/order/{gen_id}",
                json={
                    "suborders": [
                        {
                            "subcustomer": "A001, Subcustomer1, P@ssw0rd",
                            "items": [{"item_code": "0001", "quantity": 1}],
                        }
                    ]
                },
            ),
        )
        self.assertEqual(res.status_code, 200)
        order = db.session.get(Order, gen_id)
        self.assertEqual(len(order.suborders), 1)

    def test_delete_order_draft(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        order1 = Order(
            id=gen_id,
            country_id="c1",
            shipping_method_id=1,
            user=self.user,
            status=OrderStatus.pending,
        )
        order2 = Order(
            id=gen_id + "2",
            country_id="c1",
            shipping_method_id=1,
            user=self.user,
            status=OrderStatus.pending,
        )
        order3 = Order(
            id=gen_id + "3",
            country_id="c1",
            shipping_method_id=1,
            user=self.user,
            status=OrderStatus.pending,
        )
        self.try_add_entities(
            [
                order1,
                order2,
                order3,
                Suborder(id=order1.id, order_id=order1.id),
                OrderProduct(
                    suborder_id=order1.id,
                    product_id="0000",
                    quantity=1,
                    status=OrderProductStatus.pending,
                ),
                Suborder(id=order2.id, order_id=order2.id),
                OrderProduct(
                    suborder_id=order2.id,
                    product_id="0000",
                    quantity=1,
                    status=OrderProductStatus.pending,
                ),
                Suborder(id=order3.id, order_id=order3.id),
                OrderProduct(
                    suborder_id=order3.id,
                    product_id="0000",
                    quantity=1,
                    status=OrderProductStatus.pending,
                ),
            ]
        )

        # First try to delete non-draft order. Should return 404
        res = self.try_user_operation(
            operation=lambda: self.client.delete(f"/api/v1/order/{order2.id}")
        )
        self.assertEqual(res.status_code, 404)
        self.assertEqual(Order.query.count(), 3)

        # Now deleting draft
        order2.status = OrderStatus.draft
        order3.status = OrderStatus.draft
        db.session.commit()
        res = self.client.delete(f"/api/v1/order/{order3.id}")
        self.assertEqual(res.status_code, 200)
        orders = Order.query.all()
        self.assertEqual(orders, [order1, order2])
        # self.assertEqual(Order.query.last(), order3)

    def test_order_status(self):
        order = Order(status=OrderStatus.ready_to_ship)
        db.session.add(order)
        db.session.flush()

    def test_set_status_shipped_twice(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        self.try_add_entities(
            [
                Order(
                    id=gen_id,
                    user=self.user,
                    status=OrderStatus.pending,
                    country_id="c1",
                    total_base_currency=1000,
                )
            ]
        )
        self.user.balance = 1000
        db.session.commit()
        res = self.try_admin_operation(
            lambda: self.client.post(
                f"/api/v1/admin/order/{gen_id}", json={"status": "shipped"}
            )
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.user.balance, 0)
        self.client.post(f"/api/v1/admin/order/{gen_id}", json={"status": "shipped"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.user.balance, 0)

    def test_set_status_refused_when_shipping_not_ready(self):
        gen_id = f"{__name__}-{int(datetime.now().timestamp())}"
        self.try_add_entities([Order(id=gen_id, user=self.user,
                                     status=OrderStatus.packed,
                                     shipping_method_id=1, country_id="c1")])
        with patch.object(Shipping, "is_ready_to_ship",
                          return_value=(False, "No boxes defined for the order")):
            res = self.try_admin_operation(
                lambda: self.client.post(
                    f"/api/v1/admin/order/{gen_id}", json={"status": "ready_to_ship"}
                )
            )
        self.assertEqual(res.status_code, 409)
        self.assertIn("No boxes defined", res.get_data(as_text=True))
        self.assertEqual(db.session.get(Order, gen_id).status, OrderStatus.packed)

    def test_create_order_draft(self):
        self.try_add_entities(
            [
                Order(id=f"ORD-drft-{self.user.id}-1", seq_num=1),
                Order(id=f"ORD-drft-{self.user.id}-9", seq_num=9),
                Order(id=f"ORD-drft-{self.user.id}-10", seq_num=10),
                Product(id="0001", name="Product 1", price=10, weight=10),
            ]
        )
        # Create draft between existing
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "draft": True,
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "1", "quantity": "1"},
                            ],
                        }
                    ],
                },
            )
        )
        self.assertEqual(res.json["order_id"], f"ORD-drft-{self.user.id}-2")
        db.session.get(Order, f"ORD-drft-{self.user.id}-1").delete()
        db.session.get(Order, f"ORD-drft-{self.user.id}-2").delete()

        # Create draft at the beginning
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "zip": "0000",
                "shipping": "1",
                "phone": "1",
                "comment": "",
                "draft": True,
                "suborders": [
                    {
                        "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                        "items": [
                            {"item_code": "0000", "quantity": "1"},
                            {"item_code": "1", "quantity": "1"},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(res.json["order_id"], f"ORD-drft-{self.user.id}-1")
        db.session.get(Order, f"ORD-drft-{self.user.id}-9").delete()
        db.session.get(Order, f"ORD-drft-{self.user.id}-10").delete()

        # Create draft at the end
        res = self.client.post(
            "/api/v1/order",
            json={
                "customer_name": "User1",
                "address": "Address1",
                "city_eng": "City1",
                "country": "c1",
                "zip": "0000",
                "shipping": "1",
                "phone": "1",
                "comment": "",
                "draft": True,
                "suborders": [
                    {
                        "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                        "items": [
                            {"item_code": "0000", "quantity": "1"},
                            {"item_code": "1", "quantity": "1"},
                        ],
                    }
                ],
            },
        )
        self.assertEqual(res.json["order_id"], f"ORD-drft-{self.user.id}-2")

    def test_create_11th_order_draft(self):
        self.try_add_entities(
            [
                Order(id=f"ORD-drft-{self.user.id}-1", seq_num=1),
                Order(id=f"ORD-drft-{self.user.id}-2", seq_num=2),
                Order(id=f"ORD-drft-{self.user.id}-3", seq_num=3),
                Order(id=f"ORD-drft-{self.user.id}-4", seq_num=4),
                Order(id=f"ORD-drft-{self.user.id}-5", seq_num=5),
                Order(id=f"ORD-drft-{self.user.id}-6", seq_num=6),
                Order(id=f"ORD-drft-{self.user.id}-7", seq_num=7),
                Order(id=f"ORD-drft-{self.user.id}-8", seq_num=8),
                Order(id=f"ORD-drft-{self.user.id}-9", seq_num=9),
                Order(id=f"ORD-drft-{self.user.id}-10", seq_num=10),
                Product(id="0001", name="Product 1", price=10, weight=10),
            ]
        )
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "draft": True,
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [
                                {"item_code": "0000", "quantity": "1"},
                                {"item_code": "1", "quantity": "1"},
                            ],
                        }
                    ],
                },
            )
        )
        self.assertEqual(res.status_code, 200)
        created_order_id = res.json["order_id"]
        order = db.session.get(Order, created_order_id)
        self.assertEqual(order.id, f"ORD-drft-{self.user.id}-11")

    def test_create_order_with_po(self):
        self.try_add_entities(
            [
                Product(id="0001", name="Product 1", price=10, weight=10),
                Address(id=1),
                Company(default=True, address_id=1, phone="111"),
            ]
        )
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order",
                json={
                    "customer_name": "User1",
                    "address": "Address1",
                    "city_eng": "City1",
                    "country": "c1",
                    "zip": "0000",
                    "shipping": "1",
                    "phone": "1",
                    "comment": "",
                    "create_po": True,
                    "suborders": [
                        {
                            "subcustomer": "A000, Subcustomer1, P@ssw0rd",
                            "items": [
                                {"item_code": "0001", "quantity": "1"},
                            ],
                        },
                        {
                            "subcustomer": "A001, Subcustomer1, P@ssw0rd",
                            "items": [{"item_code": "0001", "quantity": 1}],
                        },
                    ],
                },
            )
        )
        self.assertEqual(res.status_code, 200)
        order_id = res.json["order_id"]
        purchase_orders = PurchaseOrder.query.filter(
            PurchaseOrder.id.like(f"PO-{order_id[4:]}%")
        )
        self.assertEqual(purchase_orders.count(), 2)


class TestSubustomersAPI(BaseTestCase):
    def setUp(self):
        super().setUp()
        db.create_all()

        admin_role = Role(name="admin")
        self.user = User(
            username="user1_test_subcustomer_api",
            email="user1_test_subcustomer_api@name.com",
            password_hash="pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576",
            enabled=True,
        )
        self.admin = User(
            username="root_test_subcustomer_api",
            email="root_test_subcustomer_api@name.com",
            password_hash="pbkdf2:sha256:150000$bwYY0rIO$320d11e791b3a0f1d0742038ceebf879b8182898cbefee7bf0e55b9c9e9e5576",
            enabled=True,
            roles=[admin_role],
        )
        self.try_add_entities([self.user, self.admin, admin_role])

    def _center_code_config(self, **values):
        # The app is shared between tests: restore its config afterwards
        config = {
            "ATOMY_LOGIN_URL": "http://atomy-login:8000",
            "SOCKS5_PROXY": "proxy.local:1080",
            "NETWORK_MANAGER_URL": "http://network-manager:5001",
        }
        config.update(values)
        config_patch = patch.dict(self.app.config, config)
        config_patch.start()
        self.addCleanup(config_patch.stop)

    @patch("app.orders.routes.subcustomer_api.get_bu_place_from_network")
    @patch("app.orders.routes.subcustomer_api.get_bu_place_from_page")
    def test_get_center_code_from_page(self, mock_page, mock_network):
        self._center_code_config()
        mock_page.return_value = "A000"
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order/subcustomer/center_code", json={"subcustomer": "A000, name, pass"}
            )
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {"result": "success", "center_code": "A000"})
        mock_page.assert_called_once_with(
            "A000", "pass", login_url="http://atomy-login:8000",
            socks5_proxy="proxy.local:1080")
        mock_network.assert_not_called()

    @patch("app.orders.routes.subcustomer_api.get_bu_place_from_network")
    @patch("app.orders.routes.subcustomer_api.get_bu_place_from_page")
    def test_get_center_code_from_network(self, mock_page, mock_network):
        self._center_code_config()
        mock_page.side_effect = Exception("Cloudflare blocked the request")
        mock_network.return_value = "A000"
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order/subcustomer/center_code", json={"subcustomer": "A000, name, pass"}
            )
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {"result": "success", "center_code": "A000"})
        mock_network.assert_called_once_with("A000", "http://network-manager:5001")

    @patch("app.orders.routes.subcustomer_api.get_bu_place_from_network")
    @patch("app.orders.routes.subcustomer_api.get_bu_place_from_page")
    def test_get_center_code_without_login_service(self, mock_page, mock_network):
        self._center_code_config(ATOMY_LOGIN_URL="")
        mock_network.return_value = "A000"
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order/subcustomer/center_code", json={"subcustomer": "A000, name, pass"}
            )
        )
        self.assertEqual(res.get_json(), {"result": "success", "center_code": "A000"})
        mock_page.assert_not_called()

    @patch("app.orders.routes.subcustomer_api.get_bu_place_from_network")
    @patch("app.orders.routes.subcustomer_api.get_bu_place_from_page")
    def test_get_center_code_error(self, mock_page, mock_network):
        self._center_code_config()
        mock_page.side_effect = Exception("Page failed")
        mock_network.side_effect = Exception("No such node")
        res = self.try_user_operation(
            lambda: self.client.post(
                "/api/v1/order/subcustomer/center_code", json={"subcustomer": "A000, name, pass"}
            )
        )
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.get_json()['result'], "error") #type: ignore
