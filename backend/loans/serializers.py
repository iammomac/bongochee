from decimal import Decimal

from django.db import transaction
from rest_framework import serializers

from loans.models import LoanPayment, LoanSale, LoanSaleItem
from notifications.services import notify_permission_holders
from rbac.permissions import user_has_permission
from sales.serializers import imei_in_use
from stock.models import LOW_STOCK_THRESHOLD
from stock.services import lock_stock_items, return_units_to_stock, take_one_from_stock


class LoanSaleItemSerializer(serializers.ModelSerializer):
    # Writable, same reasoning as SaleItemSerializer.id -- an edit payload needs to
    # say which existing line it's touching.
    id = serializers.UUIDField(required=False)
    imei = serializers.CharField(max_length=32, required=False, allow_null=True, allow_blank=True)
    model_name = serializers.CharField(source="stock_item.model.name", read_only=True)
    category_name = serializers.CharField(source="stock_item.category.name", read_only=True)

    class Meta:
        model = LoanSaleItem
        fields = ("id", "stock_item", "model_name", "category_name", "imei", "selling_price", "discount")

    def validate_imei(self, value):
        return value or None


class LoanPaymentSerializer(serializers.ModelSerializer):
    recorded_by_name = serializers.SerializerMethodField()

    class Meta:
        model = LoanPayment
        fields = (
            "id", "amount", "payment_method", "paid_date", "notes",
            "recorded_by", "recorded_by_name", "created_at",
        )
        read_only_fields = ("id", "recorded_by", "recorded_by_name", "created_at")

    def get_recorded_by_name(self, obj):
        return obj.recorded_by.get_full_name() or obj.recorded_by.username

    def validate_amount(self, value):
        if value <= 0:
            raise serializers.ValidationError("Payment amount must be greater than zero.")
        return value


class LoanSaleSerializer(serializers.ModelSerializer):
    items = LoanSaleItemSerializer(many=True, required=False)
    payments = LoanPaymentSerializer(many=True, read_only=True)
    sold_by_name = serializers.SerializerMethodField()
    total_owed = serializers.SerializerMethodField()
    total_paid = serializers.SerializerMethodField()
    balance = serializers.SerializerMethodField()
    loan_status = serializers.SerializerMethodField()
    revenue = serializers.SerializerMethodField()
    cost = serializers.SerializerMethodField()
    expected_profit = serializers.SerializerMethodField()
    realized_profit = serializers.SerializerMethodField()

    # Cost and profit are business-sensitive; hidden unless the viewer has view_profit,
    # the same rule the reports use. No request in the context (e.g. a bare
    # serializer built by other code) fails closed.
    PROFIT_FIELDS = ("cost", "expected_profit", "realized_profit")

    class Meta:
        model = LoanSale
        fields = (
            "id",
            "invoice_number",
            "business_name",
            "contact_person",
            "contact_phone",
            "notes",
            "items",
            "payments",
            "sold_by",
            "sold_by_name",
            "total_owed",
            "total_paid",
            "balance",
            "loan_status",
            "revenue",
            "cost",
            "expected_profit",
            "realized_profit",
            "created_at",
        )
        read_only_fields = ("id", "sold_by", "sold_by_name", "created_at")

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if not (request and user_has_permission(request.user, "view_profit")):
            for field in self.PROFIT_FIELDS:
                data.pop(field, None)
        return data

    def get_sold_by_name(self, obj):
        return obj.sold_by.get_full_name() or obj.sold_by.username

    # obj.items/.payments are prefetched on the viewset's queryset, so .all() here
    # reuses that cache instead of hitting the DB again per field.
    def _totals(self, obj):
        owed = sum((item.selling_price - item.discount for item in obj.items.all()), Decimal("0"))
        paid = sum((payment.amount for payment in obj.payments.all()), Decimal("0"))
        return owed, paid

    def get_total_owed(self, obj):
        owed, _paid = self._totals(obj)
        return owed

    def get_total_paid(self, obj):
        _owed, paid = self._totals(obj)
        return paid

    def get_balance(self, obj):
        owed, paid = self._totals(obj)
        return owed - paid

    # Revenue is the sale's net value (price minus discount) -- what the business
    # will have brought in once fully paid; profit is that less what the phones cost.
    def get_revenue(self, obj):
        return sum((item.selling_price - item.discount for item in obj.items.all()), Decimal("0"))

    def get_cost(self, obj):
        return sum((item.stock_item.buying_price for item in obj.items.all()), Decimal("0"))

    def get_expected_profit(self, obj):
        return self.get_revenue(obj) - self.get_cost(obj)

    # Same figure as expected_profit -- at the single-loan level there's nothing left
    # to "expect" once the balance is actually cleared -- but only present once the
    # loan has finished paying, so the frontend can tell a forecast from real money
    # without re-deriving it from loan_status itself.
    def get_realized_profit(self, obj):
        if self.get_loan_status(obj) != "paid":
            return None
        return self.get_expected_profit(obj)

    def get_loan_status(self, obj):
        owed, paid = self._totals(obj)
        if owed > 0 and paid >= owed:
            return "paid"
        if paid > 0:
            return "partial"
        return "open"

    # All or nothing, like a regular sale: a failure on any phone rolls back the whole loan.
    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop("items", [])
        # A phone can only ever belong to one sale -- checked against both the
        # regular and loan sale tables so the same IMEI can't be recorded twice
        # across either sale type.
        seen_imeis = set()
        for item_data in items_data:
            imei = item_data.get("imei")
            if imei:
                if imei in seen_imeis or imei_in_use(imei):
                    raise serializers.ValidationError({"detail": f"IMEI {imei} is already recorded against another sale"})
                seen_imeis.add(imei)

        stock = lock_stock_items(item_data["stock_item"].id for item_data in items_data)
        loan_sale = LoanSale.objects.create(**validated_data, sold_by=self.context["request"].user)
        for item_data in items_data:
            stock_item = stock[item_data["stock_item"].id]
            if stock_item.quantity_remaining < 1:
                raise serializers.ValidationError({"detail": f"{stock_item} is out of stock"})
            previous_remaining, new_remaining = take_one_from_stock(
                stock_item, "loan_sale", user=loan_sale.sold_by, reference=loan_sale.invoice_number
            )
            LoanSaleItem.objects.create(loan_sale=loan_sale, **item_data)

            if previous_remaining > 0 and new_remaining == 0:
                notify_permission_holders(
                    "add_stock",
                    "out_of_stock",
                    title=f"{stock_item} is out of stock",
                    message=f"{stock_item} sold out after this loan sale.",
                    link="/stock",
                )
            elif previous_remaining > LOW_STOCK_THRESHOLD >= new_remaining:
                notify_permission_holders(
                    "add_stock",
                    "low_stock",
                    title=f"{stock_item} is low on stock",
                    message=f"Only {new_remaining} left.",
                    link="/stock",
                )
        return loan_sale

    # All or nothing, like create() -- a failure partway through (an added phone out of
    # stock, say) rolls back every removal and addition already applied in this call.
    @transaction.atomic
    def update(self, instance, validated_data):
        # Business/contact/notes are freely editable. Items can be freely repriced,
        # added, or removed -- but only before any payment exists. Once a business has
        # paid against a total, changing what's owed (by any route) would desync the
        # balance, so from that point on the whole item list is locked, matching the
        # delete-the-loan guard.
        items_data = validated_data.pop("items", None)
        if items_data is not None and instance.payments.exists():
            raise serializers.ValidationError(
                {"detail": "Can't change items -- payments have already been recorded against this loan."}
            )

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if items_data is not None:
            user = self.context["request"].user
            existing_by_id = {item.id: item for item in instance.items.all()}
            kept_ids = {d["id"] for d in items_data if d.get("id") in existing_by_id}
            new_items = [d for d in items_data if d.get("id") not in existing_by_id]

            if not kept_ids and not new_items:
                raise serializers.ValidationError(
                    {"detail": "A loan sale needs at least one phone -- delete it instead if you want it gone."}
                )

            # A phone can only ever belong to one sale -- same check create() does.
            seen_imeis = set()
            for item_data in new_items:
                imei = item_data.get("imei")
                if imei:
                    if imei in seen_imeis or imei_in_use(imei):
                        raise serializers.ValidationError(
                            {"detail": f"IMEI {imei} is already recorded against another sale"}
                        )
                    seen_imeis.add(imei)

            # Anything that existed before but isn't in the submitted list is being
            # removed -- give its stock back, same as deleting the whole loan would.
            for item_id, item in existing_by_id.items():
                if item_id not in kept_ids:
                    return_units_to_stock(
                        item.stock_item_id, "loan_item_removed", user=user, reference=instance.invoice_number
                    )
                    item.delete()

            if new_items:
                stock = lock_stock_items(d["stock_item"].id for d in new_items)
                for item_data in new_items:
                    item_data.pop("id", None)  # never force-set a client id on a new row
                    stock_item = stock[item_data["stock_item"].id]
                    if stock_item.quantity_remaining < 1:
                        raise serializers.ValidationError({"detail": f"{stock_item} is out of stock"})
                    previous_remaining, new_remaining = take_one_from_stock(
                        stock_item, "loan_sale", user=user, reference=instance.invoice_number
                    )
                    LoanSaleItem.objects.create(loan_sale=instance, **item_data)

                    if previous_remaining > 0 and new_remaining == 0:
                        notify_permission_holders(
                            "add_stock",
                            "out_of_stock",
                            title=f"{stock_item} is out of stock",
                            message=f"{stock_item} sold out after this loan sale.",
                            link="/stock",
                        )
                    elif previous_remaining > LOW_STOCK_THRESHOLD >= new_remaining:
                        notify_permission_holders(
                            "add_stock",
                            "low_stock",
                            title=f"{stock_item} is low on stock",
                            message=f"Only {new_remaining} left.",
                            link="/stock",
                        )

            for item_data in items_data:
                item_id = item_data.get("id")
                if item_id not in existing_by_id:
                    continue
                item = existing_by_id[item_id]
                if "selling_price" in item_data:
                    item.selling_price = item_data["selling_price"]
                if "discount" in item_data:
                    item.discount = item_data["discount"]
                item.save(update_fields=["selling_price", "discount"])
        return instance
