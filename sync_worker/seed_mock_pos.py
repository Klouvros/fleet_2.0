"""
Standalone Mock POS Seeder for Local Development & Testing.

Connects strictly as the `sync_writer` PostgreSQL role (which owns `pos_mirror`
and has zero access to `ops`) and idempotently upserts:
- 10 realistic NYC owners (`pos_mirror.pos_owners`, including multi-medallion owners with tco > 1)
- 15 realistic NYC medallions (`pos_mirror.pos_medallions`) linked to those 10 owner_ids
- 20 synthetic drivers (`pos_mirror.pos_drivers`)
- 25 active driver presets (`pos_mirror.pos_driver_presets`)
- 1 fresh `pos_mirror.pos_sync_heartbeat` record (`rows_synced = 70`)
"""

import argparse
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import psycopg
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _utc_naive(days_offset: int) -> datetime:
    """Return a timezone-naive UTC timestamp matching SQL Server TIMESTAMP columns."""
    return (datetime.now(timezone.utc) + timedelta(days=days_offset)).replace(
        tzinfo=None, microsecond=0
    )


def _build_mock_owners() -> list[tuple]:
    # 10 realistic owners matching owner_ids 501..510 referenced by the mock medallions
    # Active owners use status_id=0, status="ACTIVE"; inactive use status_id=1, status="INACTIVE"
    rows = [
        # (owner_id, owner_name, officer_name, status_id, status, tco, corp_email,
        #  cell_phone, phone, address, city, state, zip, a_num, sms_enabled,
        #  hire_days, exp_days, note)
        (501, "Harbor Cab Holdings LLC", "Arthur Pendelton", 0, "ACTIVE", 3, "billing@harborcab.example", "917-555-1101", "212-555-0101", "41-12 24th St", "Long Island City", "NY", "11101", "A100501", True, -1400, 120, "Multi-medallion owner (3 active medallions)"),
        (502, "Midtown Transit Group", "Miriam Goldstein", 0, "ACTIVE", 2, "ops@midtowntransit.example", "917-555-1102", "212-555-0102", "34-08 Northern Blvd", "Long Island City", "NY", "11101", "A100502", True, -1250, 75, "WAV fleet operator (2 active medallions)"),
        (503, "Queensboro Medallion Corp", "Rohan Kulkarni", 0, "ACTIVE", 2, "finance@queensboro.example", "917-555-1103", "718-555-0103", "37-15 35th Ave", "Astoria", "NY", "11101", "A100503", False, -980, 180, "2 active medallions"),
        (504, "East River Mobility LLC", "Hector Salgado", 0, "ACTIVE", 2, "accounts@eastriver.example", "917-555-1104", "212-555-0104", "11-20 46th Rd", "Long Island City", "NY", "11101", "A100504", True, -840, 45, "Renewal discussion upcoming"),
        (505, "Brooklyn Yellow Fleet Inc", "Daniela Rossini", 0, "ACTIVE", 1, "admin@bkfleet.example", "917-555-1105", "718-555-0105", "620 Bergen St", "Brooklyn", "NY", "11238", "A100505", False, -720, 210, "Single medallion owner"),
        (506, "Hudson Metro Leasing", "Bernard Kline", 1, "INACTIVE", 1, "lease@hudsonmetro.example", "917-555-1106", "212-555-0106", "531 W 45th St", "New York", "NY", "10036", "A100506", False, -1100, -15, "Medallion in storage"),
        (507, "Sunnyside Transit LLC", "Gregory Osei", 1, "INACTIVE", 1, "office@sunnyside.example", "917-555-1107", "718-555-0107", "45-18 Queens Blvd", "Sunnyside", "NY", "11104", "A100507", False, -900, 10, "Pending transfer"),
        (508, "Bronx River Cab Co", "Imran Qureshi", 0, "ACTIVE", 1, "support@bronxriver.example", "917-555-1108", "718-555-0108", "890 Hunts Point Ave", "Bronx", "NY", "10474", "A100508", True, -640, 155, ""),
        (509, "Gramercy Fleet Associates", "Natalie Cho", 0, "ACTIVE", 1, "team@gramercyfleet.example", "917-555-1109", "212-555-0109", "215 E 23rd St", "New York", "NY", "10010", "A100509", False, -520, 95, "Vehicle in TLC re-inspection"),
        (510, "Flatiron Medallion Trust", "Josephine Bell", 0, "ACTIVE", 1, "trust@flatironmed.example", "917-555-1110", "212-555-0110", "38-18 33rd St", "Long Island City", "NY", "11101", "A100510", True, -430, 260, ""),
    ]

    prepared = []
    for (
        owner_id, owner_name, officer_name, status_id, status, tco, corp_email,
        cell_phone, phone, address, city, state, zip_code, a_num, sms_enabled,
        hire_days, exp_days, note,
    ) in rows:
        prepared.append((
            owner_id,
            owner_name,
            officer_name,
            status_id,
            status,
            tco,
            corp_email,
            cell_phone,
            phone,
            address,
            city,
            state,
            zip_code,
            a_num,
            sms_enabled,
            _utc_naive(hire_days),
            _utc_naive(exp_days),
            note,
        ))
    return prepared


def _build_mock_medallions() -> list[tuple]:
    # Active medallions use status_id=0, status="ACTIVE"; inactive use status_id=1, status="INACTIVE".
    # Includes historical inactive duplicate medallion_no "1A32" (taxi_id=116) mirroring live V_MEDALLIONS.
    rows = [
        # (taxi_id, medallion_no, plate, vin, make_year, maker, model, wav, ezpass,
        #  status_id, status, owner_id, owner_name, company_name, owner_email,
        #  address, city, state, zip, dr_mgr_id, dr_mgr_lease, man_driver, cur_drv_id,
        #  tlc_due_days, milerun_due_days, ins_co, ins_pol, wcomp_co, wcomp_pol, note)
        (101, "1A32", "Y201432C", "4T1B11HK7PU100101", "2023", "TOYOTA", "CAMRY", False, "00812340101", 0, "ACTIVE", 501, "Arthur Pendelton", "Harbor Cab Holdings", "billing@harborcab.example", "41-12 24th St", "Long Island City", "NY", "11101", 10, Decimal("765.00"), "Marcus Alvarez", 1001, 45, 18, "American Transit Ins", "AT-889101", "NYSIF", "WC-770101", "Clean inspection history"),
        (102, "2B14", "Y202214C", "5TDKRKEC8PS100102", "2023", "TOYOTA", "SIENNA", True, "00812340102", 0, "ACTIVE", 502, "Miriam Goldstein", "Midtown Transit Grp", "ops@midtowntransit.example", "34-08 Northern Blvd", "Long Island City", "NY", "11101", 11, Decimal("820.00"), "Priya Patel", 1002, 22, 12, "American Transit Ins", "AT-889102", "NYSIF", "WC-770102", "WAV ramp serviced last month"),
        (103, "3C47", "Y203347C", "4T1B11HK2PU100103", "2022", "TOYOTA", "RAV4", False, "00812340103", 0, "ACTIVE", 503, "Rohan Kulkarni", "Queensboro Med Corp", "finance@queensboro.example", "37-15 35th Ave", "Astoria", "NY", "11101", 10, Decimal("750.00"), "David Mensah", 1003, 60, 29, "Hereford Insurance", "HF-442103", "NYSIF", "WC-770103", ""),
        (104, "4D88", "Y204488C", "5TDKRKEC4PS100104", "2024", "TOYOTA", "SIENNA", True, "00812340104", 0, "ACTIVE", 504, "Hector Salgado", "East River Mobility", "accounts@eastriver.example", "11-20 46th Rd", "Long Island City", "NY", "11101", 12, Decimal("845.00"), "Elena Volkov", 1004, 14, 7, "Hereford Insurance", "HF-442104", "NYSIF", "WC-770104", "TLC inspection due soon"),
        (105, "5E19", "Y205519C", "4T1B11HK5PU100105", "2023", "TOYOTA", "CAMRY", False, "00812340105", 0, "ACTIVE", 505, "Daniela Rossini", "Brooklyn Yellow Flt", "admin@bkfleet.example", "620 Bergen St", "Brooklyn", "NY", "11238", 11, Decimal("760.00"), "Tariq Hassan", 1005, 81, 35, "American Transit Ins", "AT-889105", "NYSIF", "WC-770105", ""),
        (106, "6F05", "Y206605C", "2T3RWRFV9PW100106", "2023", "TOYOTA", "RAV4", False, "00812340106", 0, "ACTIVE", 501, "Arthur Pendelton", "Harbor Cab Holdings", "billing@harborcab.example", "41-12 24th St", "Long Island City", "NY", "11101", 10, Decimal("775.00"), "Jean-Luc Pierre", 1006, 33, 19, "American Transit Ins", "AT-889106", "NYSIF", "WC-770106", ""),
        (107, "7G61", "Y207761C", "4T1B11HK9PU100107", "2021", "TOYOTA", "CAMRY", False, "00812340107", 1, "INACTIVE", 506, "Bernard Kline", "Hudson Metro Lease", "lease@hudsonmetro.example", "531 W 45th St", "New York", "NY", "10036", 0, Decimal("0.00"), "", 0, 5, 3, "Hereford Insurance", "HF-442107", "NYSIF", "WC-770107", "Vehicle in yard awaiting body shop"),
        (108, "8H23", "Y208823C", "5TDKRKEC1PS100108", "2024", "TOYOTA", "SIENNA", True, "00812340108", 0, "ACTIVE", 502, "Miriam Goldstein", "Midtown Transit Grp", "ops@midtowntransit.example", "34-08 Northern Blvd", "Long Island City", "NY", "11101", 12, Decimal("835.00"), "Wei Chen", 1008, 72, 24, "American Transit Ins", "AT-889108", "NYSIF", "WC-770108", "WAV equipped"),
        (109, "9J74", "Y209974C", "4T1B11HK1PU100109", "2022", "TOYOTA", "CAMRY", False, "00812340109", 0, "ACTIVE", 503, "Rohan Kulkarni", "Queensboro Med Corp", "finance@queensboro.example", "37-15 35th Ave", "Astoria", "NY", "11101", 10, Decimal("740.00"), "Fatima Diallo", 1009, 51, 21, "Hereford Insurance", "HF-442109", "NYSIF", "WC-770109", ""),
        (110, "1K55", "Y210155C", "2T3RWRFV3PW100110", "2023", "TOYOTA", "RAV4", False, "00812340110", 0, "ACTIVE", 501, "Arthur Pendelton", "Harbor Cab Holdings", "billing@harborcab.example", "41-12 24th St", "Long Island City", "NY", "11101", 11, Decimal("785.00"), "Samuel Okafor", 1010, 40, 15, "American Transit Ins", "AT-889110", "NYSIF", "WC-770110", ""),
        (111, "2L90", "Y211290C", "4T1B11HK6PU100111", "2020", "TOYOTA", "CAMRY", False, "00812340111", 1, "INACTIVE", 507, "Gregory Osei", "Sunnyside Transit", "office@sunnyside.example", "45-18 Queens Blvd", "Sunnyside", "NY", "11104", 0, Decimal("0.00"), "", 0, 9, 4, "Hereford Insurance", "HF-442111", "NYSIF", "WC-770111", "Stored pending medallion transfer"),
        (112, "3M12", "Y212312C", "5TDKRKEC7PS100112", "2024", "TOYOTA", "SIENNA", True, "00812340112", 0, "ACTIVE", 504, "Hector Salgado", "East River Mobility", "accounts@eastriver.example", "11-20 46th Rd", "Long Island City", "NY", "11101", 12, Decimal("850.00"), "Rosa Delgado", 1012, 90, 42, "American Transit Ins", "AT-889112", "NYSIF", "WC-770112", "New 2024 Sienna WAV"),
        (113, "4N68", "Y213468C", "4T1B11HK8PU100113", "2022", "TOYOTA", "CAMRY", False, "00812340113", 0, "ACTIVE", 508, "Imran Qureshi", "Bronx River Cab Co", "support@bronxriver.example", "890 Hunts Point Ave", "Bronx", "NY", "10474", 10, Decimal("730.00"), "Kofi Boateng", 1013, 27, 11, "Hereford Insurance", "HF-442113", "NYSIF", "WC-770113", ""),
        (114, "5P04", "Y214504C", "2T3RWRFV7PW100114", "2021", "TOYOTA", "RAV4", False, "00812340114", 1, "INACTIVE", 509, "Natalie Cho", "Gramercy Fleet Asc", "team@gramercyfleet.example", "215 E 23rd St", "New York", "NY", "10010", 0, Decimal("0.00"), "", 0, 12, 6, "American Transit Ins", "AT-889114", "NYSIF", "WC-770114", "Scheduled for TLC re-inspection"),
        (115, "6R81", "Y215681C", "5TDKRKEC9PS100115", "2023", "TOYOTA", "SIENNA", True, "00812340115", 0, "ACTIVE", 510, "Josephine Bell", "Flatiron Med Trust", "trust@flatironmed.example", "38-18 33rd St", "Long Island City", "NY", "11101", 11, Decimal("815.00"), "Lukas Novak", 1015, 65, 28, "Hereford Insurance", "HF-442115", "NYSIF", "WC-770115", ""),
        (116, "1A32", "Y199432C", "4T1B11HK7KU099116", "2019", "TOYOTA", "CAMRY", False, "00812340116", 1, "INACTIVE", 501, "Arthur Pendelton", "Harbor Cab Holdings", "billing@harborcab.example", "41-12 24th St", "Long Island City", "NY", "11101", 0, Decimal("0.00"), "", 0, -90, -90, "American Transit Ins", "AT-889000", "NYSIF", "WC-770000", "Historical retired vehicle for medallion 1A32"),
    ]

    prepared = []
    for r in rows:
        (
            taxi_id, medallion_no, plate, vin, make_year, maker, model, wav, ezpass,
            status_id, status, owner_id, owner_name, company_name, owner_email,
            address, city, state, zip_code, dr_mgr_id, dr_mgr_lease, man_driver,
            cur_drv_id, tlc_due_days, milerun_due_days, ins_co, ins_pol, wcomp_co,
            wcomp_pol, note,
        ) = r
        prepared.append((
            taxi_id,
            medallion_no,
            plate,
            vin,
            make_year,
            maker,
            model,
            wav,
            ezpass,
            status_id,
            status,
            owner_id,
            owner_name,
            company_name,
            owner_email,
            address,
            city,
            state,
            zip_code,
            address,
            city[:20],
            state,
            zip_code,
            dr_mgr_id,
            dr_mgr_lease,
            man_driver,
            cur_drv_id,
            _utc_naive(-10) if cur_drv_id else None,
            _utc_naive(tlc_due_days),
            _utc_naive(milerun_due_days),
            _utc_naive(tlc_due_days + 30),
            _utc_naive(180),
            ins_co,
            ins_pol,
            _utc_naive(210),
            wcomp_co,
            wcomp_pol,
            _utc_naive(210),
            note,
        ))
    return prepared


def _build_mock_drivers() -> list[tuple]:
    rows = [
        (1001, "Marcus", "Alvarez", "J", "Marc", "917-555-0201", "718-555-0301", "marcus.alvarez@drivers.example", "5410001", 1, Decimal("0.00"), "1A32", "Y201432C", 1, "Weekly DOV", 765, "1000", Decimal("100.00"), 0, False, "", "Reliable morning shift"),
        (1002, "Priya", "Patel", "R", "Priya", "917-555-0202", "", "priya.patel@drivers.example", "5410002", 1, Decimal("185.00"), "2B14", "Y202214C", 2, "Weekly WAV", 820, "1000", Decimal("100.00"), 0, False, "", ""),
        (1003, "David", "Mensah", "K", "Dave", "917-555-0203", "", "david.mensah@drivers.example", "5410003", 1, Decimal("0.00"), "3C47", "Y203347C", 1, "Weekly DOV", 750, "1000", Decimal("95.00"), 0, False, "", ""),
        (1004, "Elena", "Volkov", "S", "Elena", "917-555-0204", "", "elena.volkov@drivers.example", "5410004", 1, Decimal("410.50"), "4D88", "Y204488C", 2, "Weekly WAV", 845, "1500", Decimal("92.50"), 0, True, "Balance past due 7 days", "Follow up Friday"),
        (1005, "Tariq", "Hassan", "M", "Tariq", "917-555-0205", "", "tariq.hassan@drivers.example", "5410005", 1, Decimal("0.00"), "5E19", "Y205519C", 1, "Weekly DOV", 760, "1000", Decimal("100.00"), 0, False, "", ""),
        (1006, "Jean-Luc", "Pierre", "A", "JL", "917-555-0206", "", "jeanluc.pierre@drivers.example", "5410006", 1, Decimal("95.00"), "6F05", "Y206605C", 1, "Weekly DOV", 775, "1000", Decimal("98.00"), 0, False, "", ""),
        (1007, "Carlos", "Mendoza", "E", "Carlos", "917-555-0207", "", "carlos.mendoza@drivers.example", "5410007", 0, Decimal("320.00"), None, None, 1, "Weekly DOV", 750, "500", Decimal("80.00"), 1, True, "Returned vehicle to yard", "Inactive pending renewal"),
        (1008, "Wei", "Chen", "L", "Wei", "917-555-0208", "", "wei.chen@drivers.example", "5410008", 1, Decimal("0.00"), "8H23", "Y208823C", 2, "Weekly WAV", 835, "1000", Decimal("100.00"), 0, False, "", ""),
        (1009, "Fatima", "Diallo", "B", "Fatima", "917-555-0209", "", "fatima.diallo@drivers.example", "5410009", 1, Decimal("60.00"), "9J74", "Y209974C", 1, "Weekly DOV", 740, "1000", Decimal("100.00"), 0, False, "", ""),
        (1010, "Samuel", "Okafor", "T", "Sam", "917-555-0210", "", "samuel.okafor@drivers.example", "5410010", 1, Decimal("240.00"), "1K55", "Y210155C", 1, "Weekly DOV", 785, "1000", Decimal("96.00"), 0, False, "", ""),
        (1011, "Nikolai", "Petrov", "V", "Niko", "917-555-0211", "", "nikolai.petrov@drivers.example", "5410011", 0, Decimal("980.00"), None, None, 1, "Weekly DOV", 750, "1000", Decimal("70.00"), 1, True, "Account suspended - arrears", "Hold checkout"),
        (1012, "Rosa", "Delgado", "C", "Rosa", "917-555-0212", "", "rosa.delgado@drivers.example", "5410012", 1, Decimal("0.00"), "3M12", "Y212312C", 2, "Weekly WAV", 850, "1500", Decimal("100.00"), 0, False, "", ""),
        (1013, "Kofi", "Boateng", "D", "Kofi", "917-555-0213", "", "kofi.boateng@drivers.example", "5410013", 1, Decimal("45.00"), "4N68", "Y213468C", 1, "Weekly DOV", 730, "1000", Decimal("99.00"), 0, False, "", ""),
        (1014, "Mohammed", "Rahman", "H", "Mo", "917-555-0214", "", "mohammed.rahman@drivers.example", "5410014", 0, Decimal("150.00"), None, None, 1, "Weekly DOV", 745, "1000", Decimal("88.00"), 1, False, "", "Medical leave"),
        (1015, "Lukas", "Novak", "P", "Lukas", "917-555-0215", "", "lukas.novak@drivers.example", "5410015", 1, Decimal("0.00"), "6R81", "Y215681C", 2, "Weekly WAV", 815, "1000", Decimal("100.00"), 0, False, "", ""),
        (1016, "Amina", "Yusuf", "N", "Amina", "917-555-0216", "", "amina.yusuf@drivers.example", "5410016", 1, Decimal("75.00"), "1A32", "Y201432C", 3, "Daily Shift", 135, "500", Decimal("100.00"), 0, False, "", "Night shift relief"),
        (1017, "Gabriel", "Santos", "F", "Gabe", "917-555-0217", "", "gabriel.santos@drivers.example", "5410017", 1, Decimal("0.00"), "2B14", "Y202214C", 3, "Daily Shift", 145, "500", Decimal("100.00"), 0, False, "", ""),
        (1018, "Harpreet", "Singh", "G", "Harry", "917-555-0218", "", "harpreet.singh@drivers.example", "5410018", 1, Decimal("130.00"), "5E19", "Y205519C", 3, "Daily Shift", 135, "500", Decimal("97.00"), 0, False, "", ""),
        (1019, "Dmitri", "Sokolov", "I", "Dmitri", "917-555-0219", "", "dmitri.sokolov@drivers.example", "5410019", 0, Decimal("615.00"), None, None, 1, "Weekly DOV", 760, "500", Decimal("75.00"), 1, True, "DMV license renewal required", ""),
        (1020, "Nadia", "Benali", "Z", "Nadia", "917-555-0220", "", "nadia.benali@drivers.example", "5410020", 1, Decimal("0.00"), "3M12", "Y212312C", 3, "Daily Shift", 145, "500", Decimal("100.00"), 0, False, "", ""),
    ]

    prepared = []
    for idx, r in enumerate(rows, start=1):
        (
            driver_id, first, last, mi, nick, cell, home, email, hack, status_id,
            balance, medallion_no, plate, lease_type_id, lease_type_txt, rate, deposit,
            compliance, pause, alert, alert_msg, note,
        ) = r
        prepared.append((
            driver_id,
            first,
            last,
            mi,
            nick,
            cell,
            home,
            email,
            hack,
            _utc_naive(180 + idx * 10),
            f"NY{8000000 + driver_id}",
            "NY",
            _utc_naive(365 + idx * 15),
            _utc_naive(-(120 + idx * 30)),
            status_id,
            balance,
            medallion_no,
            plate,
            lease_type_id,
            lease_type_txt,
            rate,
            deposit,
            compliance,
            pause,
            alert,
            alert_msg,
            note,
        ))
    return prepared


def _build_mock_presets() -> list[tuple]:
    specs = [
        (5001, 1001, 10, "Weekly Lease", Decimal("765.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Standard weekly DOV lease"),
        (5002, 1001, 20, "EZ-Pass Replenish", Decimal("50.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Auto toll replenishment"),
        (5003, 1002, 10, "Weekly Lease", Decimal("820.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "WAV weekly lease"),
        (5004, 1002, 30, "Ticket Repayment", Decimal("45.00"), None, 7, 1, "WEEKLY", Decimal("360.00"), Decimal("180.00"), False, "NYC parking summons plan"),
        (5005, 1003, 10, "Weekly Lease", Decimal("750.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Standard weekly DOV lease"),
        (5006, 1003, 20, "EZ-Pass Replenish", Decimal("40.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Toll auto-replenish"),
        (5007, 1004, 10, "Weekly Lease", Decimal("845.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "WAV weekly lease"),
        (5008, 1004, 40, "Security Deposit", Decimal("50.00"), None, 7, 1, "WEEKLY", Decimal("500.00"), Decimal("200.00"), False, "Deposit installment"),
        (5009, 1005, 10, "Weekly Lease", Decimal("760.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Standard weekly DOV lease"),
        (5010, 1006, 10, "Weekly Lease", Decimal("775.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Standard weekly DOV lease"),
        (5011, 1006, 50, "Insurance Deductible", Decimal("75.00"), None, 7, 1, "WEEKLY", Decimal("750.00"), Decimal("300.00"), False, "Bumper claim installment"),
        (5012, 1008, 10, "Weekly Lease", Decimal("835.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "WAV weekly lease"),
        (5013, 1008, 20, "EZ-Pass Replenish", Decimal("50.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Auto toll replenishment"),
        (5014, 1009, 10, "Weekly Lease", Decimal("740.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Standard weekly DOV lease"),
        (5015, 1010, 10, "Weekly Lease", Decimal("785.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Standard weekly DOV lease"),
        (5016, 1010, 30, "Ticket Repayment", Decimal("60.00"), None, 7, 1, "WEEKLY", Decimal("240.00"), Decimal("120.00"), False, "Camera ticket plan"),
        (5017, 1012, 10, "Weekly Lease", Decimal("850.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "2024 WAV weekly lease"),
        (5018, 1012, 20, "EZ-Pass Replenish", Decimal("50.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Auto toll replenishment"),
        (5019, 1013, 10, "Weekly Lease", Decimal("730.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "Standard weekly DOV lease"),
        (5020, 1015, 10, "Weekly Lease", Decimal("815.00"), None, 7, 1, "WEEKLY", Decimal("0.00"), Decimal("0.00"), False, "WAV weekly lease"),
        (5021, 1016, 15, "Daily Shift Lease", Decimal("135.00"), Decimal("120.00"), 1, 0, "DAILY", Decimal("0.00"), Decimal("0.00"), False, "Night shift rate"),
        (5022, 1017, 15, "Daily Shift Lease", Decimal("145.00"), Decimal("130.00"), 1, 0, "DAILY", Decimal("0.00"), Decimal("0.00"), False, "WAV daily shift rate"),
        (5023, 1018, 15, "Daily Shift Lease", Decimal("135.00"), Decimal("120.00"), 1, 0, "DAILY", Decimal("0.00"), Decimal("0.00"), False, "Daily shift rate"),
        (5024, 1018, 40, "Security Deposit", Decimal("25.00"), None, 7, 1, "WEEKLY", Decimal("250.00"), Decimal("100.00"), False, "Deposit balance"),
        (5025, 1020, 15, "Daily Shift Lease", Decimal("145.00"), Decimal("130.00"), 1, 0, "DAILY", Decimal("0.00"), Decimal("0.00"), False, "WAV daily shift rate"),
    ]

    prepared = []
    for (
        preset_id, driver_id, exp_type_id, exp_type, amount, su_amount,
        period, day_of_period, per_type, total_amount, amount_left, pause, note,
    ) in specs:
        prepared.append((
            preset_id,
            driver_id,
            exp_type_id,
            exp_type,
            amount,
            su_amount,
            _utc_naive(-30),
            _utc_naive(335),
            period,
            day_of_period,
            per_type,
            total_amount,
            amount_left,
            pause,
            False,
            note,
        ))
    return prepared


def get_sync_writer_connection(dbname: str | None = None) -> psycopg.Connection:
    return psycopg.connect(
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5433")),
        dbname=dbname or os.getenv("POSTGRES_DB", "fleet_2_0"),
        user=os.getenv("DB_SYNC_WRITER_USER", "sync_writer"),
        password=os.getenv("DB_SYNC_WRITER_PASSWORD", "fleet_local_syncwriter_pass"),
    )


try:
    from sync_worker.sync_pos import (
        ensure_pos_balance_tables,
        ensure_pos_driver_lease_cards_table,
        ensure_pos_medallions_inspection_columns,
        ensure_pos_savings_transactions_table,
    )
except ImportError:
    from sync_pos import (
        ensure_pos_balance_tables,
        ensure_pos_driver_lease_cards_table,
        ensure_pos_medallions_inspection_columns,
        ensure_pos_savings_transactions_table,
    )


def seed_mock_pos(conn: psycopg.Connection) -> tuple[int, int, int, int]:
    """Upsert mock owners, medallions, drivers, presets, and a fresh heartbeat as sync_writer."""
    owners = _build_mock_owners()
    medallions = _build_mock_medallions()
    drivers = _build_mock_drivers()
    presets = _build_mock_presets()

    with conn.cursor() as cur:
        ensure_pos_medallions_inspection_columns(cur)
        ensure_pos_savings_transactions_table(cur)
        ensure_pos_balance_tables(cur)
        ensure_pos_driver_lease_cards_table(cur)
        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_owners (
                owner_id, owner_name, officer_name, status_id, status, tco,
                corp_email, cell_phone, phone, address, city, state, zip,
                a_num, sms_enabled, date_hire, pos_exp_date, pos_note, synced_at
            )
            VALUES (
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, NOW()
            )
            ON CONFLICT (owner_id) DO UPDATE SET
                owner_name = EXCLUDED.owner_name,
                officer_name = EXCLUDED.officer_name,
                status_id = EXCLUDED.status_id,
                status = EXCLUDED.status,
                tco = EXCLUDED.tco,
                corp_email = EXCLUDED.corp_email,
                cell_phone = EXCLUDED.cell_phone,
                phone = EXCLUDED.phone,
                address = EXCLUDED.address,
                city = EXCLUDED.city,
                state = EXCLUDED.state,
                zip = EXCLUDED.zip,
                a_num = EXCLUDED.a_num,
                sms_enabled = EXCLUDED.sms_enabled,
                date_hire = EXCLUDED.date_hire,
                pos_exp_date = EXCLUDED.pos_exp_date,
                pos_note = EXCLUDED.pos_note,
                synced_at = NOW();
            """,
            owners,
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_medallions (
                taxi_id, medallion_no, plate, vin, make_year, maker, model,
                wav_accessible, ezpass_num, status_id, status, owner_id,
                owner_name, company_name, owner_email, address, city, state, zip,
                mail_address, mail_city, mail_state, mail_zip, dr_manager_id,
                dr_manager_lease, man_driver, current_driver_id, date_checkout,
                tlc_inspection_due, milerun_due, state_insp_due, registr_exp,
                ins_company, ins_policy, ins_policy_to, wcomp_company,
                wcomp_policy, wcomp_policy_to, pos_note, synced_at
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, NOW()
            )
            ON CONFLICT (taxi_id) DO UPDATE SET
                medallion_no = EXCLUDED.medallion_no,
                plate = EXCLUDED.plate,
                vin = EXCLUDED.vin,
                make_year = EXCLUDED.make_year,
                maker = EXCLUDED.maker,
                model = EXCLUDED.model,
                wav_accessible = EXCLUDED.wav_accessible,
                ezpass_num = EXCLUDED.ezpass_num,
                status_id = EXCLUDED.status_id,
                status = EXCLUDED.status,
                owner_id = EXCLUDED.owner_id,
                owner_name = EXCLUDED.owner_name,
                company_name = EXCLUDED.company_name,
                owner_email = EXCLUDED.owner_email,
                address = EXCLUDED.address,
                city = EXCLUDED.city,
                state = EXCLUDED.state,
                zip = EXCLUDED.zip,
                mail_address = EXCLUDED.mail_address,
                mail_city = EXCLUDED.mail_city,
                mail_state = EXCLUDED.mail_state,
                mail_zip = EXCLUDED.mail_zip,
                dr_manager_id = EXCLUDED.dr_manager_id,
                dr_manager_lease = EXCLUDED.dr_manager_lease,
                man_driver = EXCLUDED.man_driver,
                current_driver_id = EXCLUDED.current_driver_id,
                date_checkout = EXCLUDED.date_checkout,
                tlc_inspection_due = EXCLUDED.tlc_inspection_due,
                milerun_due = EXCLUDED.milerun_due,
                state_insp_due = EXCLUDED.state_insp_due,
                registr_exp = EXCLUDED.registr_exp,
                ins_company = EXCLUDED.ins_company,
                ins_policy = EXCLUDED.ins_policy,
                ins_policy_to = EXCLUDED.ins_policy_to,
                wcomp_company = EXCLUDED.wcomp_company,
                wcomp_policy = EXCLUDED.wcomp_policy,
                wcomp_policy_to = EXCLUDED.wcomp_policy_to,
                pos_note = EXCLUDED.pos_note,
                synced_at = NOW();
            """,
            medallions,
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_drivers (
                driver_id, first_name, last_name, middle_initial, nickname,
                cell_phone, home_phone, email, hack_license, tlc_exp,
                dmv_license, dmv_state, dmv_exp, date_hire, status_id,
                balance, medallion_no, plate, lease_type_id, lease_type_txt,
                driver_rate, deposit, compliance, pause, alert, alert_message,
                pos_note, synced_at
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, NOW()
            )
            ON CONFLICT (driver_id) DO UPDATE SET
                first_name = EXCLUDED.first_name,
                last_name = EXCLUDED.last_name,
                middle_initial = EXCLUDED.middle_initial,
                nickname = EXCLUDED.nickname,
                cell_phone = EXCLUDED.cell_phone,
                home_phone = EXCLUDED.home_phone,
                email = EXCLUDED.email,
                hack_license = EXCLUDED.hack_license,
                tlc_exp = EXCLUDED.tlc_exp,
                dmv_license = EXCLUDED.dmv_license,
                dmv_state = EXCLUDED.dmv_state,
                dmv_exp = EXCLUDED.dmv_exp,
                date_hire = EXCLUDED.date_hire,
                status_id = EXCLUDED.status_id,
                balance = EXCLUDED.balance,
                medallion_no = EXCLUDED.medallion_no,
                plate = EXCLUDED.plate,
                lease_type_id = EXCLUDED.lease_type_id,
                lease_type_txt = EXCLUDED.lease_type_txt,
                driver_rate = EXCLUDED.driver_rate,
                deposit = EXCLUDED.deposit,
                compliance = EXCLUDED.compliance,
                pause = EXCLUDED.pause,
                alert = EXCLUDED.alert,
                alert_message = EXCLUDED.alert_message,
                pos_note = EXCLUDED.pos_note,
                synced_at = NOW();
            """,
            drivers,
        )

        cur.executemany(
            """
            INSERT INTO pos_mirror.pos_driver_presets (
                driver_preset_id, driver_id, expense_type_id, expense_type,
                amount, su_amount, date_from, date_to, period, day_of_period,
                per_type, total_amount, amount_left, pause, deleted, note,
                synced_at
            )
            VALUES (
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                NOW()
            )
            ON CONFLICT (driver_preset_id) DO UPDATE SET
                driver_id = EXCLUDED.driver_id,
                expense_type_id = EXCLUDED.expense_type_id,
                expense_type = EXCLUDED.expense_type,
                amount = EXCLUDED.amount,
                su_amount = EXCLUDED.su_amount,
                date_from = EXCLUDED.date_from,
                date_to = EXCLUDED.date_to,
                period = EXCLUDED.period,
                day_of_period = EXCLUDED.day_of_period,
                per_type = EXCLUDED.per_type,
                total_amount = EXCLUDED.total_amount,
                amount_left = EXCLUDED.amount_left,
                pause = EXCLUDED.pause,
                deleted = EXCLUDED.deleted,
                note = EXCLUDED.note,
                synced_at = NOW();
            """,
            presets,
        )

        from sync_worker.sync_pos import ensure_pos_accidents_table, ensure_pos_csuite_tables
        ensure_pos_csuite_tables(cur)
        ensure_pos_accidents_table(cur)

        total_rows = len(owners) + len(medallions) + len(drivers) + len(presets)
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_sync_heartbeat (
                job_name,
                last_success_at,
                rows_synced,
                status,
                error_message
            )
            VALUES (%s, NOW(), %s, 'OK', NULL)
            ON CONFLICT (job_name) DO UPDATE SET
                last_success_at = NOW(),
                rows_synced = EXCLUDED.rows_synced,
                status = 'OK',
                error_message = NULL;
            """,
            ("pos_full_sync", total_rows),
        )

    conn.commit()
    return len(owners), len(medallions), len(drivers), len(presets)


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed synthetic POS mirror data as sync_writer.")
    parser.add_argument(
        "--database",
        default=None,
        help="Target database name (defaults to POSTGRES_DB from .env).",
    )
    args = parser.parse_args()

    with get_sync_writer_connection(dbname=args.database) as conn:
        owner_count, medallion_count, driver_count, preset_count = seed_mock_pos(conn)

    total = owner_count + medallion_count + driver_count + preset_count
    print(
        f"POS mirror seed complete as sync_writer: "
        f"{owner_count} owners, {medallion_count} medallions, "
        f"{driver_count} drivers, {preset_count} presets, "
        f"heartbeat updated (rows_synced={total})."
    )


if __name__ == "__main__":
    main()
