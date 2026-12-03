from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestPosBillsCents(TransactionCase):
    def test_one_and_two_cent_coins_are_available_in_cash_counting(self):
        values = self.env["pos.bill"].search([]).mapped("value")
        self.assertIn(0.01, values)
        self.assertIn(0.02, values)

    def test_new_coins_are_loaded_in_every_pos(self):
        """Sin TPV asignado se cargan en todos los TPV (dominio de carga del TPV)."""
        config = self.env["pos.config"].create({"name": "TPV monedas"})
        domain = self.env["pos.bill"]._load_pos_data_domain({}, config)
        loaded = self.env["pos.bill"].search(domain).mapped("value")
        self.assertIn(0.01, loaded)
        self.assertIn(0.02, loaded)
