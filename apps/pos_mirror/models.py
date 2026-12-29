from datetime import date

from django.db import models
from django.db.models import Q
from django.utils import timezone


class PosActiveQuerySet(models.QuerySet):
    def active(self):
        return self.filter(Q(status_id=0) | Q(status__iexact="ACTIVE"))


class PosOwnerQuerySet(PosActiveQuerySet):
    def with_active_medallions(self):
        """Return active POS owners who hold at least one active POS medallion."""
        active_medallion_owner_ids = (
            PosMedallion.objects.active()
            .values_list("owner_id", flat=True)
            .distinct()
        )
        return self.active().filter(owner_id__in=active_medallion_owner_ids)


class PosOwner(models.Model):
    owner_id = models.IntegerField(primary_key=True)
    owner_name = models.CharField(max_length=50)
    officer_name = models.CharField(max_length=30, null=True, blank=True)
    status_id = models.IntegerField(null=True, blank=True)
    status = models.CharField(max_length=15)
    tco = models.IntegerField(default=0, null=True, blank=True)
    corp_email = models.CharField(max_length=150, null=True, blank=True)
    cell_phone = models.CharField(max_length=15, null=True, blank=True)
    phone = models.CharField(max_length=15, null=True, blank=True)
    address = models.CharField(max_length=50, null=True, blank=True)
    city = models.CharField(max_length=25, null=True, blank=True)
    state = models.CharField(max_length=2, null=True, blank=True)
    zip = models.CharField(max_length=5, null=True, blank=True)
    a_num = models.CharField(max_length=8, null=True, blank=True)
    sms_enabled = models.BooleanField(default=False, null=True, blank=True)
    date_hire = models.DateTimeField(null=True, blank=True)
    pos_exp_date = models.DateTimeField(null=True, blank=True)
    pos_note = models.TextField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    objects = PosOwnerQuerySet.as_manager()

    class Meta:
        managed = False
        db_table = "pos_owners"
        ordering = ["owner_name", "owner_id"]
        verbose_name = "POS Owner"
        verbose_name_plural = "POS Owners"

    @classmethod
    def active_q(cls) -> Q:
        return Q(status_id=0) | Q(status__iexact="ACTIVE")

    @property
    def is_active(self) -> bool:
        return self.status_id == 0 or (self.status or "").strip().upper() == "ACTIVE"

    def __str__(self) -> str:
        return f"{self.owner_id} - {self.owner_name}"


class PosMedallion(models.Model):
    taxi_id = models.IntegerField(primary_key=True)
    medallion_no = models.CharField(max_length=20, db_index=True)
    plate = models.CharField(max_length=20, null=True, blank=True)
    vin = models.CharField(max_length=50, null=True, blank=True)
    make_year = models.CharField(max_length=4, null=True, blank=True)
    maker = models.CharField(max_length=10, null=True, blank=True)
    model = models.CharField(max_length=15, null=True, blank=True)
    wav_accessible = models.BooleanField(default=False, null=True, blank=True)
    ezpass_num = models.CharField(max_length=20, null=True, blank=True)
    status_id = models.IntegerField()
    status = models.CharField(max_length=15)
    owner_id = models.IntegerField()
    owner_name = models.CharField(max_length=50)
    company_name = models.CharField(max_length=30, null=True, blank=True)
    owner_email = models.CharField(max_length=50, null=True, blank=True)
    address = models.CharField(max_length=50, null=True, blank=True)
    city = models.CharField(max_length=25, null=True, blank=True)
    state = models.CharField(max_length=2, null=True, blank=True)
    zip = models.CharField(max_length=5, null=True, blank=True)
    mail_address = models.CharField(max_length=50, null=True, blank=True)
    mail_city = models.CharField(max_length=20, null=True, blank=True)
    mail_state = models.CharField(max_length=2, null=True, blank=True)
    mail_zip = models.CharField(max_length=5, null=True, blank=True)
    dr_manager_id = models.IntegerField(default=0, null=True, blank=True)
    dr_manager_lease = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, null=True, blank=True
    )
    man_driver = models.CharField(max_length=61, default="", null=True, blank=True)
    current_driver_id = models.IntegerField(default=0, null=True, blank=True)
    date_checkout = models.DateTimeField(null=True, blank=True)
    tlc_inspection_due = models.DateTimeField(null=True, blank=True)
    milerun_due = models.DateTimeField(null=True, blank=True)
    state_insp_due = models.DateTimeField(null=True, blank=True)
    registr_exp = models.DateTimeField(null=True, blank=True)
    ins_company = models.CharField(max_length=50, null=True, blank=True)
    ins_policy = models.CharField(max_length=30, null=True, blank=True)
    ins_policy_to = models.DateTimeField(null=True, blank=True)
    wcomp_company = models.CharField(max_length=50, null=True, blank=True)
    wcomp_policy = models.CharField(max_length=30, null=True, blank=True)
    wcomp_policy_to = models.DateTimeField(null=True, blank=True)
    pos_note = models.CharField(max_length=2000, null=True, blank=True)
    tlc_inspection = models.DateTimeField(null=True, blank=True)
    mile_run = models.DateField(null=True, blank=True)
    state_inspection = models.DateField(null=True, blank=True)
    tlc_inspection_date = models.DateField(null=True, blank=True)
    mile_run_date = models.DateField(null=True, blank=True)
    state_inspection_date = models.DateField(null=True, blank=True)
    date_hire = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    objects = PosActiveQuerySet.as_manager()

    class Meta:
        managed = False
        db_table = "pos_medallions"
        ordering = ["medallion_no"]
        verbose_name = "POS Medallion"
        verbose_name_plural = "POS Medallions"

    @classmethod
    def active_q(cls) -> Q:
        return Q(status_id=0) | Q(status__iexact="ACTIVE")

    @property
    def is_active(self) -> bool:
        return self.status_id == 0 or (self.status or "").strip().upper() == "ACTIVE"

    def __str__(self) -> str:
        return f"{self.medallion_no} - {self.owner_name}"


class PosDriverQuerySet(models.QuerySet):
    def primary_active(self):
        """Return primary active Bekman's drivers (status_id = 0)."""
        return self.filter(status_id=0)


class PosDriverPresetQuerySet(models.QuerySet):
    def active_medallion_leases(self, as_of: date | None = None):
        """
        Return active MEDALLION LEASE presets (expense_type_id = 1):
        deleted is FALSE/NULL, pause is FALSE/NULL, and date_to is NULL or >= today.
        """
        today = as_of or timezone.localdate()
        return (
            self.filter(expense_type_id=1)
            .filter(Q(deleted=False) | Q(deleted__isnull=True))
            .filter(Q(pause=False) | Q(pause__isnull=True))
            .filter(Q(date_to__isnull=True) | Q(date_to__date__gte=today))
        )


class PosDriver(models.Model):
    driver_id = models.IntegerField(primary_key=True)
    first_name = models.CharField(max_length=20, null=True, blank=True)
    last_name = models.CharField(max_length=25, null=True, blank=True)
    middle_initial = models.CharField(max_length=1, null=True, blank=True)
    nickname = models.CharField(max_length=20, null=True, blank=True)
    cell_phone = models.CharField(max_length=15, null=True, blank=True)
    home_phone = models.CharField(max_length=15, null=True, blank=True)
    email = models.CharField(max_length=500, null=True, blank=True)
    hack_license = models.CharField(max_length=12, null=True, blank=True)
    tlc_exp = models.DateTimeField(null=True, blank=True)
    dmv_license = models.CharField(max_length=25, null=True, blank=True)
    dmv_state = models.CharField(max_length=2, null=True, blank=True)
    dmv_exp = models.DateTimeField(null=True, blank=True)
    date_hire = models.DateTimeField(null=True, blank=True)
    status_id = models.IntegerField()
    balance = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, null=True, blank=True
    )
    medallion_no = models.CharField(max_length=20, null=True, blank=True)
    plate = models.CharField(max_length=20, null=True, blank=True)
    lease_type_id = models.IntegerField(default=0, null=True, blank=True)
    lease_type_txt = models.CharField(max_length=50, null=True, blank=True)
    driver_rate = models.IntegerField(default=0, null=True, blank=True)
    deposit = models.CharField(max_length=50, null=True, blank=True)
    compliance = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True
    )
    pause = models.IntegerField(null=True, blank=True)
    alert = models.BooleanField(default=False, null=True, blank=True)
    alert_message = models.TextField(null=True, blank=True)
    pos_note = models.TextField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    objects = PosDriverQuerySet.as_manager()

    class Meta:
        managed = False
        db_table = "pos_drivers"
        ordering = ["driver_id"]
        verbose_name = "POS Driver"
        verbose_name_plural = "POS Drivers"

    @property
    def full_name(self) -> str:
        parts = [self.first_name, self.middle_initial, self.last_name]
        return " ".join(part.strip() for part in parts if part and part.strip())

    def __str__(self) -> str:
        name = self.full_name or self.nickname or f"Driver {self.driver_id}"
        return f"{self.driver_id} - {name}"


class PosDriverPreset(models.Model):
    driver_preset_id = models.IntegerField(primary_key=True)
    driver_id = models.IntegerField()
    expense_type_id = models.IntegerField()
    expense_type = models.CharField(max_length=50)
    amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, null=True, blank=True
    )
    su_amount = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    date_from = models.DateTimeField(null=True, blank=True)
    date_to = models.DateTimeField(null=True, blank=True)
    period = models.IntegerField(default=0, null=True, blank=True)
    day_of_period = models.IntegerField(default=0, null=True, blank=True)
    per_type = models.CharField(max_length=50)
    total_amount = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, null=True, blank=True
    )
    amount_left = models.DecimalField(
        max_digits=12, decimal_places=2, default=0, null=True, blank=True
    )
    pause = models.BooleanField(default=False, null=True, blank=True)
    deleted = models.BooleanField(default=False, null=True, blank=True)
    note = models.CharField(max_length=50, null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    objects = PosDriverPresetQuerySet.as_manager()

    class Meta:
        managed = False
        db_table = "pos_driver_presets"
        ordering = ["driver_preset_id"]
        verbose_name = "POS Driver Preset"
        verbose_name_plural = "POS Driver Presets"

    def __str__(self) -> str:
        return f"{self.driver_preset_id} - Driver {self.driver_id} ({self.expense_type})"


class PosSavingsTransaction(models.Model):
    id = models.BigAutoField(primary_key=True)
    driver_id = models.IntegerField(db_index=True)
    transaction_date = models.DateTimeField(db_index=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    receipt_id = models.CharField(max_length=50, null=True, blank=True)
    driver_name = models.CharField(max_length=100, null=True, blank=True)
    hack_license = models.CharField(max_length=20, null=True, blank=True, db_index=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_savings_transactions"
        ordering = ["transaction_date", "id"]
        verbose_name = "POS Savings Transaction"
        verbose_name_plural = "POS Savings Transactions"

    def __str__(self) -> str:
        return f"{self.hack_license or self.driver_id} | {self.transaction_date} | {self.amount}"


class PosDriverBalance(models.Model):
    id = models.BigAutoField(primary_key=True)
    balance_date = models.DateField()
    medallion_no = models.CharField(max_length=20, null=True, blank=True, db_index=True)
    driver_name = models.CharField(max_length=150, null=True, blank=True)
    hack_license = models.CharField(max_length=40, null=True, blank=True, db_index=True)
    balance = models.DecimalField(max_digits=12, decimal_places=2)
    lease_type = models.CharField(max_length=30, null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_driver_balances"
        ordering = ["balance", "medallion_no"]
        verbose_name = "POS Driver Balance"
        verbose_name_plural = "POS Driver Balances"

    def __str__(self) -> str:
        return f"{self.medallion_no or '-'} | {self.driver_name or self.hack_license} | {self.balance}"


class PosDriverLiveMetric(models.Model):
    hack_license = models.CharField(max_length=40, primary_key=True)
    medallion_no = models.CharField(max_length=20, null=True, blank=True)
    # Physical column remains cc_unsettled_7d for zero-downtime Postgres compatibility,
    # while storing ALL open unsettled credit cards (drpaymentid = 0, no 7-day cap).
    cc_unsettled_7d = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    installments_remaining = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_driver_live_metrics"
        ordering = ["hack_license"]
        verbose_name = "POS Driver Live Metric"
        verbose_name_plural = "POS Driver Live Metrics"

    @property
    def open_cc(self):
        return self.cc_unsettled_7d

    def __str__(self) -> str:
        return f"{self.hack_license} | Open CC: {self.open_cc} | Inst: {self.installments_remaining}"


class PosDriverLeaseCard(models.Model):
    id = models.BigAutoField(primary_key=True)
    medallion_no = models.CharField(max_length=30, db_index=True)
    hack_license = models.CharField(max_length=50, db_index=True)
    driver_name = models.CharField(max_length=150, null=True, blank=True)
    dr_lic = models.CharField(max_length=60, null=True, blank=True)
    card_dated = models.DateTimeField(null=True, blank=True)
    status_id = models.IntegerField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_driver_lease_cards"
        ordering = ["medallion_no", "status_id", "driver_name"]
        verbose_name = "POS Driver Lease Card"
        verbose_name_plural = "POS Driver Lease Cards"

    @property
    def role_label(self) -> str:
        if self.status_id == 0:
            return "Primary"
        if self.status_id == 1:
            return "Secondary"
        return f"Status {self.status_id}" if self.status_id is not None else "Driver"

    def __str__(self) -> str:
        return f"{self.medallion_no} | {self.hack_license} | {self.driver_name or ''}".strip(" |")


class PosReceiptSummary(models.Model):
    receipt_id = models.BigIntegerField(primary_key=True)
    receipt_date = models.DateField(db_index=True)
    medallion_no = models.CharField(max_length=20, db_index=True, default="")
    hack_license = models.CharField(max_length=50, default="")
    driver_name = models.CharField(max_length=150, default="")
    payment_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    cc_card_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    medallion_lease_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    ez_pass_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    ticket_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    savings_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_summaries"
        ordering = ["-receipt_date", "-receipt_id"]
        verbose_name = "POS Receipt Summary"
        verbose_name_plural = "POS Receipt Summaries"

    def __str__(self) -> str:
        return f"Receipt #{self.receipt_id} ({self.receipt_date} {self.medallion_no})"


class PosWeeklyFare(models.Model):
    week_end = models.DateField(primary_key=True)
    medallions_running = models.IntegerField(default=0)
    drivers = models.IntegerField(default=0)
    trips = models.IntegerField(default=0)
    total_amount = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    avg_total_fares = models.DecimalField(max_digits=12, decimal_places=4, default=0)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_weekly_fares"
        ordering = ["-week_end"]
        verbose_name = "POS Weekly Fare"
        verbose_name_plural = "POS Weekly Fares"

    def __str__(self) -> str:
        return f"Week Ending {self.week_end}: ${self.total_amount} ({self.medallions_running} meds)"


class PosAccident(models.Model):
    accident_id = models.BigIntegerField(primary_key=True)
    accident_datetime = models.DateTimeField()
    accident_date = models.DateField(db_index=True)
    medallion_no = models.CharField(max_length=20, db_index=True, default="")
    driver_hack = models.CharField(max_length=40, db_index=True, default="")
    driver_name = models.CharField(max_length=150, default="")
    status_set = models.SmallIntegerField(null=True, blank=True)
    accident_status = models.CharField(max_length=24, default="NO_CLAIM")
    incident_type = models.CharField(max_length=120, default="")
    secondary_note = models.CharField(max_length=255, default="")
    location = models.CharField(max_length=200, default="")
    narrative = models.TextField(default="")
    police_report = models.BooleanField(default=False)
    injured_count = models.SmallIntegerField(default=0)
    approved_by = models.CharField(max_length=100, default="")
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_accidents"
        ordering = ["-accident_datetime", "-accident_id"]
        verbose_name = "POS Accident"
        verbose_name_plural = "POS Accidents"

    def __str__(self) -> str:
        return f"POS Accident #{self.accident_id} ({self.accident_date} {self.medallion_no})"


class PosUnassignedToll(models.Model):
    toll_key = models.CharField(max_length=64, primary_key=True)
    tag = models.CharField(max_length=40, db_index=True)
    tag_note = models.CharField(max_length=255, default="", blank=True)
    toll_amount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    tran_datetime = models.DateTimeField(db_index=True)
    post_date = models.DateField(db_index=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_unassigned_tolls"
        ordering = ["-tran_datetime", "tag"]
        verbose_name = "POS Unassigned Toll"
        verbose_name_plural = "POS Unassigned Tolls"

    def __str__(self) -> str:
        return f"{self.tag} ({self.tag_note}) ${self.toll_amount} on {self.post_date}"


class PosPartsOrderLine(models.Model):
    order_detail_id = models.BigIntegerField(primary_key=True)
    order_id = models.BigIntegerField(db_index=True)
    inventory_id = models.BigIntegerField(db_index=True)
    inventory_desc = models.CharField(max_length=255, default="", blank=True)
    raw_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    net_price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    quantity = models.DecimalField(max_digits=14, decimal_places=4, default=0)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    memo = models.CharField(max_length=500, default="", blank=True)
    vendor_id = models.IntegerField(default=0, db_index=True)
    vendor_name = models.CharField(max_length=120, default="", blank=True)
    vendor_inv = models.CharField(max_length=80, default="", blank=True)
    order_date = models.DateTimeField(null=True, blank=True)
    close_date = models.DateTimeField(null=True, blank=True)
    effective_date = models.DateField(null=True, blank=True, db_index=True)
    order_status_id = models.SmallIntegerField(null=True, blank=True)
    vin_id = models.IntegerField(null=True, blank=True)
    taxi_id = models.IntegerField(null=True, blank=True)
    driver_id = models.IntegerField(null=True, blank=True)
    dr_payment_id = models.BigIntegerField(null=True, blank=True)
    vin = models.CharField(max_length=50, default="", blank=True)
    make_id = models.IntegerField(null=True, blank=True)
    make_year = models.SmallIntegerField(null=True, blank=True)
    cab_number = models.CharField(max_length=30, default="", blank=True)
    wav_accessible = models.BooleanField(default=False)
    platform_code = models.CharField(max_length=16, default="OTHER", db_index=True)
    is_internal_qml = models.BooleanField(default=False, db_index=True)
    is_driver_charged = models.BooleanField(default=False, db_index=True)
    effective_subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    effective_unit_price = models.DecimalField(
        max_digits=12, decimal_places=4, null=True, blank=True
    )
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_parts_order_lines"
        ordering = ["-effective_date", "-order_detail_id"]
        verbose_name = "POS Parts Order Line"
        verbose_name_plural = "POS Parts Order Lines"

    def __str__(self) -> str:
        return f"Detail #{self.order_detail_id} ({self.vendor_name} - {self.inventory_desc})"


class PosExpType(models.Model):
    expense_type_id = models.IntegerField(primary_key=True)
    expense_type = models.CharField(max_length=100, default="")
    ord = models.IntegerField(null=True, blank=True)
    pay_order = models.IntegerField(null=True, blank=True)
    is_deleted = models.BooleanField(default=False)
    receipt = models.SmallIntegerField(null=True, blank=True)
    ord_med_lease = models.IntegerField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_exptypes"
        ordering = ["ord", "expense_type_id"]
        verbose_name = "POS Expense Type"
        verbose_name_plural = "POS Expense Types"

    def __str__(self) -> str:
        return f"{self.expense_type_id} - {self.expense_type}"


class PosReceipt(models.Model):
    receipt_id = models.BigIntegerField(primary_key=True)
    receipt_date = models.DateTimeField()
    receipt_day = models.DateField(db_index=True)
    driver_id = models.IntegerField(default=0)
    taxi_id = models.IntegerField(default=0)
    batch = models.CharField(max_length=50, default="", blank=True)
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    payment = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    loan_balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    arch = models.BooleanField(default=False)
    email_date = models.DateTimeField(null=True, blank=True)
    is_boundary_only = models.BooleanField(default=False)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipts"
        ordering = ["-receipt_date", "-receipt_id"]
        verbose_name = "POS Receipt"
        verbose_name_plural = "POS Receipts"

    def __str__(self) -> str:
        return f"Receipt #{self.receipt_id} ({self.receipt_day})"


class PosReceiptDetail(models.Model):
    receipt_payment_id = models.BigIntegerField(primary_key=True)
    receipt_id = models.BigIntegerField(db_index=True)
    payment_type_id = models.IntegerField(null=True, blank=True)
    payment_type_name = models.CharField(max_length=100, default="", blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    check_num = models.CharField(max_length=60, default="", blank=True)
    check_date = models.DateTimeField(null=True, blank=True)
    dc_batch = models.CharField(max_length=60, default="", blank=True)
    ach_batch_date = models.DateTimeField(null=True, blank=True)
    ach_status = models.CharField(max_length=60, default="", blank=True)
    driver_id = models.IntegerField(null=True, blank=True)
    memo = models.CharField(max_length=500, default="", blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_details"
        ordering = ["receipt_payment_id"]
        verbose_name = "POS Receipt Detail"
        verbose_name_plural = "POS Receipt Details"


class PosReceiptBalance(models.Model):
    receipt_bal_id = models.BigIntegerField(primary_key=True)
    receipt_id = models.BigIntegerField(db_index=True)
    exp_type_id = models.IntegerField(default=0)
    balance = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_balances"
        ordering = ["receipt_bal_id"]
        verbose_name = "POS Receipt Balance"
        verbose_name_plural = "POS Receipt Balances"


class PosReceiptLoan(models.Model):
    receipt_loan_id = models.BigIntegerField(primary_key=True)
    receipt_id = models.BigIntegerField(db_index=True)
    expense_type_id = models.IntegerField(default=0)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    date_from = models.DateTimeField(null=True, blank=True)
    date_to = models.DateTimeField(null=True, blank=True)
    total_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    amount_left = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    note = models.CharField(max_length=500, default="", blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_loans"
        ordering = ["receipt_loan_id"]
        verbose_name = "POS Receipt Loan"
        verbose_name_plural = "POS Receipt Loans"


class PosReceiptDriverPayment(models.Model):
    dr_payment_id = models.BigIntegerField(primary_key=True)
    receipt_id = models.BigIntegerField(db_index=True)
    driver_id = models.IntegerField(default=0)
    dr_payment_date = models.DateTimeField(null=True, blank=True)
    exptype = models.IntegerField(default=0)
    credit = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    debit = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    payment = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    note = models.CharField(max_length=500, default="", blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_driver_payments"
        ordering = ["dr_payment_id"]
        verbose_name = "POS Receipt Driver Payment"
        verbose_name_plural = "POS Receipt Driver Payments"


class PosReceiptCcTran(models.Model):
    cc_dr_tran_id = models.BigIntegerField(primary_key=True)
    dr_payment_id = models.BigIntegerField(db_index=True)
    receipt_id = models.BigIntegerField(default=0, db_index=True)
    tr_date = models.DateTimeField(null=True, blank=True)
    cr_number = models.CharField(max_length=60, default="", blank=True)
    cab_num = models.CharField(max_length=30, default="", blank=True)
    note = models.CharField(max_length=500, default="", blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    dr_paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tolls = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    driver_id = models.IntegerField(default=0)
    taxi_id = models.IntegerField(default=0)
    cctype_id = models.IntegerField(null=True, blank=True)
    dr_prof_lic = models.CharField(max_length=40, default="", blank=True)
    trip_num = models.CharField(max_length=60, default="", blank=True)
    app_code = models.CharField(max_length=40, default="", blank=True)
    ehail = models.BooleanField(default=False)
    ehail_name = models.CharField(max_length=60, default="", blank=True)
    tax = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    comm = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_cc_trans"
        ordering = ["tr_date", "cc_dr_tran_id"]
        verbose_name = "POS Receipt CC Transaction"
        verbose_name_plural = "POS Receipt CC Transactions"


class PosReceiptTripSummary(models.Model):
    summary_key = models.CharField(max_length=64, primary_key=True)
    receipt_id = models.BigIntegerField(default=0, db_index=True)
    dr_payment_id = models.BigIntegerField(db_index=True)
    driver_id = models.IntegerField(default=0)
    driver_lic = models.CharField(max_length=40, default="", blank=True)
    total_trip_count = models.IntegerField(default=0)
    cash_trip_count = models.IntegerField(default=0)
    cash_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    mta_tax = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    imp_surcharge = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    congestion_surcharge = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    crz_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    airport_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    min_pick_time = models.DateTimeField(null=True, blank=True)
    max_drop_time = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_trip_summary"
        ordering = ["dr_payment_id", "driver_id"]
        verbose_name = "POS Receipt Trip Summary"
        verbose_name_plural = "POS Receipt Trip Summaries"


class PosReceiptTrip(models.Model):
    triplog_id = models.BigIntegerField(primary_key=True)
    receipt_id = models.BigIntegerField(default=0, db_index=True)
    dr_payment_id = models.BigIntegerField(db_index=True)
    driver_id = models.IntegerField(default=0)
    driver_lic = models.CharField(max_length=40, default="", blank=True)
    trip_num = models.BigIntegerField(null=True, blank=True)
    trip_type = models.SmallIntegerField(default=0)
    drop_time = models.DateTimeField(null=True, blank=True)
    fare = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tips = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tolls = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    mta_tax = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    imp_surcharge = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    congestion_surcharge = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    crz_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    airport_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_trips"
        ordering = ["drop_time", "trip_num", "triplog_id"]
        verbose_name = "POS Receipt Trip"
        verbose_name_plural = "POS Receipt Trips"


class PosReceiptEzpass(models.Model):
    ezpass_tran_id = models.BigIntegerField(primary_key=True)
    dr_payment_id = models.BigIntegerField(db_index=True)
    receipt_id = models.BigIntegerField(default=0, db_index=True)
    tran_date = models.DateTimeField(null=True, blank=True)
    tag = models.CharField(max_length=50, default="", blank=True)
    exit_lane = models.CharField(max_length=60, default="", blank=True)
    exit_plaza = models.CharField(max_length=120, default="", blank=True)
    toll = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    ezpass_com = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    driver_id = models.IntegerField(default=0)
    taxi_id = models.IntegerField(default=0)
    driver_lic = models.CharField(max_length=40, default="", blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_ezpass"
        ordering = ["tran_date", "ezpass_tran_id"]
        verbose_name = "POS Receipt E-ZPass"
        verbose_name_plural = "POS Receipt E-ZPass"


class PosReceiptTicket(models.Model):
    ticket_id = models.BigIntegerField(primary_key=True)
    dr_payment_id = models.BigIntegerField(db_index=True)
    receipt_id = models.BigIntegerField(default=0, db_index=True)
    ticket_date = models.DateTimeField(null=True, blank=True)
    ticket_num = models.CharField(max_length=60, default="", blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    ticket_com = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    driver_id = models.IntegerField(default=0)
    taxi_id = models.IntegerField(default=0)
    driver_lic = models.CharField(max_length=40, default="", blank=True)
    ticket_reason_id = models.IntegerField(null=True, blank=True)
    ticket_reason = models.CharField(max_length=150, default="", blank=True)
    note = models.CharField(max_length=500, default="", blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_receipt_tickets"
        ordering = ["ticket_date", "ticket_id"]
        verbose_name = "POS Receipt Ticket"
        verbose_name_plural = "POS Receipt Tickets"


class PosSyncHeartbeat(models.Model):
    PRIMARY_JOB_NAME = "pos_full_sync"

    id = models.AutoField(primary_key=True)
    job_name = models.CharField(max_length=100, unique=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    rows_synced = models.IntegerField()
    status = models.CharField(max_length=50)
    error_message = models.TextField(null=True, blank=True)

    class Meta:
        managed = False
        db_table = "pos_sync_heartbeat"
        ordering = ["-last_success_at"]
        verbose_name = "POS Sync Heartbeat"
        verbose_name_plural = "POS Sync Heartbeats"

    @classmethod
    def get_primary(cls):
        """Return the primary 5-minute Bekman's full-sync heartbeat row (never auxiliary throttles)."""
        return cls.objects.filter(job_name=cls.PRIMARY_JOB_NAME).first()

    def __str__(self) -> str:
        return f"{self.job_name} ({self.status})"
