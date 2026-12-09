import logging
from collections import defaultdict

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.fields import Domain
from odoo.tools.translate import _

_logger = logging.getLogger(__name__)


class PosOrder(models.Model):
    _inherit = ["pos.order", "product.catalog.mixin"]

    payment_method_ribbon = fields.Char(
        string="Payment Method Ribbon",
        compute="_compute_payment_method_ribbon",
        store=False,
    )

    has_order_lines = fields.Boolean(
        string="Has Order Lines",
        compute="_compute_has_order_lines",
        store=False,
    )

    amount_untaxed = fields.Monetary(
        string="Untaxed Amount",
        compute="_compute_amount_untaxed",
        store=False,
        help="Subtotal excluding taxes, computed from order lines.",
    )

    allow_draft_orders = fields.Boolean(
        related="config_id.allow_draft_orders",
        string="Permitir ventas en borrador",
        readonly=True,
    )

    @api.depends("lines")
    def _compute_has_order_lines(self):
        for order in self:
            order.has_order_lines = bool(order.lines)

    @api.depends("lines.price_subtotal")
    def _compute_amount_untaxed(self):
        for order in self:
            refund_factor = -1 if order.is_refund else 1
            order.amount_untaxed = refund_factor * sum(line.price_subtotal for line in order.lines)

    def _get_amounts_from_lines(self):
        """Devuelve impuestos y total calculados a partir de las líneas actuales.

        Usa el mismo cálculo global que la factura y el TPV estándar
        (``_get_tax_totals_summary``) para que el total del pedido coincida con
        el de la factura. Si alguna línea lleva un descuento fijo adicional
        (``discount_line``), que el cálculo estándar no contempla, se mantiene
        la suma de los importes de línea.
        """
        self.ensure_one()
        refund_factor = -1 if self.is_refund else 1
        currency = self.currency_id or self.env.company.currency_id
        lines = self.lines
        has_extra_discount = "discount_line" in lines._fields and any(
            lines.mapped("discount_line")
        )
        if lines and currency and not has_extra_discount:
            try:
                account_tax = self.env["account.tax"]
                base_lines = lines._prepare_tax_base_line_values()
                account_tax._add_tax_details_in_base_lines(base_lines, self.company_id)
                account_tax._round_base_lines_tax_details(base_lines, self.company_id)
                tax_totals = account_tax._get_tax_totals_summary(
                    base_lines=base_lines,
                    currency=currency,
                    company=self.company_id,
                    cash_rounding=None,
                )
                # _prepare_tax_base_line_values invierte las cantidades cuando el
                # pedido es devolución o su total almacenado ya es negativo; el
                # factor debe seguir el mismo criterio (como en el estándar) para
                # que una cantidad negativa no cambie de signo en cada recálculo.
                global_factor = -1 if (self.is_refund or self.amount_total < 0.0) else 1
                return (
                    currency.round(global_factor * tax_totals["tax_amount_currency"]),
                    currency.round(global_factor * tax_totals["total_amount_currency"]),
                )
            except UserError:
                _logger.warning(
                    "No se pudo calcular el total global del pedido %s; "
                    "se usa la suma de las líneas.",
                    self.id,
                )
        tax_total = refund_factor * sum(
            line.price_subtotal_incl - line.price_subtotal for line in lines
        )
        amount_total = refund_factor * sum(line.price_subtotal_incl for line in lines)
        if currency:
            tax_total = currency.round(tax_total)
            amount_total = currency.round(amount_total)
        return tax_total, amount_total

    @api.onchange("lines")
    def _onchange_lines_recompute_totals(self):
        """
        Recalcula amount_total y amount_tax en tiempo real en la vista de formulario.

        En Odoo 19 OWL los campos readonly=True del registro padre no se incluyen
        en el payload de guardado salvo que la vista declare force_save="1".
        Este onchange calcula los valores; force_save garantiza su persistencia.
        """
        for order in self:
            order.amount_tax, order.amount_total = order._get_amounts_from_lines()


    @api.depends("payment_ids", "state")
    def _compute_payment_method_ribbon(self):
        for order in self:
            if order.state not in ("paid", "done"):
                order.payment_method_ribbon = False
                continue
            methods = order.payment_ids.filtered(lambda p: p.amount > 0).mapped("payment_method_id")
            if not methods:
                order.payment_method_ribbon = False
            elif len(methods) > 1:
                order.payment_method_ribbon = "MULTIPLE PAYMENT"
            else:
                order.payment_method_ribbon = methods[0].name.upper()

    @api.constrains("partner_id", "pricelist_id", "lines")
    def _check_order_completeness(self):
        """
        Impide guardar pedidos POS del modo backend incompletos.

        Se exige que todo pedido en borrador de una configuración no táctil
        (backend) tenga:
          - Un cliente asignado
          - Una tarifa de precios
          - Al menos una línea de producto

        El contexto 'skip_completeness_check' permite omitir esta validación
        en operaciones programáticas (migraciones, tests, imports).
        """
        if self.env.context.get("skip_completeness_check"):
            return
        for order in self:
            if order.state != "draft":
                continue
            if not getattr(order.config_id, "pos_non_touch", False):
                continue
            if not order.partner_id:
                raise ValidationError(
                    _("El pedido «%s» debe tener un cliente asignado.", order.name or "")
                )
            if not order.pricelist_id:
                raise ValidationError(
                    _("El pedido «%s» debe tener una tarifa de precios.", order.name or "")
                )
            if not order.lines:
                if order.config_id.allow_orders_without_lines:
                    continue
                raise ValidationError(
                    _("El pedido «%s» debe tener al menos una línea de producto.", order.name or "")
                )

    def unlink(self):
        """
        Sobrescribe unlink usando sudo() para evitar MissingError en entornos
        multi-compañía cuando el contexto de compañía del usuario no coincide
        con el company_id del pedido (regla estándar [company_id in company_ids]).

        La validación de estado (solo draft/cancel son eliminables) se realiza
        sobre el registro accedido con sudo() antes de proceder al borrado.
        """
        sudo_self = self.sudo()
        for order in sudo_self:
            if order.state not in ("draft", "cancel"):
                raise UserError(
                    _(
                        "Para eliminar un pedido debe estar en estado borrador o cancelado. "
                        "El pedido '%(name)s' está en estado '%(state)s'.",
                        name=order.name or str(order.id),
                        state=order.state,
                    )
                )
        return super(PosOrder, sudo_self).unlink()

    def action_cancel_and_delete_order(self):
        """Cancela el pedido usando la misma acción del menú y permite eliminarlo después."""
        self.ensure_one()
        order_name = self.name or "/"
        order = self.with_context(skip_completeness_check=True)

        if order.state != "draft":
            raise UserError(
                _(
                    "Solo se pueden cancelar y eliminar pedidos en borrador. "
                    "El pedido '%(name)s' está en estado '%(state)s'.",
                    name=order_name,
                    state=order.state,
                )
            )

        self.env.ref("point_of_sale.pos_order_set_cancel").with_context(
            active_model="pos.order",
            active_id=self.id,
            active_ids=self.ids,
            skip_completeness_check=True,
        ).run()

        return {"type": "ir.actions.client", "tag": "reload"}

    def action_delete_cancelled_order_from_form(self):
        """Elimina desde formulario un pedido ya cancelado y vuelve a la lista de la caja."""
        self.ensure_one()
        session = self.session_id
        config = self.config_id
        self.with_context(skip_completeness_check=True).action_delete_cancelled_order(self.id)

        action = config._redirect_to_pos_orders(session)
        action["target"] = "main"
        action["view_mode"] = "list,form"
        action["views"] = [[False, "list"], [False, "form"]]
        return action

    @api.model
    def action_delete_cancelled_order(self, order_id):
        """Elimina definitivamente un pedido cancelado (o borrador)."""
        if not order_id:
            return True
        try:
            order_id = int(order_id)
        except (TypeError, ValueError):
            return True

        order = self.browse(order_id).exists().with_context(skip_completeness_check=True)
        if not order:
            return True
        if order.state == "draft":
            order.action_pos_order_cancel()
        if order.state != "cancel":
            raise UserError(
                _(
                    "Solo se pueden eliminar pedidos cancelados. "
                    "El pedido '%(name)s' está en estado '%(state)s'.",
                    name=order.name or "/",
                    state=order.state,
                )
            )
        order.unlink()
        return True


    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        if "company_id" not in res or not res.get("company_id"):
            res["company_id"] = self.env.company.id
        if "amount_return" not in res:
            res["amount_return"] = 0.0
        if "amount_paid" not in res:
            res["amount_paid"] = 0.0

        session_id = self.env.context.get("default_session_id") or self.env.context.get("session_id")
        if session_id:
            session = self.env["pos.session"].browse(session_id).exists()
            if session:
                res["session_id"] = session.id
                if "pricelist_id" not in res:
                    res["pricelist_id"] = session.config_id.pricelist_id.id
                if "currency_id" not in res:
                    res["currency_id"] = session.currency_id.id
                if "partner_id" in fields_list and not res.get("partner_id"):
                    if session.config_id.default_partner_id:
                        res["partner_id"] = session.config_id.default_partner_id.id

        if not res.get("session_id"):
             active_session = self.env["pos.session"].search([
                 ("state", "=", "opened"),
                 ("config_id.pos_non_touch", "=", True)
             ], limit=1, order="id desc")
             if active_session:
                 res["session_id"] = active_session.id
        return res

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get("session_id"):
                session = self.env["pos.session"].search([
                    ("user_id", "=", self.env.user.id),
                    ("state", "=", "opened"),
                    ("config_id.pos_non_touch", "=", True),
                ], limit=1, order="id desc")
                if not session:
                    session = self.env["pos.session"].search([
                        ("state", "=", "opened"),
                        ("config_id.pos_non_touch", "=", True),
                    ], limit=1, order="id desc")
                if session:
                    vals["session_id"] = session.id
                    if not vals.get("pricelist_id"):
                        vals["pricelist_id"] = session.config_id.pricelist_id.id
                    if not vals.get("currency_id"):
                        vals["currency_id"] = session.currency_id.id
            if "amount_paid" not in vals:
                vals["amount_paid"] = 0.0
            # Avoid NOT NULL violation on amount fields
            for _f in ("amount_tax", "amount_total", "amount_return"):
                if _f not in vals:
                    vals[_f] = 0.0
        return super().create(vals_list)


    def _prepare_order_line_vals(self, product, qty=1.0):
        """
        Prepara los valores para crear/actualizar una línea de pedido POS.

        Aplica la tarifa activa del pedido para determinar el precio unitario y
        el descuento. Los subtotales se calculan siempre sobre el precio efectivo
        (precio de tarifa), no sobre el precio de lista, para que los totales
        del pedido sean correctos.
        """
        self.ensure_one()

        # Precio de lista (precio público para mostrar al cliente)
        public_price = product.lst_price
        pricelist = self.pricelist_id or self.config_id.pricelist_id
        discount = 0.0

        if pricelist:
            pricelist_price = pricelist._get_product_price(
                product, qty, partner=self.partner_id, uom=product.uom_id
            )
            if public_price > pricelist_price and public_price > 0:
                # Mostrar precio de lista con descuento explícito
                discount = (public_price - pricelist_price) / public_price * 100
                price_unit = public_price
            else:
                price_unit = pricelist_price
        else:
            price_unit = public_price

        # Impuestos aplicables al producto
        product_taxes = product.taxes_id.filtered(
            lambda t: t.company_id == self.company_id
        )

        # Aplicar posición fiscal si está definida
        taxes_after_fp = product_taxes
        if self.fiscal_position_id:
            taxes_after_fp = self.fiscal_position_id.map_tax(product_taxes)

        # Precio efectivo neto = precio unitario menos descuento
        # Los subtotales siempre se calculan sobre el precio real que paga el cliente
        effective_price = price_unit * (1.0 - discount / 100.0)
        price_subtotal = effective_price * qty
        price_subtotal_incl = effective_price * qty

        if taxes_after_fp:
            tax_results = taxes_after_fp.compute_all(
                effective_price,
                currency=self.currency_id,
                quantity=qty,
                product=product,
                partner=self.partner_id,
            )
            price_subtotal = tax_results["total_excluded"]
            price_subtotal_incl = tax_results["total_included"]

        return {
            "order_id": self.id,
            "product_id": product.id,
            "full_product_name": product.display_name,
            "qty": qty,
            "price_unit": price_unit,
            "discount": discount,
            "price_subtotal": price_subtotal,
            "price_subtotal_incl": price_subtotal_incl,
            "tax_ids": [(6, 0, product_taxes.ids)],
        }

    @api.onchange("partner_id")
    def _onchange_partner_id_update_pricelist(self):
        """
        Actualiza la tarifa de precios al cambiar el cliente y recalcula líneas.

        Cuando se selecciona un cliente con tarifa asignada distinta a la activa,
        la tarifa del pedido se actualiza automáticamente y los precios de todas
        las líneas se recalculan. Si el cliente no tiene tarifa o no hay cliente,
        se restaura la tarifa por defecto de la sesión.

        Este comportamiento es equivalente al de un pedido de ventas convencional.

        Nota: se fuerza siempre el seteo de pricelist_id y el recálculo de líneas
        porque el handler nativo _onchange_partner_id (pos.order) puede haber
        modificado ya pricelist_id antes de que este método se ejecute, lo que
        hacía que la comparación `new_pricelist == order.pricelist_id` saltara el
        recálculo aunque los precios no se hubieran actualizado.

        La tarifa del cliente solo se aplica si está entre las tarifas
        disponibles de la caja (pos.config.available_pricelist_ids), igual que
        hace el POS táctil estándar (updatePricelistAndFiscalPosition en
        pos_order.js). Si no lo está -por ejemplo un cliente "Contado"
        compartido entre varias cajas cuya tarifa por defecto de compañía no
        está habilitada en esta caja concreta- se usa la tarifa por defecto de
        la caja en lugar de la del cliente.
        """
        for order in self:
            if order.state != "draft":
                continue

            config = order.config_id or order.session_id.config_id

            # Tarifa de respaldo: la que está configurada en la sesión/config
            config_pricelist = config.pricelist_id

            if order.partner_id and config:
                partner_pricelist = order.partner_id.property_product_pricelist
                available_pricelists = config._get_available_pricelists()
                if partner_pricelist and partner_pricelist in available_pricelists:
                    new_pricelist = partner_pricelist
                else:
                    new_pricelist = config_pricelist
            else:
                # Sin cliente → tarifa por defecto de la sesión
                new_pricelist = config_pricelist

            if not new_pricelist:
                continue

            # Setear siempre para cubrir el caso "sin cliente" que el handler
            # nativo no gestiona, y garantizar la consistencia de pricelist_id.
            order.pricelist_id = new_pricelist

            # Recalcular siempre las líneas: el handler nativo puede haber ya
            # actualizado pricelist_id, por lo que comparar con order.pricelist_id
            # no es fiable para detectar si el recálculo es necesario.
            if order.lines and order._is_pricelist_recompute_allowed():
                order._recompute_lines_with_pricelist()

    @api.onchange("pricelist_id")
    def _onchange_pricelist_id_recompute_lines(self):
        """Recalcula las líneas en el formulario en cuanto cambia la tarifa."""
        for order in self:
            if order.lines and order._is_pricelist_recompute_allowed():
                order._recompute_lines_with_pricelist()

    def write(self, vals):
        """
        Recalcula las líneas cuando la tarifa cambia por código.

        Si la escritura incluye ``lines`` no se recalcula: el llamante ya envía
        las líneas que quiere guardar (por ejemplo, el formulario, que las ha
        recalculado en el onchange y puede llevar precios editados después).
        """
        if "pricelist_id" not in vals or "lines" in vals:
            return super().write(vals)
        previous_pricelists = {order.id: order.pricelist_id for order in self}
        result = super().write(vals)
        for order in self:
            if (
                order.pricelist_id != previous_pricelists[order.id]
                and order.lines
                and order._is_pricelist_recompute_allowed()
            ):
                order._recompute_lines_with_pricelist()
        return result

    def _is_pricelist_recompute_allowed(self):
        """
        Indica si un cambio de tarifa debe recalcular las líneas del pedido.

        Solo se recalculan pedidos en borrador del TPV convencional. Las
        devoluciones conservan el precio del pedido original.
        """
        self.ensure_one()
        config = self.config_id or self.session_id.config_id
        return (
            self.state == "draft"
            and not self.is_refund
            and bool(getattr(config, "pos_non_touch", False))
        )

    def _recompute_lines_with_pricelist(self):
        """
        Recalcula price_unit, discount y subtotales de las líneas del pedido
        aplicando la tarifa activa (self.pricelist_id).

        Este método puede llamarse tanto desde un @api.onchange (registros virtuales)
        como sobre registros guardados. Precio y descuento salen de
        _prepare_order_line_vals; los subtotales, del cálculo estándar de la
        línea (_compute_amount_line_all), que respeta sus impuestos, la posición
        fiscal y las extensiones de otros módulos.

        Las líneas que no dependen de la tarifa (ver
        pos.order.line._is_pricelist_recomputable) no se modifican.
        """
        self.ensure_one()
        if not self.pricelist_id or not self.lines:
            return
        order_for_batch_update = self.with_context(
            skip_parent_order_totals_recompute=True
        )
        for line in order_for_batch_update.lines:
            if not line._is_pricelist_recomputable():
                continue
            new_vals = order_for_batch_update._prepare_order_line_vals(
                line.product_id, line.qty or 1.0
            )
            price_vals = {
                "price_unit": new_vals["price_unit"],
                "discount": new_vals["discount"],
            }
            if isinstance(line.id, int):
                line.write(price_vals)
                line.write(line._compute_amount_line_all())
            else:
                line.update(price_vals)
                line.update(line._compute_amount_line_all())
        # Recalcular totales del pedido tras actualizar todas las líneas
        self._onchange_lines_recompute_totals()

    def action_validate_and_invoice(self):
        """
        Full logic to validate and invoice a POS order from the backend.
        """
        self.ensure_one()
        if self.state not in ("draft",):
            return False

        # 1. Assign default partner if missing (mirrors check() behavior)
        if not self.partner_id:
            fallback_partner = (
                getattr(self.config_id, "default_partner_id", False)
                or self.company_id.partner_id
            )
            if fallback_partner:
                # skip_completeness_check: evita que la constrainta de completitud
                # bloquee el write de partner_id cuando la tarifa aún no está asignada.
                self.with_context(skip_completeness_check=True).write(
                    {"partner_id": fallback_partner.id}
                )

        # 2. Mark for invoicing
        vals = {"to_invoice": True}
        if "is_l10n_es_simplified_invoice" in self._fields:
            vals["is_l10n_es_simplified_invoice"] = True
        self.with_context(skip_completeness_check=True).write(vals)

        # 3. Validate order (transitions to 'paid' state)
        self.action_pos_order_paid()

        # 4. Generate invoice only when a customer is set
        #    (action_pos_order_paid only sets state='paid',
        #    it does NOT create the account.move; we must call this explicitly)
        if not self.account_move and self.config_id.invoice_journal_id and self.partner_id:
            self._generate_pos_order_invoice()

        # 5. Return action based on configuration (redirect or print)
        return self._get_post_validation_action()

    def _get_post_validation_action(self):
        """
        Returns the client action to execute after a POS order has been validated.
        """
        self.ensure_one()
        previous_sale_params = self._get_previous_sale_banner_params()

        # Base action: New Order
        next_action = {
            "type": "ir.actions.client",
            "tag": "pos_conventional_new_order",
            "params": {
                "config_id": self.config_id.id,
                "default_session_id": self.session_id.id,
                **previous_sale_params,
            },
        }

        if previous_sale_params["previous_sale_change"] > 0.005:
            next_action["params"]["cash_change"] = previous_sale_params["previous_sale_change"]
            next_action["params"]["cash_change_currency"] = previous_sale_params["previous_sale_currency"]

        # If force employee login after order is enabled, propagate the flag
        if getattr(self.config_id, "pos_force_employee_login_after_order", False):
            next_action["params"]["force_login_after_order"] = True

        # Print receipt if iface_print_auto is enabled in the POS config
        # ("Automatic Receipt Printing"). This controls both ticket and invoice printing.
        if self.config_id.iface_print_auto:
            return {
                "type": "ir.actions.client",
                "tag": "pos_conventional_print_receipt_client",
                "params": {
                    "order_id": self.id,
                    "move_id": self.account_move.id if self.account_move else False,
                    "print_without_preview": self.config_id.pos_print_receipt_without_preview,
                    "next_action": next_action,
                },
            }

        return next_action

    @api.model
    def get_order_receipt_data(self, order_id):
        """
        Returns the data required to print a receipt from JS.
        Format compatible with what the frontend expects (MockOrder/MockOrderLine).

        Sub-modules that extend this method (e.g. pos_conventional_receipt_custom)
        are called via super() and may return additional fields to be merged.
        Since pos_conventional_core loads AFTER sub-modules (as the aggregator),
        core is higher in the MRO and must call super() to invoke sub-module extensions.
        """
        order = self.browse(order_id)
        if not order.exists():
            return {}

        company = order.company_id
        currency = order.currency_id
        session = order.session_id
        config = session.config_id if session else self.env["pos.config"].browse()
        partner = order.partner_id

        result = {
            "name": order.name,
            "pos_reference": order.pos_reference,
            "ticket_code": order.ticket_code,
            "access_token": order.access_token,
            "date_order": order.date_order.strftime("%Y-%m-%d %H:%M:%S") if order.date_order else "",
            "amount_total": order.amount_total,
            "amount_paid": order.amount_paid,
            "amount_return": order.amount_return,
            "amount_tax": order.amount_tax,
            # Top-level shortcuts expected by tests and frontend
            "company_name": company.name,
            "company_vat": company.vat or "",
            "currency_symbol": currency.symbol,
            "receipt_header": config.receipt_header or "",
            "receipt_footer": config.receipt_footer or "",
            # List format compatible with MockOrder ([id, symbol, position, decimals])
            "currency_id": [
                currency.id,
                currency.symbol,
                currency.position,
                currency.decimal_places,
            ],
            "company": {
                "id": company.id,
                "name": company.name,
                "vat": company.vat or "",
                "logo": bool(company.logo),
                "country_id": {
                    "vat_label": company.country_id.vat_label or "VAT",
                } if company.country_id else {"vat_label": "VAT"},
            },
            # Cashier: [id, name] so that MockOrder.getCashierName() works
            "user_id": [order.user_id.id, order.user_id.name] if order.user_id else False,
            # Customer for MockOrder.partner_id
            "partner": {
                "id": partner.id,
                "name": partner.name,
                "address": partner.contact_address or "",
                "vat": partner.vat or "",
                "email": partner.email or "",
                "phone": partner.phone or "",
            } if partner else False,
            # Payments: list compatible with MockOrder.payment_ids
            "payment_ids": [{
                "amount": p.amount,
                "payment_method_id": [p.payment_method_id.id, p.payment_method_id.name],
            } for p in order.payment_ids],
            "lines": [{
                "id": line.id,
                "product_id": [
                    line.product_id.id,
                    line.full_product_name or line.product_id.display_name,
                ],
                "qty": line.qty,
                "price_unit": line.price_unit,
                "price_subtotal": line.price_subtotal,
                "price_subtotal_incl": line.price_subtotal_incl,
                "discount": line.discount,
                "customer_note": line.note or "",
                "tax_ids": [t.name for t in line.tax_ids_after_fiscal_position],
            } for line in order.lines],
        }

        # Allow sub-modules loaded before core (receipt_custom, etc.) to enrich
        # the result via the super() chain. Since core is higher in MRO, calling
        # super() here invokes those sub-module extensions.
        parent = super()
        if hasattr(parent, "get_order_receipt_data"):
            enrichments = parent.get_order_receipt_data(order_id)
            if isinstance(enrichments, dict):
                for key, val in enrichments.items():
                    if key == "company" and isinstance(val, dict):
                        result.setdefault("company", {}).update(val)
                    elif val is not False:
                        result[key] = val

        return result


    def action_print_factura_simplificada(self):
        """Base stub for simplified invoice printing. Overridden by modules that
        provide the actual print driver (e.g. pos_conventional_qztray)."""
        return False


    # === CATÁLOGO DE PRODUCTOS === #
    # Reutiliza el catálogo estándar (product.catalog.mixin) igual que ventas.

    def _get_action_add_from_catalog_extra_context(self):
        return {
            **super()._get_action_add_from_catalog_extra_context(),
            "product_catalog_currency_id": self.currency_id.id,
            "product_catalog_digits": self.lines._fields["price_unit"].get_digits(self.env),
            "child_field": "lines",
        }

    def _get_product_catalog_domain(self):
        return (
            super()._get_product_catalog_domain()
            & Domain("sale_ok", "=", True)
            & Domain("available_in_pos", "=", True)
        )

    def _is_readonly(self):
        self.ensure_one()
        return self.state != "draft"

    def _default_order_line_values(self, child_field=False):
        default_data = super()._default_order_line_values(child_field)
        new_default_data = self.env["pos.order.line"]._get_product_catalog_lines_data()
        return {**default_data, **new_default_data}

    def _get_catalog_unit_price(self, product, quantity=1.0):
        """Precio mostrado en el catálogo: el que pagaría el cliente (tarifa aplicada)."""
        self.ensure_one()
        vals = self._prepare_order_line_vals(product, quantity)
        return vals["price_unit"] * (1.0 - vals["discount"] / 100.0)

    def _get_product_catalog_order_data(self, products, **kwargs):
        res = super()._get_product_catalog_order_data(products, **kwargs)
        for product in products:
            res[product.id]["price"] = self._get_catalog_unit_price(product)
        return res

    def _get_product_catalog_record_lines(self, product_ids, **kwargs):
        grouped_lines = defaultdict(lambda: self.env["pos.order.line"])
        for line in self.lines:
            if line.product_id.id in product_ids:
                grouped_lines[line.product_id] |= line
        return grouped_lines

    def _update_order_line_info(self, product_id, quantity, **kwargs):
        """Crea, actualiza o elimina la línea del producto desde el catálogo.

        :return: precio unitario del producto para mostrarlo en el catálogo.
        """
        self.ensure_one()
        if self.state != "draft":
            raise UserError(_("Solo se pueden modificar las líneas de pedidos en borrador."))
        product = self.env["product.product"].browse(product_id)
        # El catálogo puede vaciar el pedido: la validación de completitud se
        # mantiene al guardar el formulario.
        order = self.with_context(skip_completeness_check=True)
        line = order.lines.filtered(lambda l: l.product_id.id == product_id)[:1]
        if line:
            if quantity > 0:
                line.write({"qty": quantity})
                line.write(line._compute_amount_line_all())
            else:
                line.unlink()
        elif quantity > 0:
            vals = order._prepare_order_line_vals(product, quantity)
            self.env["pos.order.line"].with_context(skip_completeness_check=True).create(vals)
        order._compute_prices()
        return order._get_catalog_unit_price(product)
