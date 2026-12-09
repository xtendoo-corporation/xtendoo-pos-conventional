/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";
import { patch } from "@web/core/utils/patch";
import { ProductCatalogKanbanController } from "@product/product_catalog/kanban_controller";

patch(ProductCatalogKanbanController.prototype, {
    /**
     * En el catálogo de un pedido del TPV el botón de retorno no debe hablar
     * de «presupuesto».
     */
    _defineButtonContent() {
        super._defineButtonContent(...arguments);
        if (this.orderResModel === "pos.order") {
            this.buttonString = _t("Back to Order");
        }
    },
});
