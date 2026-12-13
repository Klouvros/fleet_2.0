from django.core.management.base import BaseCommand

from apps.driver_requests.services import (
    reconcile_curb_for_open_requests,
    reconcile_open_driver_requests,
)


class Command(BaseCommand):
    help = (
        "Reconcile open Add / Remove Driver requests against Bekman's Rate Card "
        "and Curb Taxitronic SOAP Read_CabDrivers."
    )

    def handle(self, *args, **options):
        rate_card_res = reconcile_open_driver_requests()
        curb_res = reconcile_curb_for_open_requests()

        total_auto_completed = (
            rate_card_res.get("auto_completed", 0) + curb_res.get("auto_completed", 0)
        )
        if curb_res.get("skipped"):
            self.stdout.write(
                "[OK] Driver requests sync complete: "
                f"rate_card_checked={rate_card_res.get('checked', 0)}, "
                f"rate_card_updated={rate_card_res.get('updated', 0)}, "
                f"curb=SKIPPED ({curb_res.get('reason', 'not configured')}), "
                f"checked_medallions=0, synced=0, reverted=0, errors=0, "
                f"auto_completed={total_auto_completed}."
            )
            return

        self.stdout.write(
            "[OK] Driver requests sync complete: "
            f"rate_card_checked={rate_card_res.get('checked', 0)}, "
            f"rate_card_updated={rate_card_res.get('updated', 0)}, "
            f"checked_medallions={curb_res['checked_medallions']}, "
            f"synced={curb_res['synced']}, "
            f"reverted={curb_res['reverted']}, "
            f"errors={curb_res['errors']}, "
            f"auto_completed={total_auto_completed}."
        )
