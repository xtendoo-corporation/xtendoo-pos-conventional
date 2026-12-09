# Copyright 2024 Xtendoo
# License OPL-1
from odoo.exceptions import UserError
from odoo.tests.common import tagged

from .common import PosConventionalTestCommon


@tagged("pos_conventional_core", "-standard", "post_install", "-at_install")
class TestPosOrderCatalog(PosConventionalTestCommon):
    """Catálogo de productos en las líneas del pedido (como en ventas)."""

    def setUp(self):
        super().setUp()
        self.session = self._open_session()
        self.order = self._make_draft_order(self.session, partner=self.partner)

    def test_01_action_add_from_catalog(self):
        action = self.order.action_add_from_catalog()
        self.assertEqual(action["res_model"], "product.product")
        self.assertEqual(action["context"]["product_catalog_order_model"], "pos.order")
        self.assertEqual(action["context"]["product_catalog_order_id"], self.order.id)
        self.assertEqual(action["context"]["child_field"], "lines")

    def test_02_line_button_opens_catalog(self):
        action = (
            self.env["pos.order.line"]
            .with_context(order_id=self.order.id)
            .action_add_from_catalog()
        )
        self.assertEqual(action["context"]["product_catalog_order_id"], self.order.id)

    def test_03_catalog_domain_only_pos_products(self):
        hidden = self.product.copy({"name": "No TPV", "available_in_pos": False})
        domain = self.order._get_product_catalog_domain()
        products = self.env["product.product"].search(domain)
        self.assertIn(self.product, products)
        self.assertNotIn(hidden, products)

    def test_04_add_update_and_remove_product(self):
        price = self.order._update_order_line_info(self.product.id, 2)
        line = self.order.lines
        self.assertEqual(len(line), 1)
        self.assertEqual(line.qty, 2)
        self.assertEqual(price, 100.0)
        self.assertAlmostEqual(self.order.amount_total, 242.0)

        self.order._update_order_line_info(self.product.id, 5)
        self.assertEqual(len(self.order.lines), 1)
        self.assertEqual(self.order.lines.qty, 5)
        self.assertAlmostEqual(self.order.amount_total, 605.0)

        self.order._update_order_line_info(self.product.id, 0)
        self.assertFalse(self.order.lines)
        self.assertAlmostEqual(self.order.amount_total, 0.0)

    def test_05_quantity_zero_without_line_is_noop(self):
        self.order._update_order_line_info(self.product.id, 0)
        self.assertFalse(self.order.lines)

    def test_06_order_line_info(self):
        self._add_line(self.order, self.product, qty=3)
        info = self.order._get_product_catalog_order_line_info(
            [self.product.id, self.product_barcode.id]
        )
        self.assertEqual(info[self.product.id]["quantity"], 3)
        self.assertFalse(info[self.product.id]["readOnly"])
        self.assertEqual(info[self.product_barcode.id]["quantity"], 0)
        self.assertEqual(info[self.product_barcode.id]["price"], 25.0)

    def test_07_duplicated_lines_are_readonly(self):
        self._add_line(self.order, self.product, qty=1)
        self._add_line(self.order, self.product, qty=2)
        info = self.order._get_product_catalog_order_line_info([self.product.id])
        self.assertEqual(info[self.product.id]["quantity"], 3)
        self.assertTrue(info[self.product.id]["readOnly"])

    def test_08_non_draft_order_is_readonly(self):
        self._add_line(self.order, self.product)
        self.order.state = "cancel"
        info = self.order._get_product_catalog_order_line_info([self.product.id])
        self.assertTrue(info[self.product.id]["readOnly"])
        with self.assertRaises(UserError):
            self.order._update_order_line_info(self.product.id, 4)
