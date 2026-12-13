from django.conf import settings
from django.db import models

FULFILLMENT_STEPS = (
    ("bekmans", "Bekman's"),
    ("curb", "Curb"),
    ("charged", "Charged"),
    ("ins", "INS"),
)
MANUAL_FULFILLMENT_STEPS = (
    ("curb", "Curb"),
    ("charged", "Charged"),
    ("ins", "INS"),
)
VALID_FULFILLMENT_STEP_KEYS = frozenset(key for key, _ in FULFILLMENT_STEPS)
VALID_MANUAL_STEP_KEYS = frozenset(key for key, _ in MANUAL_FULFILLMENT_STEPS)


class DriverChangeRequest(models.Model):
    """Driver addition / removal request tracked through 4 fulfillment checkoffs."""

    class RequestType(models.TextChoices):
        ADD = "ADD", "Add"
        REMOVE = "REMOVE", "Remove"
        ADD_REMOVE = "ADD_REMOVE", "Add & Remove"

    class AddTiming(models.TextChoices):
        NONE = "", "—"
        URGENT = "URGENT", "URGENT - Waiting to Drive Now"
        EARLIEST = "EARLIEST", "At Earliest Convenience"
        NEXT_WEEK = "NEXT_WEEK", "Next Week (Do Not Charge 2nd Driver Until Next Week)"

    class RemoveTiming(models.TextChoices):
        NONE = "", "—"
        IMMEDIATE = "IMMEDIATE", "Immediate / Today"
        EARLIEST = "EARLIEST", "At Earliest Convenience (Before End of Week)"
        NEXT_WEEK = "NEXT_WEEK", "Next Week (Keep Over Weekend - Remove Monday)"

    class MvrPaymentStatus(models.TextChoices):
        PENDING = "", "Pending"
        NO_CHARGE = "No Charge", "No Charge"
        CHARGE_ACCOUNT = "Charge Account", "Charge Account"
        CASH = "Cash", "Cash"
        CREDIT_CARD = "Credit Card", "Credit Card"
        UP_TO_DATE = "Up to Date (90 days)", "Up to Date (90 days)"

    # Core identification
    medallion_no = models.CharField(max_length=20, db_index=True)
    request_type = models.CharField(
        max_length=30,
        choices=RequestType.choices,
        default=RequestType.ADD,
        db_index=True,
    )
    add_timing = models.CharField(
        max_length=30,
        blank=True,
        default="",
        choices=AddTiming.choices,
    )
    remove_timing = models.CharField(
        max_length=30,
        blank=True,
        default="",
        choices=RemoveTiming.choices,
    )
    mvr_payment_status = models.CharField(
        max_length=30,
        blank=True,
        default="",
        choices=MvrPaymentStatus.choices,
    )
    notes = models.TextField(blank=True, default="")

    # Automated counts + Admin-only overrides
    bekmans_active_before = models.PositiveSmallIntegerField(default=0)
    auto_net_change = models.SmallIntegerField(default=0)
    auto_lrc_count = models.PositiveSmallIntegerField(default=0)
    bekmans_override = models.BooleanField(null=True, blank=True, default=None)
    net_change_override = models.SmallIntegerField(null=True, blank=True)
    lrc_count_override = models.PositiveSmallIntegerField(null=True, blank=True)
    override_reason = models.CharField(max_length=200, blank=True, default="")
    overridden_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="driver_requests_overridden",
    )
    overridden_at = models.DateTimeField(null=True, blank=True)

    # 4 Fulfillment Steps (Boolean + timestamp + actor)
    bekmans_done = models.BooleanField(default=False, db_index=True)
    bekmans_done_at = models.DateTimeField(null=True, blank=True)
    bekmans_done_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    curb_done = models.BooleanField(default=False, db_index=True)
    curb_done_at = models.DateTimeField(null=True, blank=True)
    curb_done_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    charged_done = models.BooleanField(default=False, db_index=True)
    charged_done_at = models.DateTimeField(null=True, blank=True)
    charged_done_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    ins_done = models.BooleanField(default=False, db_index=True)
    ins_done_at = models.DateTimeField(null=True, blank=True)
    ins_done_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    # Lifecycle & audit
    completed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    is_cancelled = models.BooleanField(default=False, db_index=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="driver_requests_submitted",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "Driver Change Request"
        verbose_name_plural = "Driver Change Requests"

    def save(self, *args, **kwargs):
        self.medallion_no = (self.medallion_no or "").strip().upper()
        self.notes = (self.notes or "").strip()
        self.override_reason = (self.override_reason or "").strip()
        super().save(*args, **kwargs)

    def recalculate_auto_counts(self, *, save: bool = True) -> None:
        """Recompute request_type, auto_net_change, and auto_lrc_count from child items."""
        items = list(self.items.all())
        add_count = sum(1 for item in items if item.action == DriverChangeItem.Action.ADD)
        remove_count = sum(1 for item in items if item.action == DriverChangeItem.Action.REMOVE)

        if add_count > 0 and remove_count > 0:
            self.request_type = self.RequestType.ADD_REMOVE
        elif remove_count > 0:
            self.request_type = self.RequestType.REMOVE
        else:
            self.request_type = self.RequestType.ADD

        self.auto_net_change = add_count - remove_count
        self.auto_lrc_count = max(0, int(self.bekmans_active_before) + self.auto_net_change)

        if save and self.pk:
            self.save(
                update_fields=[
                    "request_type",
                    "auto_net_change",
                    "auto_lrc_count",
                    "updated_at",
                ]
            )

    @property
    def effective_net_change(self) -> int:
        return (
            self.net_change_override
            if self.net_change_override is not None
            else self.auto_net_change
        )

    @property
    def effective_net_change_display(self) -> str:
        val = self.effective_net_change
        if val > 0:
            return f"+{val}"
        return str(val)

    @property
    def effective_lrc_count(self) -> int:
        return (
            self.lrc_count_override
            if self.lrc_count_override is not None
            else self.auto_lrc_count
        )

    @property
    def has_admin_override(self) -> bool:
        return (
            self.bekmans_override is not None
            or self.net_change_override is not None
            or self.lrc_count_override is not None
        )

    @property
    def bekmans_status_mode(self) -> str:
        if self.bekmans_override is True:
            return "OVERRIDE_DONE"
        if self.bekmans_override is False:
            return "OVERRIDE_PENDING"
        return "AUTO_SYNCED" if self.bekmans_done else "AUTO_WAITING"

    @property
    def is_urgent(self) -> bool:
        return self.add_timing == self.AddTiming.URGENT

    @property
    def is_next_week(self) -> bool:
        return (
            self.add_timing == self.AddTiming.NEXT_WEEK
            or self.remove_timing == self.RemoveTiming.NEXT_WEEK
        )

    @property
    def is_completed(self) -> bool:
        return bool(
            self.bekmans_done
            and self.curb_done
            and self.charged_done
            and self.ins_done
        )

    @property
    def is_open(self) -> bool:
        return not self.is_cancelled and not self.is_completed

    @property
    def completed_steps_count(self) -> int:
        return (
            int(self.bekmans_done)
            + int(self.curb_done)
            + int(self.charged_done)
            + int(self.ins_done)
        )

    @property
    def mvr_display(self) -> str:
        return self.mvr_payment_status or "Pending"

    def step_states(self) -> list[dict]:
        rows = []
        for key, label in FULFILLMENT_STEPS:
            checked = bool(getattr(self, f"{key}_done"))
            done_at = getattr(self, f"{key}_done_at")
            done_by = getattr(self, f"{key}_done_by")
            rows.append(
                {
                    "key": key,
                    "label": label,
                    "checked": checked,
                    "done_at": done_at,
                    "done_by": done_by,
                }
            )
        return rows

    def manual_step_states(self) -> list[dict]:
        rows = []
        for key, label in MANUAL_FULFILLMENT_STEPS:
            checked = bool(getattr(self, f"{key}_done"))
            done_at = getattr(self, f"{key}_done_at")
            done_by = getattr(self, f"{key}_done_by")
            rows.append(
                {
                    "key": key,
                    "label": label,
                    "checked": checked,
                    "done_at": done_at,
                    "done_by": done_by,
                }
            )
        return rows

    def __str__(self) -> str:
        return f"{self.medallion_no} ({self.get_request_type_display()})"


class DriverChangeItem(models.Model):
    """Individual Add or Remove driver line item belonging to a DriverChangeRequest."""

    class Action(models.TextChoices):
        ADD = "ADD", "Add"
        REMOVE = "REMOVE", "Remove"

    request = models.ForeignKey(
        DriverChangeRequest,
        on_delete=models.CASCADE,
        related_name="items",
    )
    action = models.CharField(
        max_length=10,
        choices=Action.choices,
        db_index=True,
    )
    hack_license = models.CharField(max_length=40, db_index=True)
    driver_name_snapshot = models.CharField(max_length=150, blank=True, default="")
    has_bekmans_profile_snapshot = models.BooleanField(default=False)
    current_medallion_snapshot = models.CharField(max_length=20, blank=True, default="")
    sort_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["action", "sort_order", "id"]
        verbose_name = "Driver Change Item"
        verbose_name_plural = "Driver Change Items"

    def save(self, *args, **kwargs):
        self.hack_license = (self.hack_license or "").strip().upper()
        self.driver_name_snapshot = (self.driver_name_snapshot or "").strip()
        self.current_medallion_snapshot = (self.current_medallion_snapshot or "").strip().upper()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.action} {self.hack_license} ({self.driver_name_snapshot or 'Unknown'})"
