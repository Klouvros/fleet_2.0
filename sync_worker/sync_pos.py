"""
Read-Only SQL Server -> PostgreSQL `pos_mirror` 5-Minute Sync Worker.

Standalone CLI (no Django imports). Reads strictly allowlisted columns from legacy
SQL Server POS views using WITH (NOLOCK) and a 30-second query timeout, then
batch-upserts into PostgreSQL `pos_mirror.*` as the least-privilege `sync_writer`
role inside a single transaction.

Usage:
    python sync_worker/sync_pos.py --once
    python sync_worker/sync_pos.py --dry-run
"""

import argparse
import hashlib
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv

EASTERN_TZ = ZoneInfo("America/New_York")


def _eastern_now_label() -> str:
    return datetime.now(dt_timezone.utc).astimezone(EASTERN_TZ).strftime("%Y-%m-%d %I:%M:%S %p %Z")

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

QUERY_TIMEOUT_SECONDS = 45
HEARTBEAT_JOB_NAME = "pos_full_sync"
WEEKLY_FARES_JOB_NAME = "pos_weekly_fares"
WEEKLY_FARES_THROTTLE_SECONDS = 3600
DEFAULT_RECEIPT_DAYS = 14
RECEIPT_ID_CHUNK_SIZE = 1000
DEFAULT_FARES_DAYS = 35
FARES_SINGLE_QUERY_MAX_DAYS = 45
FARES_CHUNK_DAYS = 28  # 4 full Mon-Sun weeks (<= 30 days) so weeks never split across chunks
DEFAULT_ACCIDENT_DAYS = 60
DEFAULT_TOLL_DAYS = 90
DEFAULT_PARTS_DAYS = 60
PARTS_DETAIL_ID_CHUNK_SIZE = 10000
DEFAULT_STATEMENT_DAYS = 45
DEFAULT_STATEMENT_PRUNE_DAYS = 90
STATEMENT_INCREMENTAL_RECENT_DAYS = 2
STATEMENT_ID_CHUNK_SIZE = 300
PG_UPSERT_PAGE_SIZE = 500

PARTS_MAKEID_PLATFORM_MAP: dict[int, str] = {
    11: "TRANSIT",
    5: "NV200",
    19: "RAV4",
    10: "ESCAPE",
    9: "SIENNA",
    16: "PRIUS_V",
    20: "STOCK",
}
PARTS_STOCK_VIN_ID = 2671710

ACCIDENT_STATUS_MAP: dict[int, str] = {
    0: "DRAFT",
    1: "NO_CLAIM",
    2: "CLAIM",
    3: "SETTLED",
    4: "DEAD",
    5: "NO_CLAIM",
}
_XML_ILLEGAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# ============================================================================
# Explicit Allowlisted Read-Only SQL Server Queries (WITH (NOLOCK))
# Strictly excludes: DRSSN, DEBITCARDNUM, DEBITCARDNUM2, DRDOB, FEDID, DOB,
# NYSLogin, NYSPassword, USERID, PASS, KEY, and CUR_* GPS columns.
# ============================================================================

SQL_OWNERS = """
SELECT
    v.OWNERID,
    COALESCE(o.OWNERNAME, v.OWNERNAME),
    COALESCE(o.OFFICERNAME, v.OFFICERNAME),
    v.STATUSID,
    v.STATUS,
    v.TCO,
    o.CORPEMAIL,
    o.CELLPHONE,
    o.PHONE,
    o.ADDRESS,
    o.CITY,
    o.STATE,
    o.ZIP,
    o.A_NUM,
    COALESCE(o.SMS, 0),
    o.DATEHIRE,
    o.EXPDATE,
    o.NOTE
FROM dbo.V_OWNERS v WITH (NOLOCK)
LEFT JOIN dbo.OWNER o WITH (NOLOCK) ON o.OWNERID = v.OWNERID
""".strip()

SQL_MEDALLIONS = """
SELECT
    TAXIID,
    MEDALLION,
    PLATE,
    VIN,
    MAKEYEAR,
    MAKER,
    MODEL,
    WAVAccessible,
    EZPASSNUM,
    STATUSID,
    STATUS,
    OWNERID,
    OWNERNAME,
    COMPANYNAME,
    EMAIL,
    ADDRESS,
    CITY,
    STATE,
    ZIP,
    M_ADDRESS,
    M_CITY,
    M_STATE,
    M_ZIP,
    DRMANAGERID,
    DRMANAGERLEASE,
    MANDRIVER,
    CURRENTDRID,
    DateCHECKOUT,
    TLC_INSPECTION,
    MILERUN,
    STATEINSPDT,
    REGISTR_EXP,
    INSCOMPANY,
    INSPOLICY,
    INSPOLICYDATETO,
    WORKCOMPANY,
    WCOMPPOLICY,
    WCOMPPOLICYDATETO,
    NOTE,
    TLC_INSPECTION AS tlc_inspection,
    CAST(MILERUN AS date) AS mile_run,
    CAST(STATEINSPDT AS date) AS state_inspection,
    DATEHIRE
FROM dbo.V_MEDALLIONS WITH (NOLOCK)
""".strip()

SQL_DRIVERS = """
SELECT
    DRIVERID,
    DRFIRSTNAME,
    DRLASTNAME,
    DRMI,
    DRNICKNAME,
    DRCELLPHONE,
    DRHOMEPHONE,
    DRIVER_EMAIL,
    PROF_LIC,
    EXPTLC,
    DR_LIC,
    DRSTATE_LIC,
    EXPMVL,
    DRDATEHIRE,
    STATUSID,
    BALANCE,
    MEDALLION,
    PLATE,
    LEASE_TYPE,
    LEASE_TYPE_TXT,
    DRDRIVER_RATE,
    DEPOSIT,
    COMPLIANCE,
    PAUSE,
    ALERT,
    ALERTMESSAGE,
    NOTE
FROM dbo.V_DRIVER_EXPORT WITH (NOLOCK)
""".strip()

SQL_DRIVER_PRESETS = """
SELECT
    DRIVER_PRESETID,
    DRIVERID,
    ExpenseTypeID,
    ExpenseType,
    AMOUNT,
    SU_AMOUNT,
    DATEFROM,
    DATETO,
    PERIOD,
    DAY,
    PER_TYPE,
    TOTAL_AMOUNT,
    AMOUNT_LEFT,
    PAUSE,
    DEL,
    NOTE
FROM dbo.V_DRIVER_PRESET WITH (NOLOCK)
WHERE DEL = 0
""".strip()

SQL_SAVINGS_TRANSACTIONS = """
SELECT
    p.driverid AS driver_id,
    p.drpaymentdate AS transaction_date,
    CASE
        WHEN p.credit > 0 THEN -p.credit
        WHEN p.debit > 0 THEN p.debit
    END AS amount,
    p.receiptid AS receipt_id,
    LTRIM(RTRIM(CONCAT(d.drfirstname, ' ', COALESCE(d.drmi, ''), ' ', d.drlastname))) AS driver_name,
    d.prof_lic AS hack_license
FROM dbo.driverpayment p WITH (NOLOCK)
JOIN dbo.V_DRIVER_EXPORT d WITH (NOLOCK) ON p.driverid = d.driverid
WHERE p.exptype = 1101
  AND p.drpaymentdate > GETDATE() - 2190
  AND (p.credit > 0 OR p.debit > 0)
ORDER BY p.drpaymentdate ASC
""".strip()

SQL_DRIVER_BALANCES = """
WITH cte AS (
    SELECT
        CAST(GETUTCDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date) AS balance_date,
        MEDALLION AS medallion_no,
        DRNAME AS driver_name,
        PROF_LIC AS hack_license,
        BALANCE AS balance
    FROM dbo.v_driver_balance WITH (NOLOCK)
    WHERE status = 'ACTIVE' AND balance < 0
), cte2 AS (
    SELECT medallion, lease_type_txt
    FROM dbo.v_driver_export WITH (NOLOCK)
    WHERE statusid = 0
)
SELECT
    cte.balance_date,
    cte.medallion_no,
    cte.driver_name,
    cte.hack_license,
    cte.balance,
    cte2.lease_type_txt AS lease_type
FROM cte
LEFT JOIN cte2 ON cte.medallion_no = cte2.medallion
ORDER BY cte.balance ASC
""".strip()

SQL_DRIVER_LIVE_METRICS = """
WITH active_drivers AS (
    SELECT DISTINCT prof_lic
    FROM dbo.v_driver_export WITH (NOLOCK)
    WHERE statusid = 0
      AND prof_lic IS NOT NULL
), cc AS (
    SELECT c.prof_lic, SUM(c.amount) AS open_cc
    FROM dbo.v_cc_transaction c WITH (NOLOCK)
    JOIN active_drivers a ON c.prof_lic = a.prof_lic
    WHERE c.drpaymentid = 0
      AND c.trdate >= GETDATE() - 30
    GROUP BY c.prof_lic
), inst AS (
    SELECT PROF_LIC AS prof_lic, SUM(AMOUNT_LEFT) AS installments_remaining
    FROM dbo.V_MAN_PRESET WITH (NOLOCK)
    WHERE expensetypeid IN (1094, 1095, 1097)
      AND amount_left > 0
    GROUP BY PROF_LIC
)
SELECT
    v.prof_lic AS hack_license,
    v.medallion AS medallion_no,
    COALESCE(cc.open_cc, 0) AS open_cc,
    COALESCE(inst.installments_remaining, 0) AS installments_remaining
FROM dbo.v_driver_export v WITH (NOLOCK)
LEFT JOIN cc ON v.prof_lic = cc.prof_lic
LEFT JOIN inst ON v.prof_lic = inst.prof_lic
WHERE v.statusid = 0
""".strip()

SQL_DRIVER_LEASE_CARDS = """
WITH driver_lic AS (
    SELECT
        UPPER(LTRIM(RTRIM(CAST(prof_lic AS NVARCHAR(50))))) AS prof_lic,
        LTRIM(RTRIM(CAST(dr_lic AS NVARCHAR(60)))) AS dr_lic,
        ROW_NUMBER() OVER (
            PARTITION BY UPPER(LTRIM(RTRIM(CAST(prof_lic AS NVARCHAR(50)))))
            ORDER BY CASE WHEN statusid IN (0, 1) THEN 0 ELSE 1 END, driverid DESC
        ) AS rn
    FROM dbo.v_driver_export WITH (NOLOCK)
    WHERE prof_lic IS NOT NULL
),
rc_dedup AS (
    SELECT
        rc.dated AS card_dated,
        UPPER(LTRIM(RTRIM(CAST(rc.MEDALLION AS NVARCHAR(30))))) AS medallion_no,
        UPPER(LTRIM(RTRIM(CAST(rc.PROF_LIC AS NVARCHAR(50))))) AS hack_license,
        LTRIM(RTRIM(CAST(rc.DRNAME AS NVARCHAR(150)))) AS driver_name,
        rc.STATUSID AS status_id,
        ROW_NUMBER() OVER (
            PARTITION BY UPPER(LTRIM(RTRIM(CAST(rc.MEDALLION AS NVARCHAR(30))))),
                         UPPER(LTRIM(RTRIM(CAST(rc.PROF_LIC AS NVARCHAR(50)))))
            ORDER BY rc.dated DESC
        ) AS rn
    FROM [dbo].[V_DRIVER_LEASE_CARD] rc WITH (NOLOCK)
    JOIN [dbo].[DRIVER_LEASE_CARD] dlc WITH (NOLOCK)
      ON rc.lease_cardid = dlc.lease_cardid
    WHERE rc.LEASE_CARD_STATUS = 'SE'
      AND rc.STATUSID <> 2
      AND dlc.active = 1
      AND rc.MEDALLION IS NOT NULL
      AND rc.PROF_LIC IS NOT NULL
)
SELECT
    rc.card_dated,
    rc.medallion_no,
    rc.hack_license,
    rc.driver_name,
    rc.status_id,
    dl.dr_lic
FROM rc_dedup rc
LEFT JOIN driver_lic dl
  ON rc.hack_license = dl.prof_lic AND dl.rn = 1
WHERE rc.rn = 1
""".strip()

SQL_RECEIPT_HEADERS = """
SELECT
    RECEIPTID,
    CAST(RECEIPTDATE AS date) AS receipt_date,
    UPPER(LTRIM(RTRIM(ISNULL(MEDALLION, '')))) AS medallion_no,
    UPPER(LTRIM(RTRIM(ISNULL(PROF_LIC, '')))) AS hack_license,
    LTRIM(RTRIM(ISNULL(DRNAME, ''))) AS driver_name,
    ISNULL(PAYMENT, 0) AS payment_amount
FROM dbo.V_RECEIPT WITH (NOLOCK)
WHERE RECEIPTDATE >= DATEADD(day, -?, CAST(GETDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date))
""".strip()

SQL_RECEIPT_EXPENSES_CHUNK = """
SELECT
    RECEIPTID,
    SUM(CASE WHEN EXPTYPE = 1093 THEN -PAYMENT ELSE 0 END) AS cc_card_amount,
    SUM(CASE WHEN EXPTYPE = 1    THEN  PAYMENT ELSE 0 END) AS medallion_lease_amount,
    SUM(CASE WHEN EXPTYPE = 5    THEN  PAYMENT ELSE 0 END) AS ez_pass_amount,
    SUM(CASE WHEN EXPTYPE = 67   THEN  PAYMENT ELSE 0 END) AS ticket_amount,
    SUM(CASE WHEN EXPTYPE = 1101 THEN  PAYMENT ELSE 0 END) AS savings_amount
FROM dbo.DRIVERPAYMENT WITH (NOLOCK)
WHERE RECEIPTID BETWEEN ? AND ?
  AND EXPTYPE IN (1, 5, 67, 1093, 1101)
GROUP BY RECEIPTID
""".strip()

SQL_WEEKLY_FARES = """
SET DATEFIRST 1;
WITH cte AS (
    SELECT
        Medallion,
        DRIVERLIC,
        AMOUNT,
        CAST(picktime AS date) AS DROPDATE,
        DATEADD(dd, 7 - (DATEPART(dw, CAST(picktime AS date))), CAST(picktime AS date)) AS weekend
    FROM dbo.V_triplog WITH (NOLOCK)
    WHERE picktime >= DATEADD(day, -?, CAST(GETDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date))
      AND amount < 100000000
      AND DRIVERLIC <> 111333
)
SELECT
    weekend AS week_end,
    COUNT(DISTINCT MEDALLION) AS medallions_running,
    COUNT(DISTINCT DRIVERLIC) AS drivers,
    COUNT(*) AS trips,
    SUM(amount) AS total_amount
FROM cte
WHERE weekend < CAST(GETDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date)
GROUP BY weekend
ORDER BY weekend
""".strip()

SQL_WEEKLY_FARES_RANGE = """
SET DATEFIRST 1;
WITH cte AS (
    SELECT
        Medallion,
        DRIVERLIC,
        AMOUNT,
        CAST(picktime AS date) AS DROPDATE,
        DATEADD(dd, 7 - (DATEPART(dw, CAST(picktime AS date))), CAST(picktime AS date)) AS weekend
    FROM dbo.V_triplog WITH (NOLOCK)
    WHERE picktime >= ?
      AND picktime < ?
      AND amount < 100000000
      AND DRIVERLIC <> 111333
)
SELECT
    weekend AS week_end,
    COUNT(DISTINCT MEDALLION) AS medallions_running,
    COUNT(DISTINCT DRIVERLIC) AS drivers,
    COUNT(*) AS trips,
    SUM(amount) AS total_amount
FROM cte
WHERE weekend < CAST(GETDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date)
GROUP BY weekend
ORDER BY weekend
""".strip()

SQL_ACCIDENTS = """
SELECT
    ACCIDENTID,
    ACCIDENTDATE,
    UPPER(LTRIM(RTRIM(ISNULL(MEDALLION, '')))) AS medallion_no,
    UPPER(LTRIM(RTRIM(ISNULL(PROF_LIC, '')))) AS driver_hack,
    LTRIM(RTRIM(ISNULL(DRNAME, ''))) AS driver_name,
    STATUS_SET,
    LTRIM(RTRIM(ISNULL(ATTYPERSONINCH, ''))) AS incident_type,
    LTRIM(RTRIM(ISNULL(ISUR_CL_NOTE, ''))) AS isur_cl_note,
    LTRIM(RTRIM(ISNULL(ATTYSTATUS, ''))) AS atty_status,
    LTRIM(RTRIM(ISNULL(APPOVED, ''))) AS approved_by,
    REPORT
FROM dbo.ACCIDENTS WITH (NOLOCK)
WHERE ACCIDENTDATE >= DATEADD(day, -?, CAST(GETDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date))
  AND ACCIDENTDATE IS NOT NULL
ORDER BY ACCIDENTID
""".strip()

SQL_UNASSIGNED_TOLLS = """
WITH tag_map AS (
    SELECT
        LTRIM(RTRIM(CAST(ez_pass_tag AS NVARCHAR(50)))) AS ez_pass_tag,
        MAX(LTRIM(RTRIM(ISNULL(CAST(note AS NVARCHAR(255)), '')))) AS note
    FROM dbo.V_EZPASS_TAG WITH (NOLOCK)
    WHERE ez_pass_tag IS NOT NULL
    GROUP BY LTRIM(RTRIM(CAST(ez_pass_tag AS NVARCHAR(50))))
)
SELECT
    LTRIM(RTRIM(CAST(tr.TAG AS NVARCHAR(50)))) AS tag,
    ISNULL(tm.note, '') AS tag_note,
    ISNULL(tr.TOLL, 0) AS toll_amount,
    tr.TRANDATE AS tran_datetime,
    CAST(tr.[post date] AS date) AS post_date
FROM dbo.v_ez_tran10 tr WITH (NOLOCK)
LEFT JOIN tag_map tm
    ON LTRIM(RTRIM(CAST(tr.TAG AS NVARCHAR(50)))) = tm.ez_pass_tag
WHERE tr.[post date] >= DATEADD(day, -?, GETDATE())
  AND tr.assigndate IS NULL
  AND ISNULL(tr.TOLL, 0) > 0
""".strip()

SQL_PARTS_ORDER_LINES_BOUNDS = """
SELECT
    MIN(ORDERDETAILID),
    MAX(ORDERDETAILID)
FROM dbo.ORDERDETAIL WITH (NOLOCK)
""".strip()

_SQL_PARTS_ORDER_LINES_SELECT = """
SELECT
    od.ORDERDETAILID,
    od.ORDERID,
    od.INVENTORYID,
    LTRIM(RTRIM(ISNULL(CAST(i.INVENTORY AS NVARCHAR(255)), ''))) AS inventory_desc,
    ISNULL(od.PRICE, 0) AS raw_price,
    ISNULL(od.NETPRICE, 0) AS net_price,
    ISNULL(od.QUANTITY, 0) AS quantity,
    ISNULL(od.AMOUNT, 0) AS amount,
    ISNULL(od.TAX, 0) AS tax,
    ISNULL(od.TOTAL, 0) AS total,
    LTRIM(RTRIM(ISNULL(CAST(od.memo AS NVARCHAR(500)), ''))) AS memo,
    o.VENDOR_ID,
    LTRIM(RTRIM(ISNULL(CAST(v.VENDOR_NAME AS NVARCHAR(120)), ''))) AS vendor_name,
    LTRIM(RTRIM(ISNULL(CAST(o.VENDOR_INV AS NVARCHAR(80)), ''))) AS vendor_inv,
    o.ORDERDATE,
    o.CLOSE_DATE,
    o.ORDERSTATUSID,
    o.VINID,
    o.TAXIID,
    o.DRIVERID,
    o.DRPAYMENTID,
    LTRIM(RTRIM(ISNULL(CAST(veh.VIN AS NVARCHAR(50)), ''))) AS vin,
    veh.MAKEID,
    veh.MAKEYEAR,
    LTRIM(RTRIM(ISNULL(CAST(veh.CAB_NUMBER AS NVARCHAR(30)), ''))) AS cab_number,
    ISNULL(veh.WAVAccessible, 0) AS wav_accessible
FROM dbo.ORDERDETAIL od WITH (NOLOCK)
JOIN dbo.INVENTORY i WITH (NOLOCK) ON i.INVENTORYID = od.INVENTORYID
JOIN dbo.ORDERS o WITH (NOLOCK) ON o.ORDERID = od.ORDERID
JOIN dbo.DIC_VENDOR v WITH (NOLOCK) ON v.VENDOR_ID = o.VENDOR_ID
LEFT JOIN dbo.VEHICLES veh WITH (NOLOCK) ON veh.VINID = o.VINID
""".strip()

SQL_PARTS_ORDER_LINES_CHUNK = (
    f"{_SQL_PARTS_ORDER_LINES_SELECT}\n"
    "WHERE od.ORDERDETAILID BETWEEN ? AND ?"
)

SQL_PARTS_ORDER_LINES_INCREMENTAL = (
    f"{_SQL_PARTS_ORDER_LINES_SELECT}\n"
    "WHERE o.ORDERSTATUSID = 0\n"
    "   OR o.ORDERDATE >= DATEADD(day, -?, CAST(GETDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date))\n"
    "   OR o.CLOSE_DATE >= DATEADD(day, -?, CAST(GETDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date))"
)

SQL_EXPTYPES = """
SELECT
    ExpenseTypeID,
    LTRIM(RTRIM(ISNULL(CAST(ExpenseType AS NVARCHAR(100)), ''))) AS expense_type,
    ord,
    PAYORDER,
    ISNULL(IsDeleted, 0) AS is_deleted,
    Receipt,
    ordMedLease
FROM dbo.EXPTYPE WITH (NOLOCK)
""".strip()

SQL_STATEMENTS_RECEIPTS = """
SELECT
    RECEIPTID,
    RECEIPTDATE,
    ISNULL(DRIVERID, 0) AS driver_id,
    ISNULL(TAXIID, 0) AS taxi_id,
    LTRIM(RTRIM(ISNULL(CAST(BATCH AS NVARCHAR(50)), ''))) AS batch,
    ISNULL(BALANCE, 0) AS balance,
    ISNULL(PAYMENT, 0) AS payment,
    ISNULL(LOAN_BALANCE, 0) AS loan_balance,
    ISNULL(ARCH, 0) AS arch,
    EMAIL_DATE
FROM dbo.RECEIPT WITH (NOLOCK)
WHERE RECEIPTDATE >= DATEADD(day, -?, CAST(GETDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date))
""".strip()

# Fetch 1 immediately preceding receipt prior to the window per DRIVERID ONLY across all history
# so cab swaps (different TAXIID) still carry forward the driver's true prior statement balance.
SQL_STATEMENTS_PRIOR_BOUNDARY = """
WITH window_drivers AS (
    SELECT
        ISNULL(DRIVERID, 0) AS driver_id,
        MIN(RECEIPTID) AS first_receipt_id
    FROM dbo.RECEIPT WITH (NOLOCK)
    WHERE RECEIPTDATE >= DATEADD(day, -?, CAST(GETDATE() AT TIME ZONE 'UTC' AT TIME ZONE 'Eastern Standard Time' AS date))
      AND ISNULL(DRIVERID, 0) > 0
    GROUP BY ISNULL(DRIVERID, 0)
),
prior_ranked AS (
    SELECT
        r.RECEIPTID,
        r.RECEIPTDATE,
        ISNULL(r.DRIVERID, 0) AS driver_id,
        ISNULL(r.TAXIID, 0) AS taxi_id,
        LTRIM(RTRIM(ISNULL(CAST(r.BATCH AS NVARCHAR(50)), ''))) AS batch,
        ISNULL(r.BALANCE, 0) AS balance,
        ISNULL(r.PAYMENT, 0) AS payment,
        ISNULL(r.LOAN_BALANCE, 0) AS loan_balance,
        ISNULL(r.ARCH, 0) AS arch,
        r.EMAIL_DATE,
        ROW_NUMBER() OVER (
            PARTITION BY ISNULL(r.DRIVERID, 0)
            ORDER BY r.RECEIPTID DESC
        ) AS rn
    FROM dbo.RECEIPT r WITH (NOLOCK)
    JOIN window_drivers wd
      ON ISNULL(r.DRIVERID, 0) = wd.driver_id
    WHERE r.RECEIPTID < wd.first_receipt_id
)
SELECT
    RECEIPTID,
    RECEIPTDATE,
    driver_id,
    taxi_id,
    batch,
    balance,
    payment,
    loan_balance,
    arch,
    EMAIL_DATE
FROM prior_ranked
WHERE rn = 1
""".strip()

SQL_STATEMENTS_RECEIPT_DETAILS_BASE = """
SELECT
    rd.RECEIPTPAYMENTID,
    rd.RECEIPTID,
    rd.PAYMENTTYPE,
    LTRIM(RTRIM(ISNULL(CAST(pt.PaymentType AS NVARCHAR(100)), ''))) AS payment_type_name,
    ISNULL(rd.AMOUNT, 0) AS amount,
    LTRIM(RTRIM(ISNULL(CAST(rd.CHECKNUM AS NVARCHAR(60)), ''))) AS check_num,
    rd.CHECKDATE,
    LTRIM(RTRIM(ISNULL(CAST(rd.DCBATCH AS NVARCHAR(60)), ''))) AS dc_batch,
    ab.DATED AS ach_batch_date,
    LTRIM(RTRIM(ISNULL(CAST(ab.STATUS AS NVARCHAR(60)), ''))) AS ach_status,
    rd.DRIVERID,
    LTRIM(RTRIM(ISNULL(CAST(rd.Memo AS NVARCHAR(500)), ''))) AS memo
FROM dbo.RECEIPT_DETAIL rd WITH (NOLOCK)
LEFT JOIN dbo.PAYMENT_TYPE pt WITH (NOLOCK) ON pt.PaymentTypeID = rd.PAYMENTTYPE
LEFT JOIN dbo.ACH_DBATCH ab WITH (NOLOCK) ON rd.DCBATCH = ab.ACH_BATCH
WHERE rd.RECEIPTID IN ({placeholders})
""".strip()

SQL_STATEMENTS_RECEIPT_BALANCES_BASE = """
SELECT
    RECEIPTBALID,
    RECEIPTID,
    ISNULL(EXPTTYPEID, 0) AS exp_type_id,
    ISNULL(BALANCE, 0) AS balance
FROM dbo.RECEIPT_BALANCE WITH (NOLOCK)
WHERE RECEIPTID IN ({placeholders})
""".strip()

SQL_STATEMENTS_RECEIPT_LOANS_BASE = """
SELECT
    RECEIPT_LOAN,
    RECEIPTID,
    ISNULL(ExpenseTypeID, 0) AS expense_type_id,
    ISNULL(AMOUNT, 0) AS amount,
    DATEFROM,
    DATETO,
    ISNULL(TOTAL_AMOUNT, 0) AS total_amount,
    ISNULL(AMOUNT_LEFT, 0) AS amount_left,
    LTRIM(RTRIM(ISNULL(CAST(NOTE AS NVARCHAR(500)), ''))) AS note
FROM dbo.RECEIPT_LOAN WITH (NOLOCK)
WHERE RECEIPTID IN ({placeholders})
""".strip()

SQL_STATEMENTS_DRIVER_PAYMENTS_BASE = """
SELECT
    DRPAYMENTID,
    RECEIPTID,
    ISNULL(DRIVERID, 0) AS driver_id,
    DRPAYMENTDATE,
    ISNULL(EXPTYPE, 0) AS exptype,
    ISNULL(CREDIT, 0) AS credit,
    ISNULL(DEBIT, 0) AS debit,
    ISNULL(PAYMENT, 0) AS payment,
    LTRIM(RTRIM(ISNULL(CAST(NOTE AS NVARCHAR(500)), ''))) AS note
FROM dbo.DRIVERPAYMENT WITH (NOLOCK)
WHERE RECEIPTID IN ({placeholders})
""".strip()

SQL_STATEMENTS_CC_TRANS_BASE = """
SELECT
    CC_DR_TRANID,
    DRPAYMENTID,
    TRDATE,
    LTRIM(RTRIM(ISNULL(CAST(CRNUMBER AS NVARCHAR(60)), ''))) AS cr_number,
    LTRIM(RTRIM(ISNULL(CAST(CABNUM AS NVARCHAR(30)), ''))) AS cab_num,
    LTRIM(RTRIM(ISNULL(CAST(NOTE AS NVARCHAR(500)), ''))) AS note,
    ISNULL(AMOUNT, 0) AS amount,
    ISNULL(DRPAIDAMOUNT, 0) AS dr_paid_amount,
    ISNULL(TOLLS, 0) AS tolls,
    ISNULL(DRIVERID, 0) AS driver_id,
    ISNULL(TAXIID, 0) AS taxi_id,
    CCTYPEID,
    UPPER(LTRIM(RTRIM(ISNULL(CAST(DRPROFLIC AS NVARCHAR(40)), '')))) AS dr_prof_lic,
    LTRIM(RTRIM(ISNULL(CAST(TRIPNUM AS NVARCHAR(60)), ''))) AS trip_num,
    LTRIM(RTRIM(ISNULL(CAST(APPCODE AS NVARCHAR(40)), ''))) AS app_code,
    ISNULL(EHAIL, 0) AS ehail,
    LTRIM(RTRIM(ISNULL(CAST(EHAILNAME AS NVARCHAR(60)), ''))) AS ehail_name,
    ISNULL(TAX, 0) AS tax,
    ISNULL(COMM, 0) AS comm
FROM dbo.CC_DR_TRAN WITH (NOLOCK)
WHERE DRPAYMENTID IN ({placeholders})
""".strip()

SQL_STATEMENTS_TRIP_SUMMARY_BASE = """
SELECT
    DRPAYMENTID,
    ISNULL(DRIVERID, 0) AS driver_id,
    UPPER(LTRIM(RTRIM(ISNULL(CAST(DRIVERLIC AS NVARCHAR(40)), '')))) AS driver_lic,
    COUNT(1) AS total_trip_count,
    SUM(CASE WHEN TYPE = 0 THEN 1 ELSE 0 END) AS cash_trip_count,
    SUM(CASE WHEN TYPE = 0 THEN ISNULL(AMOUNT, 0) ELSE 0 END) AS cash_total,
    SUM(ISNULL(TAX, 0)) AS mta_tax,
    SUM(ISNULL(IM_SUR, 0)) AS imp_surcharge,
    SUM(ISNULL(HEALTH, 0)) AS congestion_surcharge,
    SUM(ISNULL(CongRelief, 0)) AS crz_fee,
    SUM(ISNULL(airportFee, 0)) AS airport_fee,
    MIN(PICKTIME) AS min_pick_time,
    MAX(DROPTIME) AS max_drop_time
FROM dbo.TRIPDATA WITH (NOLOCK)
WHERE DRPAYMENTID IN ({placeholders})
GROUP BY
    DRPAYMENTID,
    ISNULL(DRIVERID, 0),
    UPPER(LTRIM(RTRIM(ISNULL(CAST(DRIVERLIC AS NVARCHAR(40)), ''))))
""".strip()

SQL_STATEMENTS_TRIPS_BASE = """
SELECT
    TRIPLOGID,
    DRPAYMENTID,
    ISNULL(DRIVERID, 0) AS driver_id,
    UPPER(LTRIM(RTRIM(ISNULL(CAST(DRIVERLIC AS NVARCHAR(40)), '')))) AS driver_lic,
    TRIPNUM,
    ISNULL(TYPE, 0) AS trip_type,
    PICKTIME,
    DROPTIME,
    ISNULL(FARE, 0) AS fare,
    ISNULL(TIPS, 0) AS tips,
    ISNULL(TOLLS, 0) AS tolls,
    ISNULL(TAX, 0) AS mta_tax,
    ISNULL(IM_SUR, 0) AS imp_surcharge,
    ISNULL(HEALTH, 0) AS congestion_surcharge,
    ISNULL(CongRelief, 0) AS crz_fee,
    ISNULL(airportFee, 0) AS airport_fee,
    ISNULL(AMOUNT, 0) AS amount
FROM dbo.TRIPDATA WITH (NOLOCK)
WHERE DRPAYMENTID IN ({placeholders})
""".strip()

SQL_STATEMENTS_EZPASS_BASE = """
SELECT
    EZPASSTRANID,
    DRPAYMENTID,
    TRANDATE,
    LTRIM(RTRIM(ISNULL(CAST(TAG AS NVARCHAR(50)), ''))) AS tag,
    LTRIM(RTRIM(ISNULL(CAST([Exit Lane] AS NVARCHAR(60)), ''))) AS exit_lane,
    LTRIM(RTRIM(ISNULL(CAST([Exit Plaza] AS NVARCHAR(120)), ''))) AS exit_plaza,
    ISNULL(TOLL, 0) AS toll,
    ISNULL(DriverID, 0) AS driver_id,
    ISNULL(TaxiID, 0) AS taxi_id,
    UPPER(LTRIM(RTRIM(ISNULL(CAST(DRIVER_LIC AS NVARCHAR(40)), '')))) AS driver_lic,
    ISNULL(EZPASS_COM, 0) AS ezpass_com
FROM dbo.EZPASS_TRAN WITH (NOLOCK)
WHERE DRPAYMENTID IN ({placeholders})
""".strip()

SQL_STATEMENTS_TICKETS_BASE = """
SELECT
    t.TICKETID,
    t.DRPAYMENTID,
    t.TICKETDATE,
    LTRIM(RTRIM(ISNULL(CAST(t.TICKETNUM AS NVARCHAR(60)), ''))) AS ticket_num,
    ISNULL(t.AMOUNT, 0) AS amount,
    ISNULL(t.DRIVERID, 0) AS driver_id,
    ISNULL(t.TAXIID, 0) AS taxi_id,
    UPPER(LTRIM(RTRIM(ISNULL(CAST(t.DRIVER_LIC AS NVARCHAR(40)), '')))) AS driver_lic,
    t.TICKETREASONID,
    LTRIM(RTRIM(ISNULL(CAST(tr.TICKETREASON AS NVARCHAR(150)), ''))) AS ticket_reason,
    LTRIM(RTRIM(ISNULL(CAST(t.NOTE AS NVARCHAR(500)), ''))) AS note,
    ISNULL(t.TICKET_COM, 0) AS ticket_com
FROM dbo.TICKETS t WITH (NOLOCK)
LEFT JOIN dbo.TICKET_REASON tr WITH (NOLOCK) ON tr.TICKETREASONID = t.TICKETREASONID
WHERE t.DRPAYMENTID IN ({placeholders})
""".strip()

ALL_SYNC_QUERIES = {
    "pos_owners": SQL_OWNERS,
    "pos_medallions": SQL_MEDALLIONS,
    "pos_drivers": SQL_DRIVERS,
    "pos_driver_presets": SQL_DRIVER_PRESETS,
    "pos_savings_transactions": SQL_SAVINGS_TRANSACTIONS,
    "pos_driver_balances": SQL_DRIVER_BALANCES,
    "pos_driver_live_metrics": SQL_DRIVER_LIVE_METRICS,
    "pos_driver_lease_cards": SQL_DRIVER_LEASE_CARDS,
    "pos_receipt_headers": SQL_RECEIPT_HEADERS,
    "pos_receipt_expenses_chunk": SQL_RECEIPT_EXPENSES_CHUNK,
    "pos_weekly_fares": SQL_WEEKLY_FARES,
    "pos_weekly_fares_range": SQL_WEEKLY_FARES_RANGE,
    "pos_accidents": SQL_ACCIDENTS,
    "pos_unassigned_tolls": SQL_UNASSIGNED_TOLLS,
    "pos_parts_order_lines_bounds": SQL_PARTS_ORDER_LINES_BOUNDS,
    "pos_parts_order_lines_chunk": SQL_PARTS_ORDER_LINES_CHUNK,
    "pos_parts_order_lines_incremental": SQL_PARTS_ORDER_LINES_INCREMENTAL,
    "pos_exptypes": SQL_EXPTYPES,
    "pos_receipts": SQL_STATEMENTS_RECEIPTS,
    "pos_receipts_prior_boundary": SQL_STATEMENTS_PRIOR_BOUNDARY,
    "pos_receipt_details": SQL_STATEMENTS_RECEIPT_DETAILS_BASE,
    "pos_receipt_balances": SQL_STATEMENTS_RECEIPT_BALANCES_BASE,
    "pos_receipt_loans": SQL_STATEMENTS_RECEIPT_LOANS_BASE,
    "pos_receipt_driver_payments": SQL_STATEMENTS_DRIVER_PAYMENTS_BASE,
    "pos_receipt_cc_trans": SQL_STATEMENTS_CC_TRANS_BASE,
    "pos_receipt_trip_summary": SQL_STATEMENTS_TRIP_SUMMARY_BASE,
    "pos_receipt_trips": SQL_STATEMENTS_TRIPS_BASE,
    "pos_receipt_ezpass": SQL_STATEMENTS_EZPASS_BASE,
    "pos_receipt_tickets": SQL_STATEMENTS_TICKETS_BASE,
}

DDL_ENSURE_SAVINGS_TRANSACTIONS = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_savings_transactions (
    id BIGSERIAL PRIMARY KEY,
    driver_id INTEGER NOT NULL,
    transaction_date TIMESTAMP NOT NULL,
    amount NUMERIC(12, 2) NOT NULL,
    receipt_id VARCHAR(50),
    driver_name VARCHAR(100),
    hack_license VARCHAR(20),
    synced_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_savings_tx_hack_license
    ON pos_mirror.pos_savings_transactions (hack_license);
CREATE INDEX IF NOT EXISTS idx_pos_savings_tx_driver_id
    ON pos_mirror.pos_savings_transactions (driver_id);
CREATE INDEX IF NOT EXISTS idx_pos_savings_tx_transaction_date
    ON pos_mirror.pos_savings_transactions (transaction_date);
"""

DDL_ENSURE_DRIVER_BALANCES = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_driver_balances (
    id BIGSERIAL PRIMARY KEY,
    balance_date DATE NOT NULL,
    medallion_no VARCHAR(20),
    driver_name VARCHAR(150),
    hack_license VARCHAR(40),
    balance NUMERIC(12, 2) NOT NULL,
    lease_type VARCHAR(30),
    synced_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_driver_balances_hack_license
    ON pos_mirror.pos_driver_balances (hack_license);
CREATE INDEX IF NOT EXISTS idx_pos_driver_balances_medallion_no
    ON pos_mirror.pos_driver_balances (medallion_no);
"""

DDL_ENSURE_DRIVER_LIVE_METRICS = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_driver_live_metrics (
    hack_license VARCHAR(40) PRIMARY KEY,
    medallion_no VARCHAR(20),
    cc_unsettled_7d NUMERIC(12, 2) NOT NULL DEFAULT 0,
    installments_remaining NUMERIC(12, 2) NOT NULL DEFAULT 0,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);
"""

DDL_ENSURE_MEDALLION_INSPECTION_COLUMNS = """
ALTER TABLE pos_mirror.pos_medallions
    ADD COLUMN IF NOT EXISTS tlc_inspection TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS mile_run DATE,
    ADD COLUMN IF NOT EXISTS state_inspection DATE,
    ADD COLUMN IF NOT EXISTS tlc_inspection_date DATE,
    ADD COLUMN IF NOT EXISTS mile_run_date DATE,
    ADD COLUMN IF NOT EXISTS state_inspection_date DATE,
    ADD COLUMN IF NOT EXISTS date_hire TIMESTAMPTZ;
"""

DDL_ENSURE_DRIVER_LEASE_CARDS = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_driver_lease_cards (
    id BIGSERIAL PRIMARY KEY,
    medallion_no VARCHAR(30) NOT NULL,
    hack_license VARCHAR(50) NOT NULL,
    driver_name VARCHAR(150),
    dr_lic VARCHAR(60),
    card_dated TIMESTAMP,
    status_id INTEGER,
    synced_at TIMESTAMPTZ DEFAULT NOW(),
    CONSTRAINT uq_pos_driver_lease_cards_med_hack UNIQUE (medallion_no, hack_license)
);
CREATE INDEX IF NOT EXISTS idx_pos_driver_lease_cards_medallion_no
    ON pos_mirror.pos_driver_lease_cards (medallion_no);
CREATE INDEX IF NOT EXISTS idx_pos_driver_lease_cards_hack_license
    ON pos_mirror.pos_driver_lease_cards (hack_license);
"""

DDL_ENSURE_RECEIPT_SUMMARIES = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_summaries (
    receipt_id BIGINT PRIMARY KEY,
    receipt_date DATE NOT NULL,
    medallion_no VARCHAR(20) NOT NULL DEFAULT '',
    hack_license VARCHAR(50) NOT NULL DEFAULT '',
    driver_name VARCHAR(150) NOT NULL DEFAULT '',
    payment_amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    cc_card_amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    medallion_lease_amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    ez_pass_amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    ticket_amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    savings_amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_summaries_date
    ON pos_mirror.pos_receipt_summaries (receipt_date);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_summaries_medallion
    ON pos_mirror.pos_receipt_summaries (medallion_no);
"""

DDL_ENSURE_WEEKLY_FARES = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_weekly_fares (
    week_end DATE PRIMARY KEY,
    medallions_running INTEGER NOT NULL DEFAULT 0,
    drivers INTEGER NOT NULL DEFAULT 0,
    trips INTEGER NOT NULL DEFAULT 0,
    total_amount NUMERIC(14, 2) NOT NULL DEFAULT 0.00,
    avg_total_fares NUMERIC(12, 4) NOT NULL DEFAULT 0.0000,
    synced_at TIMESTAMPTZ DEFAULT NOW()
);
"""

DDL_ENSURE_ACCIDENTS = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_accidents (
    accident_id BIGINT PRIMARY KEY,
    accident_datetime TIMESTAMPTZ NOT NULL,
    accident_date DATE NOT NULL,
    medallion_no VARCHAR(20) NOT NULL DEFAULT '',
    driver_hack VARCHAR(40) NOT NULL DEFAULT '',
    driver_name VARCHAR(150) NOT NULL DEFAULT '',
    status_set SMALLINT,
    accident_status VARCHAR(24) NOT NULL DEFAULT 'NO_CLAIM',
    incident_type VARCHAR(120) NOT NULL DEFAULT '',
    secondary_note VARCHAR(255) NOT NULL DEFAULT '',
    location VARCHAR(200) NOT NULL DEFAULT '',
    narrative TEXT NOT NULL DEFAULT '',
    police_report BOOLEAN NOT NULL DEFAULT FALSE,
    injured_count SMALLINT NOT NULL DEFAULT 0,
    approved_by VARCHAR(100) NOT NULL DEFAULT '',
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_accidents_date
    ON pos_mirror.pos_accidents (accident_date);
CREATE INDEX IF NOT EXISTS idx_pos_accidents_medallion
    ON pos_mirror.pos_accidents (medallion_no);
CREATE INDEX IF NOT EXISTS idx_pos_accidents_driver_hack
    ON pos_mirror.pos_accidents (driver_hack);
"""

DDL_ENSURE_UNASSIGNED_TOLLS = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_unassigned_tolls (
    toll_key VARCHAR(64) PRIMARY KEY,
    tag VARCHAR(40) NOT NULL,
    tag_note VARCHAR(255) NOT NULL DEFAULT '',
    toll_amount NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    tran_datetime TIMESTAMPTZ NOT NULL,
    post_date DATE NOT NULL,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_unassigned_tolls_post_date
    ON pos_mirror.pos_unassigned_tolls (post_date);
CREATE INDEX IF NOT EXISTS idx_pos_unassigned_tolls_tag
    ON pos_mirror.pos_unassigned_tolls (tag);
CREATE INDEX IF NOT EXISTS idx_pos_unassigned_tolls_tran_datetime
    ON pos_mirror.pos_unassigned_tolls (tran_datetime);
"""

DDL_ENSURE_PARTS_ORDER_LINES = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_parts_order_lines (
    order_detail_id BIGINT PRIMARY KEY,
    order_id BIGINT NOT NULL,
    inventory_id BIGINT NOT NULL,
    inventory_desc VARCHAR(255) NOT NULL DEFAULT '',
    raw_price NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    net_price NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    quantity NUMERIC(14, 4) NOT NULL DEFAULT 0.0000,
    amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    tax NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    total NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    memo VARCHAR(500) NOT NULL DEFAULT '',
    vendor_id INTEGER NOT NULL DEFAULT 0,
    vendor_name VARCHAR(120) NOT NULL DEFAULT '',
    vendor_inv VARCHAR(80) NOT NULL DEFAULT '',
    order_date TIMESTAMPTZ,
    close_date TIMESTAMPTZ,
    effective_date DATE,
    order_status_id SMALLINT,
    vin_id INTEGER,
    taxi_id INTEGER,
    driver_id INTEGER,
    dr_payment_id BIGINT,
    vin VARCHAR(50) NOT NULL DEFAULT '',
    make_id INTEGER,
    make_year SMALLINT,
    cab_number VARCHAR(30) NOT NULL DEFAULT '',
    wav_accessible BOOLEAN NOT NULL DEFAULT FALSE,
    platform_code VARCHAR(16) NOT NULL DEFAULT 'OTHER',
    is_internal_qml BOOLEAN NOT NULL DEFAULT FALSE,
    is_driver_charged BOOLEAN NOT NULL DEFAULT FALSE,
    effective_subtotal NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    effective_unit_price NUMERIC(12, 4),
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_parts_effective_date
    ON pos_mirror.pos_parts_order_lines (effective_date);
CREATE INDEX IF NOT EXISTS idx_pos_parts_vendor_date
    ON pos_mirror.pos_parts_order_lines (vendor_id, effective_date);
CREATE INDEX IF NOT EXISTS idx_pos_parts_inventory_date
    ON pos_mirror.pos_parts_order_lines (inventory_id, effective_date);
CREATE INDEX IF NOT EXISTS idx_pos_parts_vin_inv_date
    ON pos_mirror.pos_parts_order_lines (vin_id, inventory_id, effective_date);
CREATE INDEX IF NOT EXISTS idx_pos_parts_vendor_inv
    ON pos_mirror.pos_parts_order_lines (vendor_id, vendor_inv);
"""

DDL_ENSURE_STATEMENT_TABLES = """
CREATE TABLE IF NOT EXISTS pos_mirror.pos_exptypes (
    expense_type_id INTEGER PRIMARY KEY,
    expense_type VARCHAR(100) NOT NULL DEFAULT '',
    ord INTEGER,
    pay_order INTEGER,
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
    receipt SMALLINT,
    ord_med_lease INTEGER,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipts (
    receipt_id BIGINT PRIMARY KEY,
    receipt_date TIMESTAMPTZ NOT NULL,
    receipt_day DATE NOT NULL,
    driver_id INTEGER NOT NULL DEFAULT 0,
    taxi_id INTEGER NOT NULL DEFAULT 0,
    batch VARCHAR(50) NOT NULL DEFAULT '',
    balance NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    payment NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    loan_balance NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    arch BOOLEAN NOT NULL DEFAULT FALSE,
    email_date TIMESTAMPTZ,
    is_boundary_only BOOLEAN NOT NULL DEFAULT FALSE,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_receipts_day
    ON pos_mirror.pos_receipts (receipt_day);
CREATE INDEX IF NOT EXISTS idx_pos_receipts_taxi_driver_date
    ON pos_mirror.pos_receipts (taxi_id, driver_id, receipt_date DESC, receipt_id DESC);

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_details (
    receipt_payment_id BIGINT PRIMARY KEY,
    receipt_id BIGINT NOT NULL,
    payment_type_id INTEGER,
    payment_type_name VARCHAR(100) NOT NULL DEFAULT '',
    amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    check_num VARCHAR(60) NOT NULL DEFAULT '',
    check_date TIMESTAMPTZ,
    dc_batch VARCHAR(60) NOT NULL DEFAULT '',
    ach_batch_date TIMESTAMPTZ,
    ach_status VARCHAR(60) NOT NULL DEFAULT '',
    driver_id INTEGER,
    memo VARCHAR(500) NOT NULL DEFAULT '',
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_details_receipt_id
    ON pos_mirror.pos_receipt_details (receipt_id);

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_balances (
    receipt_bal_id BIGINT PRIMARY KEY,
    receipt_id BIGINT NOT NULL,
    exp_type_id INTEGER NOT NULL DEFAULT 0,
    balance NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_balances_receipt_id
    ON pos_mirror.pos_receipt_balances (receipt_id);

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_loans (
    receipt_loan_id BIGINT PRIMARY KEY,
    receipt_id BIGINT NOT NULL,
    expense_type_id INTEGER NOT NULL DEFAULT 0,
    amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    date_from TIMESTAMPTZ,
    date_to TIMESTAMPTZ,
    total_amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    amount_left NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    note VARCHAR(500) NOT NULL DEFAULT '',
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_loans_receipt_id
    ON pos_mirror.pos_receipt_loans (receipt_id);

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_driver_payments (
    dr_payment_id BIGINT PRIMARY KEY,
    receipt_id BIGINT NOT NULL,
    driver_id INTEGER NOT NULL DEFAULT 0,
    dr_payment_date TIMESTAMPTZ,
    exptype INTEGER NOT NULL DEFAULT 0,
    credit NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    debit NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    payment NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    note VARCHAR(500) NOT NULL DEFAULT '',
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_dp_receipt_id
    ON pos_mirror.pos_receipt_driver_payments (receipt_id);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_dp_receipt_exp
    ON pos_mirror.pos_receipt_driver_payments (receipt_id, exptype);

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_cc_trans (
    cc_dr_tran_id BIGINT PRIMARY KEY,
    dr_payment_id BIGINT NOT NULL,
    receipt_id BIGINT NOT NULL DEFAULT 0,
    tr_date TIMESTAMPTZ,
    cr_number VARCHAR(60) NOT NULL DEFAULT '',
    cab_num VARCHAR(30) NOT NULL DEFAULT '',
    note VARCHAR(500) NOT NULL DEFAULT '',
    amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    dr_paid_amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    tolls NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    driver_id INTEGER NOT NULL DEFAULT 0,
    taxi_id INTEGER NOT NULL DEFAULT 0,
    cctype_id INTEGER,
    dr_prof_lic VARCHAR(40) NOT NULL DEFAULT '',
    trip_num VARCHAR(60) NOT NULL DEFAULT '',
    app_code VARCHAR(40) NOT NULL DEFAULT '',
    ehail BOOLEAN NOT NULL DEFAULT FALSE,
    ehail_name VARCHAR(60) NOT NULL DEFAULT '',
    tax NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    comm NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_cc_receipt_id
    ON pos_mirror.pos_receipt_cc_trans (receipt_id);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_cc_dr_payment_id
    ON pos_mirror.pos_receipt_cc_trans (dr_payment_id);

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_trip_summary (
    summary_key VARCHAR(64) PRIMARY KEY,
    receipt_id BIGINT NOT NULL DEFAULT 0,
    dr_payment_id BIGINT NOT NULL,
    driver_id INTEGER NOT NULL DEFAULT 0,
    driver_lic VARCHAR(40) NOT NULL DEFAULT '',
    total_trip_count INTEGER NOT NULL DEFAULT 0,
    cash_trip_count INTEGER NOT NULL DEFAULT 0,
    cash_total NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    mta_tax NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    imp_surcharge NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    congestion_surcharge NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    crz_fee NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    airport_fee NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    min_pick_time TIMESTAMPTZ,
    max_drop_time TIMESTAMPTZ,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_trip_summary_receipt_id
    ON pos_mirror.pos_receipt_trip_summary (receipt_id);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_trip_summary_dr_payment_id
    ON pos_mirror.pos_receipt_trip_summary (dr_payment_id);

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_trips (
    triplog_id BIGINT PRIMARY KEY,
    receipt_id BIGINT NOT NULL DEFAULT 0,
    dr_payment_id BIGINT NOT NULL,
    driver_id INTEGER NOT NULL DEFAULT 0,
    driver_lic VARCHAR(40) NOT NULL DEFAULT '',
    trip_num BIGINT,
    trip_type SMALLINT NOT NULL DEFAULT 0,
    drop_time TIMESTAMPTZ,
    fare NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    tips NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    tolls NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    mta_tax NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    imp_surcharge NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    congestion_surcharge NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    crz_fee NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    airport_fee NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_trips_receipt_drop
    ON pos_mirror.pos_receipt_trips (receipt_id, drop_time);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_trips_dr_payment_id
    ON pos_mirror.pos_receipt_trips (dr_payment_id);
GRANT SELECT ON pos_mirror.pos_receipt_trips TO web_app;

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_ezpass (
    ezpass_tran_id BIGINT PRIMARY KEY,
    dr_payment_id BIGINT NOT NULL,
    receipt_id BIGINT NOT NULL DEFAULT 0,
    tran_date TIMESTAMPTZ,
    tag VARCHAR(50) NOT NULL DEFAULT '',
    exit_lane VARCHAR(60) NOT NULL DEFAULT '',
    exit_plaza VARCHAR(120) NOT NULL DEFAULT '',
    toll NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    ezpass_com NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    driver_id INTEGER NOT NULL DEFAULT 0,
    taxi_id INTEGER NOT NULL DEFAULT 0,
    driver_lic VARCHAR(40) NOT NULL DEFAULT '',
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE pos_mirror.pos_receipt_ezpass
    ADD COLUMN IF NOT EXISTS ezpass_com NUMERIC(12, 2) NOT NULL DEFAULT 0.00;
CREATE INDEX IF NOT EXISTS idx_pos_receipt_ezpass_receipt_id
    ON pos_mirror.pos_receipt_ezpass (receipt_id);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_ezpass_dr_payment_id
    ON pos_mirror.pos_receipt_ezpass (dr_payment_id);

CREATE TABLE IF NOT EXISTS pos_mirror.pos_receipt_tickets (
    ticket_id BIGINT PRIMARY KEY,
    dr_payment_id BIGINT NOT NULL,
    receipt_id BIGINT NOT NULL DEFAULT 0,
    ticket_date TIMESTAMPTZ,
    ticket_num VARCHAR(60) NOT NULL DEFAULT '',
    amount NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    ticket_com NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    driver_id INTEGER NOT NULL DEFAULT 0,
    taxi_id INTEGER NOT NULL DEFAULT 0,
    driver_lic VARCHAR(40) NOT NULL DEFAULT '',
    ticket_reason_id INTEGER,
    ticket_reason VARCHAR(150) NOT NULL DEFAULT '',
    note VARCHAR(500) NOT NULL DEFAULT '',
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE pos_mirror.pos_receipt_tickets
    ADD COLUMN IF NOT EXISTS ticket_com NUMERIC(12, 2) NOT NULL DEFAULT 0.00;
CREATE INDEX IF NOT EXISTS idx_pos_receipt_tickets_receipt_id
    ON pos_mirror.pos_receipt_tickets (receipt_id);
CREATE INDEX IF NOT EXISTS idx_pos_receipt_tickets_dr_payment_id
    ON pos_mirror.pos_receipt_tickets (dr_payment_id);
"""


# ============================================================================
# Type & Whitespace Normalization Helpers
# ============================================================================

def _clean_str(value: Any, max_len: int | None = None, *, default: str | None = None) -> str | None:
    if value is None:
        return default
    cleaned = str(value).strip()
    if not cleaned:
        return default
    if max_len is not None and len(cleaned) > max_len:
        cleaned = cleaned[:max_len]
    return cleaned


def _clean_int(value: Any, *, default: int | None = None) -> int | None:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_decimal(value: Any, *, default: Decimal | None = None) -> Decimal | None:
    if value is None or value == "":
        return default
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return default


def _clean_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return bool(value)
    text = str(value).strip().lower()
    if text in ("1", "true", "t", "yes", "y"):
        return True
    if text in ("0", "false", "f", "no", "n", ""):
        return False
    return default


def normalize_owner_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),                                   # owner_id
        _clean_str(vals[1], 50, default="UNKNOWN") or "UNKNOWN",  # owner_name (NOT NULL)
        _clean_str(vals[2], 30),                               # officer_name
        _clean_int(vals[3]),                                   # status_id
        _clean_str(vals[4], 15, default="UNKNOWN") or "UNKNOWN",  # status (NOT NULL)
        _clean_int(vals[5], default=0),                        # tco
        _clean_str(vals[6], 150),                              # corp_email
        _clean_str(vals[7], 15),                               # cell_phone
        _clean_str(vals[8], 15),                               # phone
        _clean_str(vals[9], 50),                               # address
        _clean_str(vals[10], 25),                              # city
        _clean_str(vals[11], 2),                               # state
        _clean_str(vals[12], 5),                               # zip
        _clean_str(vals[13], 8),                               # a_num
        _clean_bool(vals[14], default=False),                  # sms_enabled
        vals[15],                                              # date_hire
        vals[16],                                              # pos_exp_date
        _clean_str(vals[17]),                                  # pos_note
    )


def _attach_eastern_tz(value: Any) -> datetime | None:
    """Attach America/New_York tzinfo to naive SQL Server wall-clock datetimes (e.g. TLC_INSPECTION)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=EASTERN_TZ)
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=EASTERN_TZ)
    return None


def _clean_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def _clean_valid_date(value: Any) -> date | None:
    """Coerce datetime/date/ISO string to a valid calendar date (drops sentinel years <2000 or >2099)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        d = value.astimezone(EASTERN_TZ).date() if value.tzinfo else value.date()
    elif isinstance(value, date):
        d = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        d = None
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
            try:
                d = datetime.strptime(text.split(" ")[0], fmt).date()
                break
            except ValueError:
                continue
        if d is None:
            return None
    else:
        return None
    if d.year < 2000 or d.year > 2099:
        return None
    return d


def ensure_pos_medallions_inspection_columns(cur) -> None:
    """Idempotently add inspection, date, and hire-date columns to pos_medallions."""
    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = 'pos_mirror'
          AND table_name = 'pos_medallions'
          AND column_name IN (
              'tlc_inspection',
              'mile_run',
              'state_inspection',
              'tlc_inspection_date',
              'mile_run_date',
              'state_inspection_date',
              'date_hire'
          );
        """
    )
    existing = {row[0] for row in cur.fetchall()}
    if len(existing) == 7:
        return
    cur.execute(DDL_ENSURE_MEDALLION_INSPECTION_COLUMNS)


def normalize_medallion_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    raw_tlc_insp = vals[39] if len(vals) > 39 else vals[28]
    raw_mile_run = vals[40] if len(vals) > 40 else vals[29]
    raw_state_insp = vals[41] if len(vals) > 41 else vals[30]
    raw_date_hire = vals[42] if len(vals) > 42 else None
    tlc_insp_tz = _attach_eastern_tz(raw_tlc_insp)
    tlc_insp_date = _clean_valid_date(tlc_insp_tz if tlc_insp_tz is not None else raw_tlc_insp)
    mile_run_valid = _clean_valid_date(raw_mile_run)
    state_insp_valid = _clean_valid_date(raw_state_insp)
    date_hire_tz = _attach_eastern_tz(raw_date_hire)
    if date_hire_tz is not None and (date_hire_tz.year < 1950 or date_hire_tz.year > 2099):
        date_hire_tz = None
    return (
        _clean_int(vals[0]),                                   # taxi_id
        _clean_str(vals[1], 20, default="") or "",             # medallion_no
        _clean_str(vals[2], 20),                               # plate
        _clean_str(vals[3], 50),                               # vin
        _clean_str(vals[4], 4),                                # make_year
        _clean_str(vals[5], 10),                               # maker
        _clean_str(vals[6], 15),                               # model
        _clean_bool(vals[7], default=False),                   # wav_accessible
        _clean_str(vals[8], 20),                               # ezpass_num
        _clean_int(vals[9], default=0),                        # status_id
        _clean_str(vals[10], 15, default="UNKNOWN") or "UNKNOWN",  # status
        _clean_int(vals[11], default=0),                       # owner_id
        _clean_str(vals[12], 50, default="UNKNOWN") or "UNKNOWN",  # owner_name
        _clean_str(vals[13], 30),                              # company_name
        _clean_str(vals[14], 50),                              # owner_email
        _clean_str(vals[15], 50),                              # address
        _clean_str(vals[16], 25),                              # city
        _clean_str(vals[17], 2),                               # state
        _clean_str(vals[18], 5),                               # zip
        _clean_str(vals[19], 50),                              # mail_address
        _clean_str(vals[20], 20),                              # mail_city
        _clean_str(vals[21], 2),                               # mail_state
        _clean_str(vals[22], 5),                               # mail_zip
        _clean_int(vals[23], default=0),                       # dr_manager_id
        _clean_decimal(vals[24], default=Decimal("0.00")),     # dr_manager_lease
        _clean_str(vals[25], 61, default="") or "",            # man_driver
        _clean_int(vals[26], default=0),                       # current_driver_id
        vals[27],                                              # date_checkout
        vals[28],                                              # tlc_inspection_due
        vals[29],                                              # milerun_due
        vals[30],                                              # state_insp_due
        vals[31],                                              # registr_exp
        _clean_str(vals[32], 50),                              # ins_company
        _clean_str(vals[33], 30),                              # ins_policy
        vals[34],                                              # ins_policy_to
        _clean_str(vals[35], 50),                              # wcomp_company
        _clean_str(vals[36], 30),                              # wcomp_policy
        vals[37],                                              # wcomp_policy_to
        _clean_str(vals[38], 2000),                            # pos_note
        tlc_insp_tz,                                           # tlc_inspection (TIMESTAMPTZ)
        _clean_date(raw_mile_run),                             # mile_run (DATE)
        _clean_date(raw_state_insp),                           # state_inspection (DATE)
        tlc_insp_date,                                         # tlc_inspection_date (DATE)
        mile_run_valid,                                        # mile_run_date (DATE)
        state_insp_valid,                                      # state_inspection_date (DATE)
        date_hire_tz,                                          # date_hire (TIMESTAMPTZ)
    )


def normalize_driver_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),                                   # driver_id
        _clean_str(vals[1], 20),                               # first_name
        _clean_str(vals[2], 25),                               # last_name
        _clean_str(vals[3], 1),                                # middle_initial
        _clean_str(vals[4], 20),                               # nickname
        _clean_str(vals[5], 15),                               # cell_phone
        _clean_str(vals[6], 15),                               # home_phone
        _clean_str(vals[7], 500),                              # email
        _clean_str(vals[8], 12),                               # hack_license
        vals[9],                                               # tlc_exp
        _clean_str(vals[10], 25),                              # dmv_license
        _clean_str(vals[11], 2),                               # dmv_state
        vals[12],                                              # dmv_exp
        vals[13],                                              # date_hire
        _clean_int(vals[14], default=0),                       # status_id
        _clean_decimal(vals[15], default=Decimal("0.00")),     # balance
        _clean_str(vals[16], 20),                              # medallion_no
        _clean_str(vals[17], 20),                              # plate
        _clean_int(vals[18], default=0),                       # lease_type_id
        _clean_str(vals[19], 50),                              # lease_type_txt
        _clean_int(vals[20], default=0),                       # driver_rate
        _clean_str(vals[21], 50),                              # deposit
        _clean_decimal(vals[22]),                              # compliance
        _clean_int(vals[23]),                                  # pause
        _clean_bool(vals[24], default=False),                  # alert
        _clean_str(vals[25]),                                  # alert_message
        _clean_str(vals[26]),                                  # pos_note
    )


def normalize_preset_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),                                   # driver_preset_id
        _clean_int(vals[1], default=0),                        # driver_id
        _clean_int(vals[2], default=0),                        # expense_type_id
        _clean_str(vals[3], 50, default="UNKNOWN") or "UNKNOWN",  # expense_type
        _clean_decimal(vals[4], default=Decimal("0.00")),      # amount
        _clean_decimal(vals[5]),                               # su_amount
        vals[6],                                               # date_from
        vals[7],                                               # date_to
        _clean_int(vals[8], default=0),                        # period
        _clean_int(vals[9], default=0),                        # day_of_period
        _clean_str(vals[10], 50, default="UNKNOWN") or "UNKNOWN",  # per_type
        _clean_decimal(vals[11], default=Decimal("0.00")),     # total_amount
        _clean_decimal(vals[12], default=Decimal("0.00")),     # amount_left
        _clean_bool(vals[13], default=False),                  # pause
        _clean_bool(vals[14], default=False),                  # deleted
        _clean_str(vals[15], 50),                              # note
    )


def normalize_savings_transaction_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    raw_name = _clean_str(vals[4], 100)
    collapsed_name = " ".join(raw_name.split())[:100] if raw_name else None
    amount = _clean_decimal(vals[2], default=Decimal("0.00"))
    if amount is not None:
        amount = amount.quantize(Decimal("0.01"))
    return (
        _clean_int(vals[0], default=0),                        # driver_id
        vals[1],                                               # transaction_date
        amount,                                                # amount (debit +, credit -)
        _clean_str(vals[3], 50),                               # receipt_id
        collapsed_name,                                        # driver_name
        _clean_str(vals[5], 20),                               # hack_license
    )


def ensure_pos_savings_transactions_table(cur) -> None:
    """Auto-create pos_mirror.pos_savings_transactions and indexes as sync_writer if missing."""
    for stmt in DDL_ENSURE_SAVINGS_TRANSACTIONS.strip().split(";"):
        cleaned = stmt.strip()
        if cleaned:
            cur.execute(cleaned + ";")


def normalize_driver_balance_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    balance_date = vals[0]
    if hasattr(balance_date, "date"):
        balance_date = balance_date.date()
    raw_name = _clean_str(vals[2], 150)
    collapsed_name = " ".join(raw_name.split())[:150] if raw_name else None
    balance = _clean_decimal(vals[4], default=Decimal("0.00"))
    if balance is not None:
        balance = balance.quantize(Decimal("0.01"))
    raw_med = _clean_str(vals[1], 20)
    raw_hack = _clean_str(vals[3], 40)
    return (
        balance_date,                                          # balance_date
        raw_med.upper() if raw_med else None,                  # medallion_no
        collapsed_name,                                        # driver_name
        raw_hack.upper() if raw_hack else None,                # hack_license
        balance,                                               # balance
        _clean_str(vals[5], 30),                               # lease_type
    )


def normalize_driver_live_metric_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    raw_hack = _clean_str(vals[0], 40)
    raw_med = _clean_str(vals[1], 20)
    cc_amt = _clean_decimal(vals[2], default=Decimal("0.00"))
    inst_amt = _clean_decimal(vals[3], default=Decimal("0.00"))
    return (
        raw_hack.upper() if raw_hack else "",                  # hack_license (PK)
        raw_med.upper() if raw_med else None,                  # medallion_no
        cc_amt.quantize(Decimal("0.01")) if cc_amt is not None else Decimal("0.00"),
        inst_amt.quantize(Decimal("0.01")) if inst_amt is not None else Decimal("0.00"),
    )


def ensure_pos_balance_tables(cur) -> None:
    """Auto-create pos_driver_balances and pos_driver_live_metrics as sync_writer if missing."""
    for ddl in (DDL_ENSURE_DRIVER_BALANCES, DDL_ENSURE_DRIVER_LIVE_METRICS):
        for stmt in ddl.strip().split(";"):
            cleaned = stmt.strip()
            if cleaned:
                cur.execute(cleaned + ";")


def normalize_driver_lease_card_row(row: Iterable[Any]) -> tuple:
    """Normalize a V_DRIVER_LEASE_CARD row into (medallion_no, hack_license, driver_name, dr_lic, card_dated, status_id)."""
    vals = list(row)
    card_dated = vals[0]
    raw_med = _clean_str(vals[1], 30)
    raw_hack = _clean_str(vals[2], 50)
    raw_name = _clean_str(vals[3], 150)
    collapsed_name = " ".join(raw_name.split())[:150] if raw_name else None
    status_id = _clean_int(vals[4])
    dr_lic = _clean_str(vals[5], 60)
    return (
        raw_med.upper() if raw_med else "",                    # medallion_no
        raw_hack.upper() if raw_hack else "",                  # hack_license
        collapsed_name,                                        # driver_name
        dr_lic,                                                # dr_lic
        card_dated,                                            # card_dated
        status_id,                                             # status_id
    )


def ensure_pos_driver_lease_cards_table(cur) -> None:
    """Auto-create pos_mirror.pos_driver_lease_cards and indexes as sync_writer if missing."""
    for stmt in DDL_ENSURE_DRIVER_LEASE_CARDS.strip().split(";"):
        cleaned = stmt.strip()
        if cleaned:
            cur.execute(cleaned + ";")


def normalize_receipt_summary_row(row: Iterable[Any]) -> tuple:
    """Normalize a V_RECEIPT + DRIVERPAYMENT aggregated row for pos_receipt_summaries."""
    vals = list(row)
    receipt_id = _clean_int(vals[0], default=0) or 0
    rec_date = vals[1]
    if hasattr(rec_date, "date"):
        rec_date = rec_date.date()
    med = (_clean_str(vals[2], 20, default="") or "").upper()
    hack = (_clean_str(vals[3], 50, default="") or "").upper()
    name = " ".join((_clean_str(vals[4], 150, default="") or "").split())[:150]

    def _q2(idx: int) -> Decimal:
        d = _clean_decimal(vals[idx], default=Decimal("0.00"))
        return (d if d is not None else Decimal("0.00")).quantize(Decimal("0.01"))

    return (
        receipt_id,
        rec_date,
        med,
        hack,
        name,
        _q2(5),   # payment_amount
        _q2(6),   # cc_card_amount
        _q2(7),   # medallion_lease_amount
        _q2(8),   # ez_pass_amount
        _q2(9),   # ticket_amount
        _q2(10),  # savings_amount
    )


def normalize_weekly_fare_row(row: Iterable[Any]) -> tuple:
    """Normalize a V_triplog weekly fare row for pos_weekly_fares."""
    vals = list(row)
    week_end = vals[0]
    if hasattr(week_end, "date"):
        week_end = week_end.date()
    meds_running = _clean_int(vals[1], default=0) or 0
    drivers = _clean_int(vals[2], default=0) or 0
    trips = _clean_int(vals[3], default=0) or 0
    total_amt = _clean_decimal(vals[4], default=Decimal("0.00"))
    total_amt = (total_amt if total_amt is not None else Decimal("0.00")).quantize(Decimal("0.01"))
    avg_fares = (
        (total_amt / Decimal(meds_running)).quantize(Decimal("0.0001"))
        if meds_running > 0
        else Decimal("0.0000")
    )
    return (
        week_end,
        meds_running,
        drivers,
        trips,
        total_amt,
        avg_fares,
    )


def ensure_pos_csuite_tables(cur) -> None:
    """Auto-create pos_receipt_summaries and pos_weekly_fares in pos_mirror as sync_writer."""
    for ddl in (DDL_ENSURE_RECEIPT_SUMMARIES, DDL_ENSURE_WEEKLY_FARES):
        for stmt in ddl.strip().split(";"):
            cleaned = stmt.strip()
            if cleaned:
                cur.execute(cleaned + ";")


def map_accident_status(status_set: Any) -> str:
    """Map Bekman's ACCIDENTS.STATUS_SET code (0..5) to normalized AccidentStatus."""
    code = _clean_int(status_set)
    if code is None:
        return "NO_CLAIM"
    return ACCIDENT_STATUS_MAP.get(code, "NO_CLAIM")


def parse_accident_report_xml(report_xml: str | None) -> dict[str, Any]:
    """
    Tolerantly parse Bekman's ACCIDENTS.REPORT XML to extract structured incident
    details without ever persisting raw XML into PostgreSQL.
    """
    empty = {
        "location": "",
        "narrative": "",
        "police_report": False,
        "injured_count": 0,
    }
    if not report_xml:
        return empty
    raw = _XML_ILLEGAL_CTRL_RE.sub("", str(report_xml)).strip()
    if not raw or "<" not in raw:
        return empty

    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        # Try wrapping fragment XML in a synthetic root before falling back
        try:
            root = ET.fromstring(f"<ROOT>{raw}</ROOT>")
        except ET.ParseError:
            return empty

    tags: dict[str, str] = {}
    for elem in root.iter():
        tag_name = elem.tag.split("}", 1)[-1].strip().upper()
        if tag_name and tag_name not in tags:
            val = (elem.text or "").strip()
            if val:
                tags[tag_name] = val

    road = " ".join(tags.get("ROAD", "").split())
    interroad = " ".join(tags.get("INTERROAD", "").split())
    county = " ".join(tags.get("COUNTY", "").split())

    intersection = " & ".join(filter(None, [road, interroad]))
    if intersection and county:
        location = f"{intersection}, {county}"
    else:
        location = intersection or county
    location = location[:200]

    narrative = " ".join(tags.get("HAPPEND", "").split())[:1500]
    police_report = tags.get("POLICEYN", "").strip().lower() == "true"

    injured_count = 0
    raw_inj = tags.get("NINJURED", "").strip()
    if raw_inj:
        try:
            injured_count = max(0, min(32767, int(float(raw_inj))))
        except ValueError:
            injured_count = 0

    return {
        "location": location,
        "narrative": narrative,
        "police_report": police_report,
        "injured_count": injured_count,
    }


def normalize_accident_row(row: Iterable[Any]) -> tuple:
    """Normalize a dbo.ACCIDENTS row for pos_mirror.pos_accidents (never storing raw XML)."""
    vals = list(row)
    accident_id = _clean_int(vals[0], default=0) or 0
    acc_dt = _attach_eastern_tz(vals[1])
    acc_date = acc_dt.astimezone(EASTERN_TZ).date() if acc_dt is not None else None
    med = (_clean_str(vals[2], 20, default="") or "").upper()
    hack = (_clean_str(vals[3], 40, default="") or "").upper()
    name = " ".join((_clean_str(vals[4], 150, default="") or "").split())[:150]
    status_set = _clean_int(vals[5])
    accident_status = map_accident_status(status_set)
    incident_type = (_clean_str(vals[6], 120, default="") or "")
    isur_cl_note = _clean_str(vals[7], 255, default="") or ""
    atty_status = _clean_str(vals[8], 255, default="") or ""
    secondary_note = (isur_cl_note or atty_status)[:255]
    approved_by = (_clean_str(vals[9], 100, default="") or "")
    report_meta = parse_accident_report_xml(vals[10] if len(vals) > 10 else None)

    return (
        accident_id,
        acc_dt,
        acc_date,
        med,
        hack,
        name,
        status_set,
        accident_status,
        incident_type,
        secondary_note,
        report_meta["location"],
        report_meta["narrative"],
        report_meta["police_report"],
        report_meta["injured_count"],
        approved_by,
    )


def ensure_pos_accidents_table(cur) -> None:
    """Auto-create pos_mirror.pos_accidents and indexes as sync_writer if missing."""
    for stmt in DDL_ENSURE_ACCIDENTS.strip().split(";"):
        cleaned = stmt.strip()
        if cleaned:
            cur.execute(cleaned + ";")


def normalize_unassigned_toll_rows(raw_rows: Iterable[Iterable[Any]]) -> list[tuple]:
    """
    Normalize dbo.v_ez_tran10 + dbo.V_EZPASS_TAG rows and assign a deterministic
    SHA-256 `toll_key` (breaking ties for identical same-minute crossings by sequence).
    """
    cleaned_items: list[tuple[str, str, Decimal, datetime, date]] = []
    for raw in raw_rows:
        vals = list(raw)
        tag = _clean_str(vals[0], 40, default="") or ""
        if not tag:
            continue
        tag_note = (_clean_str(vals[1], 255, default="") or "").strip()
        raw_amt = _clean_decimal(vals[2], default=Decimal("0.00"))
        amount = (raw_amt if raw_amt is not None else Decimal("0.00")).quantize(Decimal("0.01"))
        if amount <= Decimal("0.00"):
            continue
        tran_et = _attach_eastern_tz(vals[3])
        if tran_et is None:
            continue
        tran_utc = tran_et.astimezone(dt_timezone.utc)
        post_d = _clean_date(vals[4]) if len(vals) > 4 else None
        if post_d is None:
            post_d = tran_et.astimezone(EASTERN_TZ).date()
        cleaned_items.append((tag, tag_note, amount, tran_utc, post_d))

    # Sort without tag_note affecting order first so note edits keep stable keys unless needed
    cleaned_items.sort(key=lambda r: (r[0], r[3], r[4], r[2], r[1]))

    occurrence_counts: dict[tuple[str, str, str, str], int] = {}
    normalized: list[tuple] = []
    for tag, tag_note, amount, tran_utc, post_d in cleaned_items:
        base_sig = (tag, tran_utc.isoformat(), post_d.isoformat(), f"{amount:.2f}")
        seq = occurrence_counts.get(base_sig, 0) + 1
        occurrence_counts[base_sig] = seq
        digest = hashlib.sha256(f"{base_sig[0]}|{base_sig[1]}|{base_sig[2]}|{base_sig[3]}|{seq}".encode("utf-8")).hexdigest()
        normalized.append((digest, tag, tag_note, amount, tran_utc, post_d))

    normalized.sort(key=lambda r: r[0])
    return normalized


def ensure_pos_unassigned_tolls_table(cur) -> None:
    """Auto-create pos_mirror.pos_unassigned_tolls and indexes as sync_writer if missing."""
    for stmt in DDL_ENSURE_UNASSIGNED_TOLLS.strip().split(";"):
        cleaned = stmt.strip()
        if cleaned:
            cur.execute(cleaned + ";")


def map_parts_platform_code(make_id: int | None, vin_id: int | None = None) -> str:
    """Map Bekman's VEHICLES.MAKEID (and stock VINID fallback) to normalized platform_code."""
    if make_id is not None and make_id in PARTS_MAKEID_PLATFORM_MAP:
        return PARTS_MAKEID_PLATFORM_MAP[make_id]
    if vin_id == PARTS_STOCK_VIN_ID:
        return "STOCK"
    return "OTHER"


def normalize_parts_order_line_row(
    row: Iterable[Any],
    *,
    reference_year: int | None = None,
) -> tuple:
    """
    Normalize a joined ORDERDETAIL + INVENTORY + ORDERS + DIC_VENDOR + VEHICLES row.
    Preserves raw Bekman's fields while computing clean platform_code, effective_date,
    effective_subtotal, effective_unit_price, is_internal_qml, and is_driver_charged.
    """
    vals = list(row)
    order_detail_id = _clean_int(vals[0])
    order_id = _clean_int(vals[1], default=0) or 0
    inventory_id = _clean_int(vals[2], default=0) or 0
    inventory_desc = (_clean_str(vals[3], 255, default="") or "").strip()

    raw_price = (_clean_decimal(vals[4], default=Decimal("0.00")) or Decimal("0.00")).quantize(
        Decimal("0.01")
    )
    net_price = (_clean_decimal(vals[5], default=Decimal("0.00")) or Decimal("0.00")).quantize(
        Decimal("0.01")
    )
    quantity = (_clean_decimal(vals[6], default=Decimal("0.0000")) or Decimal("0.0000")).quantize(
        Decimal("0.0001")
    )
    amount = (_clean_decimal(vals[7], default=Decimal("0.00")) or Decimal("0.00")).quantize(
        Decimal("0.01")
    )
    tax = (_clean_decimal(vals[8], default=Decimal("0.00")) or Decimal("0.00")).quantize(
        Decimal("0.01")
    )
    total = (_clean_decimal(vals[9], default=Decimal("0.00")) or Decimal("0.00")).quantize(
        Decimal("0.01")
    )
    memo = (_clean_str(vals[10], 500, default="") or "").strip()

    vendor_id = _clean_int(vals[11], default=0) or 0
    vendor_name = (_clean_str(vals[12], 120, default="") or "").strip()
    vendor_inv = (_clean_str(vals[13], 80, default="") or "").strip()

    order_date_et = _attach_eastern_tz(vals[14])
    close_date_et = _attach_eastern_tz(vals[15])
    order_date_utc = order_date_et.astimezone(dt_timezone.utc) if order_date_et else None
    close_date_utc = close_date_et.astimezone(dt_timezone.utc) if close_date_et else None

    cur_year = (
        int(reference_year)
        if reference_year is not None
        else datetime.now(dt_timezone.utc).astimezone(EASTERN_TZ).year
    )
    max_valid_year = cur_year + 1

    effective_date: date | None = None
    if order_date_et is not None and 2020 <= order_date_et.year <= max_valid_year:
        effective_date = order_date_et.date()
    elif close_date_et is not None and 2020 <= close_date_et.year <= max_valid_year:
        effective_date = close_date_et.date()

    order_status_id = _clean_int(vals[16])
    vin_id = _clean_int(vals[17])
    taxi_id = _clean_int(vals[18])
    driver_id = _clean_int(vals[19])
    dr_payment_id = _clean_int(vals[20])

    vin = (_clean_str(vals[21], 50, default="") or "").strip().upper()
    make_id = _clean_int(vals[22])
    raw_year = _clean_int(vals[23])
    make_year = raw_year if (raw_year is not None and 1980 <= raw_year <= 2099) else None
    cab_number = (_clean_str(vals[24], 30, default="") or "").strip()
    wav_accessible = _clean_bool(vals[25], default=False)

    platform_code = map_parts_platform_code(make_id, vin_id)
    is_internal_qml = vendor_id == 3
    is_driver_charged = dr_payment_id is not None and dr_payment_id != 0

    effective_subtotal = (amount if amount != Decimal("0.00") else (total - tax)).quantize(
        Decimal("0.01")
    )
    if Decimal("0") < quantity <= Decimal("50") and effective_subtotal > Decimal("0.00"):
        effective_unit_price: Decimal | None = (effective_subtotal / quantity).quantize(
            Decimal("0.0001")
        )
    else:
        effective_unit_price = None

    return (
        order_detail_id,
        order_id,
        inventory_id,
        inventory_desc,
        raw_price,
        net_price,
        quantity,
        amount,
        tax,
        total,
        memo,
        vendor_id,
        vendor_name,
        vendor_inv,
        order_date_utc,
        close_date_utc,
        effective_date,
        order_status_id,
        vin_id,
        taxi_id,
        driver_id,
        dr_payment_id,
        vin,
        make_id,
        make_year,
        cab_number,
        wav_accessible,
        platform_code,
        is_internal_qml,
        is_driver_charged,
        effective_subtotal,
        effective_unit_price,
    )


def ensure_pos_parts_order_lines_table(cur) -> None:
    """Auto-create pos_mirror.pos_parts_order_lines and indexes as sync_writer if missing."""
    for stmt in DDL_ENSURE_PARTS_ORDER_LINES.strip().split(";"):
        cleaned = stmt.strip()
        if cleaned:
            cur.execute(cleaned + ";")


def ensure_pos_statement_tables(cur) -> None:
    """Auto-create all 10 pos_mirror statement tables and indexes as sync_writer if missing."""
    for stmt in DDL_ENSURE_STATEMENT_TABLES.strip().split(";"):
        cleaned = stmt.strip()
        if cleaned:
            cur.execute(cleaned + ";")


def _to_utc_from_eastern(value: Any) -> datetime | None:
    et = _attach_eastern_tz(value)
    if et is None:
        return None
    if et.year < 1950 or et.year > 2099:
        return None
    return et.astimezone(dt_timezone.utc)


def _money_q2(value: Any) -> Decimal:
    dec = _clean_decimal(value, default=Decimal("0.00"))
    return (dec if dec is not None else Decimal("0.00")).quantize(Decimal("0.01"))


def normalize_exptype_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),
        (_clean_str(vals[1], 100, default="") or "").strip(),
        _clean_int(vals[2]),
        _clean_int(vals[3]),
        _clean_bool(vals[4], default=False),
        _clean_int(vals[5]),
        _clean_int(vals[6]),
    )


def normalize_pos_receipt_row(row: Iterable[Any], *, is_boundary_only: bool = False) -> tuple:
    vals = list(row)
    receipt_id = _clean_int(vals[0])
    receipt_et = _attach_eastern_tz(vals[1])
    receipt_utc = receipt_et.astimezone(dt_timezone.utc) if receipt_et else None
    receipt_day = receipt_et.date() if receipt_et else _clean_date(vals[1])
    return (
        receipt_id,
        receipt_utc,
        receipt_day,
        _clean_int(vals[2], default=0) or 0,
        _clean_int(vals[3], default=0) or 0,
        (_clean_str(vals[4], 50, default="") or "").strip(),
        _money_q2(vals[5]),
        _money_q2(vals[6]),
        _money_q2(vals[7]),
        _clean_bool(vals[8], default=False),
        _to_utc_from_eastern(vals[9]),
        bool(is_boundary_only),
    )


def normalize_pos_receipt_detail_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),
        _clean_int(vals[1], default=0) or 0,
        _clean_int(vals[2]),
        (_clean_str(vals[3], 100, default="") or "").strip(),
        _money_q2(vals[4]),
        (_clean_str(vals[5], 60, default="") or "").strip(),
        _to_utc_from_eastern(vals[6]),
        (_clean_str(vals[7], 60, default="") or "").strip(),
        _to_utc_from_eastern(vals[8]),
        (_clean_str(vals[9], 60, default="") or "").strip(),
        _clean_int(vals[10]),
        (_clean_str(vals[11], 500, default="") or "").strip(),
    )


def normalize_pos_receipt_balance_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),
        _clean_int(vals[1], default=0) or 0,
        _clean_int(vals[2], default=0) or 0,
        _money_q2(vals[3]),
    )


def normalize_pos_receipt_loan_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),
        _clean_int(vals[1], default=0) or 0,
        _clean_int(vals[2], default=0) or 0,
        _money_q2(vals[3]),
        _to_utc_from_eastern(vals[4]),
        _to_utc_from_eastern(vals[5]),
        _money_q2(vals[6]),
        _money_q2(vals[7]),
        (_clean_str(vals[8], 500, default="") or "").strip(),
    )


def normalize_pos_receipt_driver_payment_row(row: Iterable[Any]) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),
        _clean_int(vals[1], default=0) or 0,
        _clean_int(vals[2], default=0) or 0,
        _to_utc_from_eastern(vals[3]),
        _clean_int(vals[4], default=0) or 0,
        _money_q2(vals[5]),
        _money_q2(vals[6]),
        _money_q2(vals[7]),
        (_clean_str(vals[8], 500, default="") or "").strip(),
    )


def normalize_pos_receipt_cc_tran_row(row: Iterable[Any], *, receipt_id: int = 0) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),
        _clean_int(vals[1], default=0) or 0,
        int(receipt_id or 0),
        _to_utc_from_eastern(vals[2]),
        (_clean_str(vals[3], 60, default="") or "").strip(),
        (_clean_str(vals[4], 30, default="") or "").strip(),
        (_clean_str(vals[5], 500, default="") or "").strip(),
        _money_q2(vals[6]),
        _money_q2(vals[7]),
        _money_q2(vals[8]),
        _clean_int(vals[9], default=0) or 0,
        _clean_int(vals[10], default=0) or 0,
        _clean_int(vals[11]),
        (_clean_str(vals[12], 40, default="") or "").strip().upper(),
        (_clean_str(vals[13], 60, default="") or "").strip(),
        (_clean_str(vals[14], 40, default="") or "").strip(),
        _clean_bool(vals[15], default=False),
        (_clean_str(vals[16], 60, default="") or "").strip(),
        _money_q2(vals[17]),
        _money_q2(vals[18]),
    )


def normalize_pos_receipt_trip_summary_row(row: Iterable[Any], *, receipt_id: int = 0) -> tuple:
    vals = list(row)
    dr_payment_id = _clean_int(vals[0], default=0) or 0
    driver_id = _clean_int(vals[1], default=0) or 0
    driver_lic = (_clean_str(vals[2], 40, default="") or "").strip().upper()
    summary_key = hashlib.sha256(
        f"{dr_payment_id}|{driver_id}|{driver_lic}".encode("utf-8")
    ).hexdigest()
    return (
        summary_key,
        int(receipt_id or 0),
        dr_payment_id,
        driver_id,
        driver_lic,
        _clean_int(vals[3], default=0) or 0,
        _clean_int(vals[4], default=0) or 0,
        _money_q2(vals[5]),
        _money_q2(vals[6]),
        _money_q2(vals[7]),
        _money_q2(vals[8]),
        _money_q2(vals[9]),
        _money_q2(vals[10]),
        _to_utc_from_eastern(vals[11]),
        _to_utc_from_eastern(vals[12]),
    )


def normalize_pos_receipt_trip_row(row: Iterable[Any], *, receipt_id: int = 0) -> tuple[tuple, datetime | None]:
    """
    Normalize a single dbo.TRIPDATA row for pos_mirror.pos_receipt_trips and return
    (pg_tuple, pick_time_utc) so a single SQL Server fetch populates both
    pos_receipt_trips and pos_receipt_trip_summary with penny-exact parity.
    """
    vals = list(row)
    triplog_id = _clean_int(vals[0])
    dr_payment_id = _clean_int(vals[1], default=0) or 0
    driver_id = _clean_int(vals[2], default=0) or 0
    driver_lic = (_clean_str(vals[3], 40, default="") or "").strip().upper()
    trip_num = _clean_int(vals[4])
    trip_type = _clean_int(vals[5], default=0) or 0
    pick_time_utc = _to_utc_from_eastern(vals[6])
    drop_time_utc = _to_utc_from_eastern(vals[7])
    pg_row = (
        triplog_id,
        int(receipt_id or 0),
        dr_payment_id,
        driver_id,
        driver_lic,
        trip_num,
        trip_type,
        drop_time_utc,
        _money_q2(vals[8]),
        _money_q2(vals[9]),
        _money_q2(vals[10]),
        _money_q2(vals[11]),
        _money_q2(vals[12]),
        _money_q2(vals[13]),
        _money_q2(vals[14]),
        _money_q2(vals[15]),
        _money_q2(vals[16]),
    )
    return pg_row, pick_time_utc


def build_trip_summaries_from_trips(
    deduped_trip_entries: list[tuple[tuple, datetime | None]],
) -> list[tuple]:
    """
    Aggregate deduplicated pos_receipt_trips rows strictly by the existing
    (dr_payment_id, driver_id, driver_lic) conflict key into pos_receipt_trip_summary tuples.
    """
    zero = Decimal("0.00")
    buckets: dict[tuple[int, int, str], dict[str, Any]] = {}
    for pg_row, pick_time_utc in deduped_trip_entries:
        receipt_id = int(pg_row[1] or 0)
        dr_payment_id = int(pg_row[2] or 0)
        driver_id = int(pg_row[3] or 0)
        driver_lic = pg_row[4]
        trip_type = int(pg_row[6] or 0)
        drop_time_utc = pg_row[7]
        mta_tax = pg_row[11]
        imp_surcharge = pg_row[12]
        cong_surcharge = pg_row[13]
        crz_fee = pg_row[14]
        airport_fee = pg_row[15]
        amount = pg_row[16]

        key = (dr_payment_id, driver_id, driver_lic)
        agg = buckets.get(key)
        if agg is None:
            agg = {
                "receipt_id": receipt_id,
                "total_trip_count": 0,
                "cash_trip_count": 0,
                "cash_total": zero,
                "mta_tax": zero,
                "imp_surcharge": zero,
                "congestion_surcharge": zero,
                "crz_fee": zero,
                "airport_fee": zero,
                "min_pick_time": None,
                "max_drop_time": None,
            }
            buckets[key] = agg

        agg["total_trip_count"] += 1
        if trip_type == 0:
            agg["cash_trip_count"] += 1
            agg["cash_total"] = (agg["cash_total"] + amount).quantize(Decimal("0.01"))
        agg["mta_tax"] = (agg["mta_tax"] + mta_tax).quantize(Decimal("0.01"))
        agg["imp_surcharge"] = (agg["imp_surcharge"] + imp_surcharge).quantize(Decimal("0.01"))
        agg["congestion_surcharge"] = (agg["congestion_surcharge"] + cong_surcharge).quantize(Decimal("0.01"))
        agg["crz_fee"] = (agg["crz_fee"] + crz_fee).quantize(Decimal("0.01"))
        agg["airport_fee"] = (agg["airport_fee"] + airport_fee).quantize(Decimal("0.01"))
        if pick_time_utc is not None and (agg["min_pick_time"] is None or pick_time_utc < agg["min_pick_time"]):
            agg["min_pick_time"] = pick_time_utc
        if drop_time_utc is not None and (agg["max_drop_time"] is None or drop_time_utc > agg["max_drop_time"]):
            agg["max_drop_time"] = drop_time_utc

    summaries: list[tuple] = []
    for (dr_payment_id, driver_id, driver_lic), agg in buckets.items():
        summary_key = hashlib.sha256(
            f"{dr_payment_id}|{driver_id}|{driver_lic}".encode("utf-8")
        ).hexdigest()
        summaries.append(
            (
                summary_key,
                agg["receipt_id"],
                dr_payment_id,
                driver_id,
                driver_lic,
                agg["total_trip_count"],
                agg["cash_trip_count"],
                agg["cash_total"],
                agg["mta_tax"],
                agg["imp_surcharge"],
                agg["congestion_surcharge"],
                agg["crz_fee"],
                agg["airport_fee"],
                agg["min_pick_time"],
                agg["max_drop_time"],
            )
        )
    return summaries


def normalize_pos_receipt_ezpass_row(row: Iterable[Any], *, receipt_id: int = 0) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),
        _clean_int(vals[1], default=0) or 0,
        int(receipt_id or 0),
        _to_utc_from_eastern(vals[2]),
        (_clean_str(vals[3], 50, default="") or "").strip(),
        (_clean_str(vals[4], 60, default="") or "").strip(),
        (_clean_str(vals[5], 120, default="") or "").strip(),
        _money_q2(vals[6]),
        _clean_int(vals[7], default=0) or 0,
        _clean_int(vals[8], default=0) or 0,
        (_clean_str(vals[9], 40, default="") or "").strip().upper(),
        _money_q2(vals[10]) if len(vals) > 10 else Decimal("0.00"),
    )


def normalize_pos_receipt_ticket_row(row: Iterable[Any], *, receipt_id: int = 0) -> tuple:
    vals = list(row)
    return (
        _clean_int(vals[0]),
        _clean_int(vals[1], default=0) or 0,
        int(receipt_id or 0),
        _to_utc_from_eastern(vals[2]),
        (_clean_str(vals[3], 60, default="") or "").strip(),
        _money_q2(vals[4]),
        _clean_int(vals[5], default=0) or 0,
        _clean_int(vals[6], default=0) or 0,
        (_clean_str(vals[7], 40, default="") or "").strip().upper(),
        _clean_int(vals[8]),
        (_clean_str(vals[9], 150, default="") or "").strip(),
        (_clean_str(vals[10], 500, default="") or "").strip(),
        _money_q2(vals[11]) if len(vals) > 11 else Decimal("0.00"),
    )


def _fetch_by_id_chunks(cur, sql_template: str, ids: list[int], chunk_size: int = STATEMENT_ID_CHUNK_SIZE) -> list[tuple]:
    """Fetch rows safely from SQL Server using chunked IN (?, ?, ...) queries."""
    if not ids:
        return []
    unique_ids = sorted({int(x) for x in ids if x is not None and int(x) > 0})
    results: list[tuple] = []
    step = max(1, int(chunk_size))
    for i in range(0, len(unique_ids), step):
        batch = unique_ids[i : i + step]
        placeholders = ", ".join("?" for _ in batch)
        cur.execute(sql_template.format(placeholders=placeholders), batch)
        results.extend(cur.fetchall())
    return results


def get_completed_statement_receipt_ids(
    pg_conn: psycopg.Connection,
    *,
    statement_days: int = DEFAULT_STATEMENT_DAYS,
    today_et: date | None = None,
) -> set[int]:
    """
    Return receipt_ids inside the rolling statement window that already exist in
    BOTH `pos_mirror.pos_receipts` (is_boundary_only = FALSE) AND
    `pos_mirror.pos_receipt_driver_payments`, so recurring 5-min syncs skip
    heavy child tables for already-complete historical receipts while any
    interrupted/partial prior backfill automatically self-heals.
    """
    ref_today = today_et or datetime.now(dt_timezone.utc).astimezone(EASTERN_TZ).date()
    cutoff_day = ref_today - timedelta(days=max(1, int(statement_days)))
    try:
        with pg_conn.cursor() as cur:
            cur.execute(
                """
                SELECT r.receipt_id
                FROM pos_mirror.pos_receipts r
                WHERE r.is_boundary_only = FALSE
                  AND r.receipt_day >= %s
                  AND EXISTS (
                      SELECT 1
                      FROM pos_mirror.pos_receipt_driver_payments dp
                      WHERE dp.receipt_id = r.receipt_id
                  );
                """,
                (cutoff_day,),
            )
            return {int(row[0]) for row in cur.fetchall() if row[0] is not None}
    except Exception:
        try:
            pg_conn.rollback()
        except Exception:
            pass
        return set()


def fetch_statement_data_chunked(
    cur,
    *,
    statement_days: int = DEFAULT_STATEMENT_DAYS,
    chunk_size: int = STATEMENT_ID_CHUNK_SIZE,
    existing_complete_receipt_ids: set[int] | None = None,
    full_backfill: bool = False,
    today_et: date | None = None,
) -> dict[str, list[tuple]]:
    """
    Fetch rolling-window Weekly Statement tables from Bekman's SQL Server WITHOUT
    ever full-scanning DRIVERPAYMENT (52M), TRIPDATA (28.6M), or CC_DR_TRAN (23.3M).
    - Always fetches lightweight `pos_exptypes`, `pos_receipts` (+ prior boundary),
      and `pos_receipt_details` for the full rolling window so late ACH_DBATCH.DATED
      stamps always propagate.
    - Fetches heavy child tables ONLY for receipts that are missing/incomplete in
      `pos_mirror`, within the last 2 days, or when `full_backfill=True`.
    - Strictly filters child DRPAYMENTIDs to activity rows (credit != 0 or debit != 0)
      matching each table's exact EXPTYPE (`CC_DR_TRAN`: 1093/69, `TRIPDATA`: 9,
      `EZPASS_TRAN`: 5, `TICKETS`: 67) and skips SQL queries when empty.
    """
    days = max(1, int(statement_days))
    ref_today = today_et or datetime.now(dt_timezone.utc).astimezone(EASTERN_TZ).date()
    recent_cutoff = ref_today - timedelta(days=STATEMENT_INCREMENTAL_RECENT_DAYS)
    timings: list[str] = []

    t0 = time.monotonic()
    cur.execute(SQL_EXPTYPES)
    exptypes = [
        r for r in (normalize_exptype_row(raw) for raw in cur.fetchall()) if r[0] is not None
    ]
    timings.append(f"exptypes={time.monotonic() - t0:.2f}s({len(exptypes)})")

    t0 = time.monotonic()
    cur.execute(SQL_STATEMENTS_RECEIPTS, (days,))
    window_receipts = [
        r
        for r in (normalize_pos_receipt_row(raw, is_boundary_only=False) for raw in cur.fetchall())
        if r[0] is not None and r[1] is not None and r[2] is not None
    ]
    window_receipt_ids = [r[0] for r in window_receipts]

    cur.execute(SQL_STATEMENTS_PRIOR_BOUNDARY, (days,))
    window_rid_set = set(window_receipt_ids)
    boundary_receipts = [
        r
        for r in (normalize_pos_receipt_row(raw, is_boundary_only=True) for raw in cur.fetchall())
        if r[0] is not None and r[1] is not None and r[2] is not None and r[0] not in window_rid_set
    ]
    receipts = window_receipts + boundary_receipts
    timings.append(f"receipts={time.monotonic() - t0:.2f}s({len(window_receipts)}+{len(boundary_receipts)}b)")

    if not window_receipt_ids:
        print(f"[statements:fetch] window=0 | {' '.join(timings)}")
        return {
            "pos_exptypes": exptypes,
            "pos_receipts": receipts,
            "pos_receipt_details": [],
            "pos_receipt_balances": [],
            "pos_receipt_loans": [],
            "pos_receipt_driver_payments": [],
            "pos_receipt_cc_trans": [],
            "pos_receipt_trip_summary": [],
            "pos_receipt_trips": [],
            "pos_receipt_ezpass": [],
            "pos_receipt_tickets": [],
        }

    # Always refresh lightweight receipt_details across full rolling window (propagates late ACH_DBATCH.DATED)
    t0 = time.monotonic()
    raw_details = _fetch_by_id_chunks(
        cur, SQL_STATEMENTS_RECEIPT_DETAILS_BASE, window_receipt_ids, chunk_size=chunk_size
    )
    receipt_details = [
        r for r in (normalize_pos_receipt_detail_row(raw) for raw in raw_details) if r[0] is not None
    ]
    timings.append(f"details={time.monotonic() - t0:.2f}s({len(receipt_details)})")

    # Determine which receipt_ids need heavy child table fetch
    if full_backfill or existing_complete_receipt_ids is None:
        child_receipt_ids = list(window_receipt_ids)
    else:
        child_receipt_ids = [
            r[0]
            for r in window_receipts
            if (r[0] not in existing_complete_receipt_ids) or (r[2] >= recent_cutoff)
        ]

    skipped_count = len(window_receipt_ids) - len(child_receipt_ids)
    if not child_receipt_ids:
        print(
            f"[statements:fetch] window={len(window_receipt_ids)} child_rids=0 "
            f"(skipped={skipped_count}, full={full_backfill}) | {' '.join(timings)}"
        )
        return {
            "pos_exptypes": exptypes,
            "pos_receipts": receipts,
            "pos_receipt_details": receipt_details,
            "pos_receipt_balances": [],
            "pos_receipt_loans": [],
            "pos_receipt_driver_payments": [],
            "pos_receipt_cc_trans": [],
            "pos_receipt_trip_summary": [],
            "pos_receipt_trips": [],
            "pos_receipt_ezpass": [],
            "pos_receipt_tickets": [],
        }

    t0 = time.monotonic()
    raw_balances = _fetch_by_id_chunks(
        cur, SQL_STATEMENTS_RECEIPT_BALANCES_BASE, child_receipt_ids, chunk_size=chunk_size
    )
    receipt_balances = [
        r for r in (normalize_pos_receipt_balance_row(raw) for raw in raw_balances) if r[0] is not None
    ]
    timings.append(f"balances={time.monotonic() - t0:.2f}s({len(receipt_balances)})")

    t0 = time.monotonic()
    raw_loans = _fetch_by_id_chunks(
        cur, SQL_STATEMENTS_RECEIPT_LOANS_BASE, child_receipt_ids, chunk_size=chunk_size
    )
    receipt_loans = [
        r for r in (normalize_pos_receipt_loan_row(raw) for raw in raw_loans) if r[0] is not None
    ]
    timings.append(f"loans={time.monotonic() - t0:.2f}s({len(receipt_loans)})")

    t0 = time.monotonic()
    raw_dps = _fetch_by_id_chunks(
        cur, SQL_STATEMENTS_DRIVER_PAYMENTS_BASE, child_receipt_ids, chunk_size=chunk_size
    )
    driver_payments = [
        r
        for r in (normalize_pos_receipt_driver_payment_row(raw) for raw in raw_dps)
        if r[0] is not None
    ]
    timings.append(f"dp={time.monotonic() - t0:.2f}s({len(driver_payments)})")

    drp_to_receipt: dict[int, int] = {dp[0]: dp[1] for dp in driver_payments}
    zero_dec = Decimal("0.00")
    activity_dps = [dp for dp in driver_payments if dp[5] != zero_dec or dp[6] != zero_dec]

    cc_drp_ids = list(dict.fromkeys(dp[0] for dp in activity_dps if dp[4] in (1093, 69)))
    # Include ALL DRPAYMENTIDs across all 5 statutory tax EXPTYPEs (9, 86, 1092, 1098, 1102)
    # including clearing/zero rows so zero TRIPDATA trips/cash are ever missed.
    trip_drp_ids = list(dict.fromkeys(dp[0] for dp in driver_payments if dp[4] in (9, 86, 1092, 1098, 1102)))
    ez_drp_ids = list(dict.fromkeys(dp[0] for dp in activity_dps if dp[4] == 5))
    ticket_drp_ids = list(dict.fromkeys(dp[0] for dp in activity_dps if dp[4] == 67))

    t0 = time.monotonic()
    if cc_drp_ids:
        raw_cc = _fetch_by_id_chunks(
            cur, SQL_STATEMENTS_CC_TRANS_BASE, cc_drp_ids, chunk_size=chunk_size
        )
        cc_trans = [
            normalize_pos_receipt_cc_tran_row(
                raw, receipt_id=drp_to_receipt.get(_clean_int(raw[1], default=0) or 0, 0)
            )
            for raw in raw_cc
            if _clean_int(raw[0]) is not None
        ]
    else:
        cc_trans = []
    timings.append(f"cc={time.monotonic() - t0:.2f}s({len(cc_trans)}/{len(cc_drp_ids)}dp)")

    t0 = time.monotonic()
    if trip_drp_ids:
        raw_trips = _fetch_by_id_chunks(
            cur, SQL_STATEMENTS_TRIPS_BASE, trip_drp_ids, chunk_size=chunk_size
        )
        dedup_trips_by_id: dict[int, tuple[tuple, datetime | None]] = {}
        for raw in raw_trips:
            tid = _clean_int(raw[0])
            drp_id = _clean_int(raw[1], default=0) or 0
            if tid is None or drp_id <= 0:
                continue
            pg_trip, pick_utc = normalize_pos_receipt_trip_row(
                raw, receipt_id=drp_to_receipt.get(drp_id, 0)
            )
            dedup_trips_by_id[tid] = (pg_trip, pick_utc)
        dedup_entries = list(dedup_trips_by_id.values())
        trip_rows = [entry[0] for entry in dedup_entries]
        trip_summaries = build_trip_summaries_from_trips(dedup_entries)
    else:
        trip_rows = []
        trip_summaries = []
    timings.append(f"trips={time.monotonic() - t0:.2f}s({len(trip_rows)}rows/{len(trip_summaries)}sum/{len(trip_drp_ids)}dp)")

    t0 = time.monotonic()
    if ez_drp_ids:
        raw_ez = _fetch_by_id_chunks(
            cur, SQL_STATEMENTS_EZPASS_BASE, ez_drp_ids, chunk_size=chunk_size
        )
        ezpass_rows = [
            normalize_pos_receipt_ezpass_row(
                raw, receipt_id=drp_to_receipt.get(_clean_int(raw[1], default=0) or 0, 0)
            )
            for raw in raw_ez
            if _clean_int(raw[0]) is not None
        ]
    else:
        ezpass_rows = []
    timings.append(f"ez={time.monotonic() - t0:.2f}s({len(ezpass_rows)}/{len(ez_drp_ids)}dp)")

    t0 = time.monotonic()
    if ticket_drp_ids:
        raw_tickets = _fetch_by_id_chunks(
            cur, SQL_STATEMENTS_TICKETS_BASE, ticket_drp_ids, chunk_size=chunk_size
        )
        ticket_rows = [
            normalize_pos_receipt_ticket_row(
                raw, receipt_id=drp_to_receipt.get(_clean_int(raw[1], default=0) or 0, 0)
            )
            for raw in raw_tickets
            if _clean_int(raw[0]) is not None
        ]
    else:
        ticket_rows = []
    timings.append(f"tickets={time.monotonic() - t0:.2f}s({len(ticket_rows)}/{len(ticket_drp_ids)}dp)")

    print(
        f"[statements:fetch] window={len(window_receipt_ids)} child_rids={len(child_receipt_ids)} "
        f"(skipped={skipped_count}, full={full_backfill}) | {' '.join(timings)}"
    )

    return {
        "pos_exptypes": exptypes,
        "pos_receipts": receipts,
        "pos_receipt_details": receipt_details,
        "pos_receipt_balances": receipt_balances,
        "pos_receipt_loans": receipt_loans,
        "pos_receipt_driver_payments": driver_payments,
        "pos_receipt_cc_trans": cc_trans,
        "pos_receipt_trip_summary": trip_summaries,
        "pos_receipt_trips": trip_rows,
        "pos_receipt_ezpass": ezpass_rows,
        "pos_receipt_tickets": ticket_rows,
    }


def is_pos_parts_table_empty(pg_conn: psycopg.Connection) -> bool:
    """Return True if pos_mirror.pos_parts_order_lines does not exist yet or has 0 rows."""
    try:
        with pg_conn.cursor() as cur:
            cur.execute("SELECT to_regclass('pos_mirror.pos_parts_order_lines');")
            reg = cur.fetchone()
            if not reg or not reg[0]:
                return True
            cur.execute("SELECT 1 FROM pos_mirror.pos_parts_order_lines LIMIT 1;")
            return cur.fetchone() is None
    except Exception:
        try:
            pg_conn.rollback()
        except Exception:
            pass
        return True


def fetch_parts_order_lines_chunked(
    cur,
    *,
    full_backfill: bool = False,
    parts_days: int = DEFAULT_PARTS_DAYS,
    chunk_size: int = PARTS_DETAIL_ID_CHUNK_SIZE,
) -> list[tuple]:
    """
    Fetch normalized parts order lines from Bekman's SQL Server:
      - full_backfill=True: chunks by ORDERDETAILID (10k/chunk) to backfill ~29k rows safely within 45s.
      - full_backfill=False: rolling `parts_days` on ORDERDATE/CLOSE_DATE + open orders (ORDERSTATUSID = 0).
    """
    rows: list[tuple] = []
    if full_backfill:
        cur.execute(SQL_PARTS_ORDER_LINES_BOUNDS)
        bounds = cur.fetchone()
        if not bounds or bounds[0] is None or bounds[1] is None:
            return []
        min_id = int(bounds[0])
        max_id = int(bounds[1])
        step = max(1, int(chunk_size))
        chunk_start = min_id
        while chunk_start <= max_id:
            chunk_end = min(chunk_start + step - 1, max_id)
            cur.execute(SQL_PARTS_ORDER_LINES_CHUNK, (chunk_start, chunk_end))
            for raw in cur.fetchall():
                norm = normalize_parts_order_line_row(raw)
                if norm[0] is not None:
                    rows.append(norm)
            chunk_start = chunk_end + 1
        return rows

    days = max(1, int(parts_days))
    cur.execute(SQL_PARTS_ORDER_LINES_INCREMENTAL, (days, days))
    for raw in cur.fetchall():
        norm = normalize_parts_order_line_row(raw)
        if norm[0] is not None:
            rows.append(norm)
    return rows


def should_sync_weekly_fares(pg_conn: psycopg.Connection, *, force: bool = False) -> bool:
    """Return True if weekly fares should run (forced, never synced, or older than 60 minutes)."""
    if force:
        return True
    try:
        with pg_conn.cursor() as cur:
            cur.execute(
                """
                SELECT last_success_at
                FROM pos_mirror.pos_sync_heartbeat
                WHERE job_name = %s;
                """,
                (WEEKLY_FARES_JOB_NAME,),
            )
            row = cur.fetchone()
    except Exception:
        return True
    if not row or not row[0]:
        return True
    age = (datetime.now(dt_timezone.utc) - row[0]).total_seconds()
    return age >= WEEKLY_FARES_THROTTLE_SECONDS


# ============================================================================
# Database Connections
# ============================================================================

def get_sqlserver_connection():
    """Open a read-only pyodbc connection to legacy SQL Server with 45s timeout."""
    import pyodbc  # Lazy import so Django/pytest venv doesn't require pyodbc

    driver = os.getenv("POS_SQLSERVER_DRIVER", "ODBC Driver 18 for SQL Server")
    host = os.getenv("POS_SQLSERVER_HOST", "").strip()
    port = os.getenv("POS_SQLSERVER_PORT", "1433").strip()
    database = os.getenv("POS_SQLSERVER_DB", "").strip()
    user = os.getenv("POS_SQLSERVER_USER", "").strip()
    password = os.getenv("POS_SQLSERVER_PASSWORD", "")
    encrypt = os.getenv("POS_SQLSERVER_ENCRYPT", "yes").strip()
    trust_cert = os.getenv("POS_SQLSERVER_TRUST_CERT", "yes").strip()

    if not all([host, database, user]):
        raise RuntimeError(
            "Missing POS SQL Server configuration. Set POS_SQLSERVER_HOST, "
            "POS_SQLSERVER_DB, POS_SQLSERVER_USER, and POS_SQLSERVER_PASSWORD in .env."
        )

    conn_str = (
        f"DRIVER={{{driver}}};"
        f"SERVER={host},{port};"
        f"DATABASE={database};"
        f"UID={user};"
        f"PWD={password};"
        f"Encrypt={encrypt};"
        f"TrustServerCertificate={trust_cert};"
        f"ApplicationIntent=ReadOnly;"
    )
    conn = pyodbc.connect(conn_str, timeout=QUERY_TIMEOUT_SECONDS, readonly=True)
    conn.timeout = QUERY_TIMEOUT_SECONDS
    return conn


def get_postgres_sync_connection(dbname: str | None = None) -> psycopg.Connection:
    """Connect strictly as the least-privilege `sync_writer` Postgres role."""
    return psycopg.connect(
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5433")),
        dbname=dbname or os.getenv("POSTGRES_DB", "fleet_2_0"),
        user=os.getenv("DB_SYNC_WRITER_USER", "sync_writer"),
        password=os.getenv("DB_SYNC_WRITER_PASSWORD", "fleet_local_syncwriter_pass"),
        sslmode=os.getenv("POSTGRES_SSLMODE", "prefer"),
        connect_timeout=QUERY_TIMEOUT_SECONDS,
    )


def fetch_receipt_summaries_chunked(
    cur,
    *,
    receipt_days: int = DEFAULT_RECEIPT_DAYS,
    chunk_size: int = RECEIPT_ID_CHUNK_SIZE,
) -> list[tuple]:
    """
    2-step chunked receipt sync avoiding expensive V_RECEIPT JOIN DRIVERPAYMENT scans:
      Step A: Fetch recent V_RECEIPT headers (~0.3s).
      Step B: Query DRIVERPAYMENT in 1,000-RECEIPTID BETWEEN chunks (~1.5-2s/chunk)
              and merge sums onto headers in Python.
    """
    cur.execute(SQL_RECEIPT_HEADERS, (max(1, int(receipt_days)),))
    header_rows = cur.fetchall()
    if not header_rows:
        return []

    parsed_headers: list[tuple] = []
    receipt_ids: list[int] = []
    for row in header_rows:
        vals = list(row)
        rid = _clean_int(vals[0], default=0) or 0
        if rid <= 0 or vals[1] is None:
            continue
        parsed_headers.append(
            (rid, vals[1], vals[2], vals[3], vals[4], vals[5])
        )
        receipt_ids.append(rid)

    if not receipt_ids:
        return []

    min_id = min(receipt_ids)
    max_id = max(receipt_ids)
    step = max(1, int(chunk_size))
    expenses_by_rid: dict[int, tuple] = {}

    chunk_start = min_id
    while chunk_start <= max_id:
        chunk_end = min(chunk_start + step - 1, max_id)
        cur.execute(SQL_RECEIPT_EXPENSES_CHUNK, (chunk_start, chunk_end))
        for exp_row in cur.fetchall():
            exp_vals = list(exp_row)
            erid = _clean_int(exp_vals[0], default=0) or 0
            if erid > 0:
                expenses_by_rid[erid] = (
                    exp_vals[1],
                    exp_vals[2],
                    exp_vals[3],
                    exp_vals[4],
                    exp_vals[5],
                )
        chunk_start = chunk_end + 1

    zero_exp = (
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
        Decimal("0.00"),
    )
    summaries: list[tuple] = []
    for hdr in parsed_headers:
        exp = expenses_by_rid.get(hdr[0], zero_exp)
        norm = normalize_receipt_summary_row((*hdr, *exp))
        if norm[0] and norm[1] is not None:
            summaries.append(norm)
    return summaries


def fetch_weekly_fares_chunked(
    cur,
    *,
    fares_days: int = DEFAULT_FARES_DAYS,
    today_et: date | None = None,
) -> list[tuple]:
    """
    Fetch weekly fare aggregates from dbo.V_triplog:
      - <= 45 days (default 35): single fast query (~0.9s).
      - > 45 days: Monday-aligned 28-day (<= 30-day) chunks combined by week_end
        in Python so manual backfills never hit ODBC query timeouts.
    """
    days = max(1, int(fares_days))
    if days <= FARES_SINGLE_QUERY_MAX_DAYS:
        cur.execute(SQL_WEEKLY_FARES, (days,))
        return [
            row
            for row in (normalize_weekly_fare_row(r) for r in cur.fetchall())
            if row[0] is not None
        ]

    ref_today = today_et or datetime.now(dt_timezone.utc).astimezone(EASTERN_TZ).date()
    raw_start = ref_today - timedelta(days=days)
    # Align to Monday on or before raw_start so every Mon-Sun week falls cleanly inside one 28-day chunk
    chunk_start = raw_start - timedelta(days=raw_start.weekday())
    upper_bound = ref_today + timedelta(days=1)

    combined: dict[date, dict[str, Any]] = {}
    while chunk_start < upper_bound:
        chunk_end = min(chunk_start + timedelta(days=FARES_CHUNK_DAYS), upper_bound)
        cur.execute(SQL_WEEKLY_FARES_RANGE, (chunk_start, chunk_end))
        for raw_row in cur.fetchall():
            norm = normalize_weekly_fare_row(raw_row)
            w_end = norm[0]
            if w_end is None:
                continue
            bucket = combined.get(w_end)
            if bucket is None:
                combined[w_end] = {
                    "medallions_running": norm[1],
                    "drivers": norm[2],
                    "trips": norm[3],
                    "total_amount": norm[4],
                }
            else:
                bucket["medallions_running"] = max(bucket["medallions_running"], norm[1])
                bucket["drivers"] = max(bucket["drivers"], norm[2])
                bucket["trips"] += norm[3]
                bucket["total_amount"] += norm[4]
        chunk_start = chunk_end

    result: list[tuple] = []
    for w_end in sorted(combined.keys()):
        b = combined[w_end]
        result.append(
            normalize_weekly_fare_row(
                (w_end, b["medallions_running"], b["drivers"], b["trips"], b["total_amount"])
            )
        )
    return result


def fetch_pos_data(
    sql_conn,
    *,
    receipt_days: int = DEFAULT_RECEIPT_DAYS,
    fares_days: int = DEFAULT_FARES_DAYS,
    accident_days: int = DEFAULT_ACCIDENT_DAYS,
    toll_days: int = DEFAULT_TOLL_DAYS,
    parts_days: int = DEFAULT_PARTS_DAYS,
    statement_days: int = DEFAULT_STATEMENT_DAYS,
    full_parts: bool = False,
    full_statement_backfill: bool = False,
    existing_complete_statement_receipt_ids: set[int] | None = None,
    include_weekly_fares: bool = True,
) -> dict[str, Any]:
    """Fetch and normalize all allowlisted datasets from SQL Server."""
    cur = sql_conn.cursor()
    cur.execute(SQL_OWNERS)
    owners = [normalize_owner_row(r) for r in cur.fetchall()]

    cur.execute(SQL_MEDALLIONS)
    medallions = [normalize_medallion_row(r) for r in cur.fetchall()]

    cur.execute(SQL_DRIVERS)
    drivers = [normalize_driver_row(r) for r in cur.fetchall()]

    cur.execute(SQL_DRIVER_PRESETS)
    presets = [normalize_preset_row(r) for r in cur.fetchall()]

    cur.execute(SQL_SAVINGS_TRANSACTIONS)
    savings_transactions = [normalize_savings_transaction_row(r) for r in cur.fetchall()]

    cur.execute(SQL_DRIVER_BALANCES)
    driver_balances = [normalize_driver_balance_row(r) for r in cur.fetchall()]

    cur.execute(SQL_DRIVER_LIVE_METRICS)
    driver_live_metrics = [
        row
        for row in (normalize_driver_live_metric_row(r) for r in cur.fetchall())
        if row[0]
    ]

    cur.execute(SQL_DRIVER_LEASE_CARDS)
    driver_lease_cards = [
        row
        for row in (normalize_driver_lease_card_row(r) for r in cur.fetchall())
        if row[0] and row[1]
    ]

    receipt_summaries = fetch_receipt_summaries_chunked(
        cur,
        receipt_days=receipt_days,
    )

    weekly_fares: list[tuple] | None = None
    if include_weekly_fares:
        weekly_fares = fetch_weekly_fares_chunked(
            cur,
            fares_days=fares_days,
        )

    cur.execute(SQL_ACCIDENTS, (max(1, int(accident_days)),))
    accidents = [
        row
        for row in (normalize_accident_row(r) for r in cur.fetchall())
        if row[0] and row[1] is not None and row[2] is not None
    ]

    cur.execute(SQL_UNASSIGNED_TOLLS, (max(1, int(toll_days)),))
    unassigned_tolls = normalize_unassigned_toll_rows(cur.fetchall())

    parts_order_lines = fetch_parts_order_lines_chunked(
        cur,
        full_backfill=full_parts,
        parts_days=parts_days,
    )

    statement_data = fetch_statement_data_chunked(
        cur,
        statement_days=statement_days,
        existing_complete_receipt_ids=existing_complete_statement_receipt_ids,
        full_backfill=full_statement_backfill,
    )

    cur.close()
    return {
        "owners": owners,
        "medallions": medallions,
        "drivers": drivers,
        "presets": presets,
        "savings_transactions": savings_transactions,
        "driver_balances": driver_balances,
        "driver_live_metrics": driver_live_metrics,
        "driver_lease_cards": driver_lease_cards,
        "receipt_summaries": receipt_summaries,
        "weekly_fares": weekly_fares,
        "accidents": accidents,
        "unassigned_tolls": unassigned_tolls,
        "parts_order_lines": parts_order_lines,
        "statement_data": statement_data,
    }


# ============================================================================
# PostgreSQL Transactional Upsert & Error Heartbeat Recording
# ============================================================================

def _savings_sort_key(row: tuple) -> tuple:
    return (
        row[1],                # transaction_date
        row[0] or 0,           # driver_id
        row[3] or "",          # receipt_id
        row[2] or Decimal("0.00"),  # amount
        row[4] or "",          # driver_name
        row[5] or "",          # hack_license
    )


def _driver_balance_sort_key(row: tuple) -> tuple:
    return (
        row[4] or Decimal("0.00"),  # balance ASC (most negative first)
        row[1] or "",               # medallion_no
        row[3] or "",               # hack_license
        row[2] or "",               # driver_name
        row[5] or "",               # lease_type
        str(row[0] or ""),          # balance_date
    )


def _dedupe_live_metrics(rows: list[tuple]) -> list[tuple]:
    """Deduplicate live metric rows by hack_license (PK) cleanly before DB sync."""
    by_hack: dict[str, tuple] = {}
    for row in rows:
        hack = (row[0] or "").strip().upper()
        if not hack:
            continue
        existing = by_hack.get(hack)
        if existing is None or (row[2] + row[3]) > (existing[2] + existing[3]):
            by_hack[hack] = (hack, row[1], row[2], row[3])
    return sorted(by_hack.values(), key=lambda r: r[0])


def _dedupe_driver_lease_cards(rows: list[tuple]) -> list[tuple]:
    """Deduplicate lease card rows by (medallion_no, hack_license), keeping the newest card_dated."""
    by_key: dict[tuple[str, str], tuple] = {}
    for row in rows:
        med = (row[0] or "").strip().upper()
        hack = (row[1] or "").strip().upper()
        if not med or not hack:
            continue
        key = (med, hack)
        existing = by_key.get(key)
        if existing is None:
            by_key[key] = (med, hack, row[2], row[3], row[4], row[5])
        else:
            new_dt = row[4]
            old_dt = existing[4]
            if new_dt is not None and (old_dt is None or new_dt > old_dt):
                by_key[key] = (med, hack, row[2], row[3], row[4], row[5])
    return sorted(by_key.values(), key=lambda r: (r[0], r[1]))


def _execute_values_batched(
    cur,
    prefix_sql: str,
    row_placeholder: str,
    suffix_sql: str,
    rows: list[tuple],
    *,
    page_size: int = PG_UPSERT_PAGE_SIZE,
) -> int:
    """
    Execute multi-row batched VALUES upserts (500 rows/statement) on psycopg v3,
    providing execute_values(..., page_size=500) throughput without row-by-row round-trips.
    """
    if not rows:
        return 0
    modified = 0
    for idx in range(0, len(rows), page_size):
        batch = rows[idx : idx + page_size]
        values_sql = ", ".join(row_placeholder for _ in batch)
        flat_params = [col for row in batch for col in row]
        cur.execute(f"{prefix_sql} {values_sql} {suffix_sql}", flat_params)
        modified += max(0, cur.rowcount)
    return modified


def _dedupe_by_first_key(rows: list[tuple]) -> list[tuple]:
    """Deduplicate tuples by their primary key at index 0 before multi-row ON CONFLICT upserts."""
    by_pk: dict[Any, tuple] = {}
    for row in rows:
        if row and row[0] is not None:
            by_pk[row[0]] = row
    return list(by_pk.values())


def _copy_upsert_via_temp_table(
    cur,
    target_table: str,
    columns: tuple[str, ...] | list[str],
    pk_columns: tuple[str, ...] | list[str],
    update_columns: tuple[str, ...] | list[str],
    rows: list[tuple],
) -> int:
    """
    High-throughput WAN upsert via psycopg3 COPY -> TEMP TABLE -> single set-based
    INSERT ... ON CONFLICT DO UPDATE WHERE (...) IS DISTINCT FROM (...).
    - Deduplicates by `pk_columns` BEFORE COPY so ON CONFLICT never raises CardinalityViolation.
    - Drops `synced_at` from the temp table so COPY streams strictly data columns and
      the final INSERT stamps `synced_at = NOW()`.
    """
    if not rows:
        return 0

    col_list_seq = list(columns)
    pk_list_seq = list(pk_columns)
    upd_list_seq = list(update_columns)
    pk_indices = [col_list_seq.index(pk) for pk in pk_list_seq]

    deduped_map: dict[tuple[Any, ...], tuple] = {}
    for row in rows:
        if not row:
            continue
        key = tuple(row[i] for i in pk_indices)
        if any(v is None for v in key):
            continue
        deduped_map[key] = row

    deduped_rows = list(deduped_map.values())
    if not deduped_rows:
        return 0

    short_name = target_table.split(".")[-1]
    temp_table = f"tmp_{short_name}"
    col_csv = ", ".join(col_list_seq)
    pk_csv = ", ".join(pk_list_seq)

    cur.execute(f"DROP TABLE IF EXISTS pg_temp.{temp_table};")
    cur.execute(f"CREATE TEMP TABLE {temp_table} (LIKE {target_table}) ON COMMIT DROP;")
    cur.execute(f"ALTER TABLE pg_temp.{temp_table} DROP COLUMN IF EXISTS synced_at;")

    with cur.copy(f"COPY pg_temp.{temp_table} ({col_csv}) FROM STDIN") as copy:
        for row in deduped_rows:
            copy.write_row(row)

    if upd_list_seq:
        set_clause = ",\n".join(f"    {c} = EXCLUDED.{c}" for c in upd_list_seq)
        lhs_cols = ", ".join(f"{target_table}.{c}" for c in upd_list_seq)
        rhs_cols = ", ".join(f"EXCLUDED.{c}" for c in upd_list_seq)
        if len(upd_list_seq) == 1:
            distinct_clause = f"{lhs_cols} IS DISTINCT FROM {rhs_cols}"
        else:
            distinct_clause = f"({lhs_cols}) IS DISTINCT FROM ({rhs_cols})"
        merge_sql = f"""
            INSERT INTO {target_table} ({col_csv}, synced_at)
            SELECT {col_csv}, NOW()
            FROM pg_temp.{temp_table}
            ON CONFLICT ({pk_csv}) DO UPDATE SET
            {set_clause},
                synced_at = NOW()
            WHERE {distinct_clause};
        """
    else:
        merge_sql = f"""
            INSERT INTO {target_table} ({col_csv}, synced_at)
            SELECT {col_csv}, NOW()
            FROM pg_temp.{temp_table}
            ON CONFLICT ({pk_csv}) DO NOTHING;
        """

    cur.execute(merge_sql)
    return max(0, cur.rowcount)


def upsert_pos_mirror(
    pg_conn: psycopg.Connection,
    *,
    owners: list[tuple],
    medallions: list[tuple],
    drivers: list[tuple],
    presets: list[tuple],
    savings_transactions: list[tuple] | None = None,
    driver_balances: list[tuple] | None = None,
    driver_live_metrics: list[tuple] | None = None,
    driver_lease_cards: list[tuple] | None = None,
    receipt_summaries: list[tuple] | None = None,
    weekly_fares: list[tuple] | None = None,
    accidents: list[tuple] | None = None,
    unassigned_tolls: list[tuple] | None = None,
    parts_order_lines: list[tuple] | None = None,
    statement_data: dict[str, list[tuple]] | None = None,
    statement_prune_days: int = DEFAULT_STATEMENT_PRUNE_DAYS,
) -> dict[str, int]:
    """
    Batch-upsert all pos_mirror tables (skipping unchanged tuples via
    IS DISTINCT FROM to minimize WAL and heap bloat), soft-delete stale presets
    missing from the active POS list, refresh savings/balance/live-metric/lease-card
    and unassigned-toll mirror tables only when changed, upsert receipt summaries,
    weekly fares, accidents & parts order lines cleanly, and update pos_sync_heartbeat
    in one transaction.
    """
    owners_modified = 0
    medallions_modified = 0
    drivers_modified = 0
    presets_modified = 0
    soft_deleted_presets = 0
    savings_modified = 0
    balances_modified = 0
    live_metrics_modified = 0
    lease_cards_modified = 0
    receipts_modified = 0
    weekly_fares_modified = 0
    accidents_modified = 0
    unassigned_tolls_modified = 0
    parts_order_lines_modified = 0
    statement_rows_count = 0
    statement_rows_modified = 0
    savings_count = len(savings_transactions) if savings_transactions else 0
    balances_count = len(driver_balances) if driver_balances is not None else 0
    live_metrics_count = len(driver_live_metrics) if driver_live_metrics is not None else 0
    lease_cards_count = len(driver_lease_cards) if driver_lease_cards is not None else 0
    receipts_count = len(receipt_summaries) if receipt_summaries is not None else 0
    weekly_fares_count = len(weekly_fares) if weekly_fares is not None else 0
    accidents_count = len(accidents) if accidents is not None else 0
    unassigned_tolls_count = len(unassigned_tolls) if unassigned_tolls is not None else 0
    parts_order_lines_count = len(parts_order_lines) if parts_order_lines is not None else 0

    with pg_conn.cursor() as cur:
        ensure_pos_medallions_inspection_columns(cur)
        ensure_pos_savings_transactions_table(cur)
        ensure_pos_balance_tables(cur)
        ensure_pos_driver_lease_cards_table(cur)
        ensure_pos_csuite_tables(cur)
        ensure_pos_accidents_table(cur)
        ensure_pos_unassigned_tolls_table(cur)
        ensure_pos_parts_order_lines_table(cur)
        ensure_pos_statement_tables(cur)
        if owners:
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
                    synced_at = NOW()
                WHERE (
                    pos_owners.owner_name,
                    pos_owners.officer_name,
                    pos_owners.status_id,
                    pos_owners.status,
                    pos_owners.tco,
                    pos_owners.corp_email,
                    pos_owners.cell_phone,
                    pos_owners.phone,
                    pos_owners.address,
                    pos_owners.city,
                    pos_owners.state,
                    pos_owners.zip,
                    pos_owners.a_num,
                    pos_owners.sms_enabled,
                    pos_owners.date_hire,
                    pos_owners.pos_exp_date,
                    pos_owners.pos_note
                ) IS DISTINCT FROM (
                    EXCLUDED.owner_name,
                    EXCLUDED.officer_name,
                    EXCLUDED.status_id,
                    EXCLUDED.status,
                    EXCLUDED.tco,
                    EXCLUDED.corp_email,
                    EXCLUDED.cell_phone,
                    EXCLUDED.phone,
                    EXCLUDED.address,
                    EXCLUDED.city,
                    EXCLUDED.state,
                    EXCLUDED.zip,
                    EXCLUDED.a_num,
                    EXCLUDED.sms_enabled,
                    EXCLUDED.date_hire,
                    EXCLUDED.pos_exp_date,
                    EXCLUDED.pos_note
                );
                """,
                owners,
            )
            owners_modified = max(0, cur.rowcount)

        if medallions:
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
                    wcomp_policy, wcomp_policy_to, pos_note,
                    tlc_inspection, mile_run, state_inspection,
                    tlc_inspection_date, mile_run_date, state_inspection_date, date_hire, synced_at
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s, NOW()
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
                    tlc_inspection = EXCLUDED.tlc_inspection,
                    mile_run = EXCLUDED.mile_run,
                    state_inspection = EXCLUDED.state_inspection,
                    tlc_inspection_date = EXCLUDED.tlc_inspection_date,
                    mile_run_date = EXCLUDED.mile_run_date,
                    state_inspection_date = EXCLUDED.state_inspection_date,
                    date_hire = EXCLUDED.date_hire,
                    synced_at = NOW()
                WHERE (
                    pos_medallions.medallion_no,
                    pos_medallions.plate,
                    pos_medallions.vin,
                    pos_medallions.make_year,
                    pos_medallions.maker,
                    pos_medallions.model,
                    pos_medallions.wav_accessible,
                    pos_medallions.ezpass_num,
                    pos_medallions.status_id,
                    pos_medallions.status,
                    pos_medallions.owner_id,
                    pos_medallions.owner_name,
                    pos_medallions.company_name,
                    pos_medallions.owner_email,
                    pos_medallions.address,
                    pos_medallions.city,
                    pos_medallions.state,
                    pos_medallions.zip,
                    pos_medallions.mail_address,
                    pos_medallions.mail_city,
                    pos_medallions.mail_state,
                    pos_medallions.mail_zip,
                    pos_medallions.dr_manager_id,
                    pos_medallions.dr_manager_lease,
                    pos_medallions.man_driver,
                    pos_medallions.current_driver_id,
                    pos_medallions.date_checkout,
                    pos_medallions.tlc_inspection_due,
                    pos_medallions.milerun_due,
                    pos_medallions.state_insp_due,
                    pos_medallions.registr_exp,
                    pos_medallions.ins_company,
                    pos_medallions.ins_policy,
                    pos_medallions.ins_policy_to,
                    pos_medallions.wcomp_company,
                    pos_medallions.wcomp_policy,
                    pos_medallions.wcomp_policy_to,
                    pos_medallions.pos_note,
                    pos_medallions.tlc_inspection,
                    pos_medallions.mile_run,
                    pos_medallions.state_inspection,
                    pos_medallions.tlc_inspection_date,
                    pos_medallions.mile_run_date,
                    pos_medallions.state_inspection_date,
                    pos_medallions.date_hire
                ) IS DISTINCT FROM (
                    EXCLUDED.medallion_no,
                    EXCLUDED.plate,
                    EXCLUDED.vin,
                    EXCLUDED.make_year,
                    EXCLUDED.maker,
                    EXCLUDED.model,
                    EXCLUDED.wav_accessible,
                    EXCLUDED.ezpass_num,
                    EXCLUDED.status_id,
                    EXCLUDED.status,
                    EXCLUDED.owner_id,
                    EXCLUDED.owner_name,
                    EXCLUDED.company_name,
                    EXCLUDED.owner_email,
                    EXCLUDED.address,
                    EXCLUDED.city,
                    EXCLUDED.state,
                    EXCLUDED.zip,
                    EXCLUDED.mail_address,
                    EXCLUDED.mail_city,
                    EXCLUDED.mail_state,
                    EXCLUDED.mail_zip,
                    EXCLUDED.dr_manager_id,
                    EXCLUDED.dr_manager_lease,
                    EXCLUDED.man_driver,
                    EXCLUDED.current_driver_id,
                    EXCLUDED.date_checkout,
                    EXCLUDED.tlc_inspection_due,
                    EXCLUDED.milerun_due,
                    EXCLUDED.state_insp_due,
                    EXCLUDED.registr_exp,
                    EXCLUDED.ins_company,
                    EXCLUDED.ins_policy,
                    EXCLUDED.ins_policy_to,
                    EXCLUDED.wcomp_company,
                    EXCLUDED.wcomp_policy,
                    EXCLUDED.wcomp_policy_to,
                    EXCLUDED.pos_note,
                    EXCLUDED.tlc_inspection,
                    EXCLUDED.mile_run,
                    EXCLUDED.state_inspection,
                    EXCLUDED.tlc_inspection_date,
                    EXCLUDED.mile_run_date,
                    EXCLUDED.state_inspection_date,
                    EXCLUDED.date_hire
                );
                """,
                medallions,
            )
            medallions_modified = max(0, cur.rowcount)

        if drivers:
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
                    synced_at = NOW()
                WHERE (
                    pos_drivers.first_name,
                    pos_drivers.last_name,
                    pos_drivers.middle_initial,
                    pos_drivers.nickname,
                    pos_drivers.cell_phone,
                    pos_drivers.home_phone,
                    pos_drivers.email,
                    pos_drivers.hack_license,
                    pos_drivers.tlc_exp,
                    pos_drivers.dmv_license,
                    pos_drivers.dmv_state,
                    pos_drivers.dmv_exp,
                    pos_drivers.date_hire,
                    pos_drivers.status_id,
                    pos_drivers.balance,
                    pos_drivers.medallion_no,
                    pos_drivers.plate,
                    pos_drivers.lease_type_id,
                    pos_drivers.lease_type_txt,
                    pos_drivers.driver_rate,
                    pos_drivers.deposit,
                    pos_drivers.compliance,
                    pos_drivers.pause,
                    pos_drivers.alert,
                    pos_drivers.alert_message,
                    pos_drivers.pos_note
                ) IS DISTINCT FROM (
                    EXCLUDED.first_name,
                    EXCLUDED.last_name,
                    EXCLUDED.middle_initial,
                    EXCLUDED.nickname,
                    EXCLUDED.cell_phone,
                    EXCLUDED.home_phone,
                    EXCLUDED.email,
                    EXCLUDED.hack_license,
                    EXCLUDED.tlc_exp,
                    EXCLUDED.dmv_license,
                    EXCLUDED.dmv_state,
                    EXCLUDED.dmv_exp,
                    EXCLUDED.date_hire,
                    EXCLUDED.status_id,
                    EXCLUDED.balance,
                    EXCLUDED.medallion_no,
                    EXCLUDED.plate,
                    EXCLUDED.lease_type_id,
                    EXCLUDED.lease_type_txt,
                    EXCLUDED.driver_rate,
                    EXCLUDED.deposit,
                    EXCLUDED.compliance,
                    EXCLUDED.pause,
                    EXCLUDED.alert,
                    EXCLUDED.alert_message,
                    EXCLUDED.pos_note
                );
                """,
                drivers,
            )
            drivers_modified = max(0, cur.rowcount)

        if presets:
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
                    synced_at = NOW()
                WHERE (
                    pos_driver_presets.driver_id,
                    pos_driver_presets.expense_type_id,
                    pos_driver_presets.expense_type,
                    pos_driver_presets.amount,
                    pos_driver_presets.su_amount,
                    pos_driver_presets.date_from,
                    pos_driver_presets.date_to,
                    pos_driver_presets.period,
                    pos_driver_presets.day_of_period,
                    pos_driver_presets.per_type,
                    pos_driver_presets.total_amount,
                    pos_driver_presets.amount_left,
                    pos_driver_presets.pause,
                    pos_driver_presets.deleted,
                    pos_driver_presets.note
                ) IS DISTINCT FROM (
                    EXCLUDED.driver_id,
                    EXCLUDED.expense_type_id,
                    EXCLUDED.expense_type,
                    EXCLUDED.amount,
                    EXCLUDED.su_amount,
                    EXCLUDED.date_from,
                    EXCLUDED.date_to,
                    EXCLUDED.period,
                    EXCLUDED.day_of_period,
                    EXCLUDED.per_type,
                    EXCLUDED.total_amount,
                    EXCLUDED.amount_left,
                    EXCLUDED.pause,
                    EXCLUDED.deleted,
                    EXCLUDED.note
                );
                """,
                presets,
            )
            presets_modified = max(0, cur.rowcount)

            # Mark any previously synced active presets absent from the POS active list as deleted
            active_preset_ids = [row[0] for row in presets if row[0] is not None]
            if active_preset_ids:
                cur.execute(
                    """
                    UPDATE pos_mirror.pos_driver_presets
                    SET deleted = TRUE,
                        synced_at = NOW()
                    WHERE deleted = FALSE
                      AND driver_preset_id <> ALL(%s);
                    """,
                    (active_preset_ids,),
                )
                soft_deleted_presets = max(0, cur.rowcount)

        if savings_transactions:
            incoming_sorted = sorted(savings_transactions, key=_savings_sort_key)
            cur.execute(
                """
                SELECT driver_id, transaction_date, amount, receipt_id, driver_name, hack_license
                FROM pos_mirror.pos_savings_transactions;
                """
            )
            existing_sorted = sorted(cur.fetchall(), key=_savings_sort_key)
            if existing_sorted != incoming_sorted:
                cur.execute("DELETE FROM pos_mirror.pos_savings_transactions;")
                cur.executemany(
                    """
                    INSERT INTO pos_mirror.pos_savings_transactions (
                        driver_id, transaction_date, amount, receipt_id,
                        driver_name, hack_license, synced_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, NOW());
                    """,
                    incoming_sorted,
                )
                savings_modified = len(incoming_sorted)

        if driver_balances is not None:
            incoming_balances = sorted(driver_balances, key=_driver_balance_sort_key)
            cur.execute(
                """
                SELECT balance_date, medallion_no, driver_name, hack_license, balance, lease_type
                FROM pos_mirror.pos_driver_balances;
                """
            )
            existing_balances = sorted(cur.fetchall(), key=_driver_balance_sort_key)
            if existing_balances != incoming_balances:
                cur.execute("DELETE FROM pos_mirror.pos_driver_balances;")
                if incoming_balances:
                    cur.executemany(
                        """
                        INSERT INTO pos_mirror.pos_driver_balances (
                            balance_date, medallion_no, driver_name, hack_license,
                            balance, lease_type, synced_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, NOW());
                        """,
                        incoming_balances,
                    )
                balances_modified = max(len(incoming_balances), len(existing_balances))

        if driver_live_metrics is not None:
            incoming_metrics = _dedupe_live_metrics(driver_live_metrics)
            cur.execute(
                """
                SELECT hack_license, medallion_no, cc_unsettled_7d, installments_remaining
                FROM pos_mirror.pos_driver_live_metrics
                ORDER BY hack_license ASC;
                """
            )
            existing_metrics = cur.fetchall()
            if existing_metrics != incoming_metrics:
                cur.execute("DELETE FROM pos_mirror.pos_driver_live_metrics;")
                if incoming_metrics:
                    cur.executemany(
                        """
                        INSERT INTO pos_mirror.pos_driver_live_metrics (
                            hack_license, medallion_no, cc_unsettled_7d,
                            installments_remaining, synced_at
                        )
                        VALUES (%s, %s, %s, %s, NOW());
                        """,
                        incoming_metrics,
                    )
                live_metrics_modified = max(len(incoming_metrics), len(existing_metrics))

        if driver_lease_cards is not None:
            incoming_lease_cards = _dedupe_driver_lease_cards(driver_lease_cards)
            lease_cards_count = len(incoming_lease_cards)
            cur.execute(
                """
                SELECT medallion_no, hack_license, driver_name, dr_lic, card_dated, status_id
                FROM pos_mirror.pos_driver_lease_cards
                ORDER BY medallion_no ASC, hack_license ASC;
                """
            )
            existing_lease_cards = cur.fetchall()
            if existing_lease_cards != incoming_lease_cards:
                cur.execute("DELETE FROM pos_mirror.pos_driver_lease_cards;")
                if incoming_lease_cards:
                    cur.executemany(
                        """
                        INSERT INTO pos_mirror.pos_driver_lease_cards (
                            medallion_no, hack_license, driver_name,
                            dr_lic, card_dated, status_id, synced_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, NOW());
                        """,
                        incoming_lease_cards,
                    )
                lease_cards_modified = max(len(incoming_lease_cards), len(existing_lease_cards))

        if receipt_summaries:
            deduped_receipts = _dedupe_by_first_key(receipt_summaries)
            receipts_count = len(deduped_receipts)
            receipts_modified = _execute_values_batched(
                cur,
                """
                INSERT INTO pos_mirror.pos_receipt_summaries (
                    receipt_id, receipt_date, medallion_no, hack_license, driver_name,
                    payment_amount, cc_card_amount, medallion_lease_amount,
                    ez_pass_amount, ticket_amount, savings_amount, synced_at
                )
                VALUES
                """,
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())",
                """
                ON CONFLICT (receipt_id) DO UPDATE SET
                    receipt_date = EXCLUDED.receipt_date,
                    medallion_no = EXCLUDED.medallion_no,
                    hack_license = EXCLUDED.hack_license,
                    driver_name = EXCLUDED.driver_name,
                    payment_amount = EXCLUDED.payment_amount,
                    cc_card_amount = EXCLUDED.cc_card_amount,
                    medallion_lease_amount = EXCLUDED.medallion_lease_amount,
                    ez_pass_amount = EXCLUDED.ez_pass_amount,
                    ticket_amount = EXCLUDED.ticket_amount,
                    savings_amount = EXCLUDED.savings_amount,
                    synced_at = NOW()
                WHERE (
                    pos_mirror.pos_receipt_summaries.receipt_date,
                    pos_mirror.pos_receipt_summaries.medallion_no,
                    pos_mirror.pos_receipt_summaries.hack_license,
                    pos_mirror.pos_receipt_summaries.driver_name,
                    pos_mirror.pos_receipt_summaries.payment_amount,
                    pos_mirror.pos_receipt_summaries.cc_card_amount,
                    pos_mirror.pos_receipt_summaries.medallion_lease_amount,
                    pos_mirror.pos_receipt_summaries.ez_pass_amount,
                    pos_mirror.pos_receipt_summaries.ticket_amount,
                    pos_mirror.pos_receipt_summaries.savings_amount
                ) IS DISTINCT FROM (
                    EXCLUDED.receipt_date,
                    EXCLUDED.medallion_no,
                    EXCLUDED.hack_license,
                    EXCLUDED.driver_name,
                    EXCLUDED.payment_amount,
                    EXCLUDED.cc_card_amount,
                    EXCLUDED.medallion_lease_amount,
                    EXCLUDED.ez_pass_amount,
                    EXCLUDED.ticket_amount,
                    EXCLUDED.savings_amount
                );
                """,
                deduped_receipts,
                page_size=PG_UPSERT_PAGE_SIZE,
            )

        if weekly_fares is not None:
            if weekly_fares:
                deduped_fares = _dedupe_by_first_key(weekly_fares)
                weekly_fares_count = len(deduped_fares)
                weekly_fares_modified = _execute_values_batched(
                    cur,
                    """
                    INSERT INTO pos_mirror.pos_weekly_fares (
                        week_end, medallions_running, drivers, trips,
                        total_amount, avg_total_fares, synced_at
                    )
                    VALUES
                    """,
                    "(%s, %s, %s, %s, %s, %s, NOW())",
                    """
                    ON CONFLICT (week_end) DO UPDATE SET
                        medallions_running = EXCLUDED.medallions_running,
                        drivers = EXCLUDED.drivers,
                        trips = EXCLUDED.trips,
                        total_amount = EXCLUDED.total_amount,
                        avg_total_fares = EXCLUDED.avg_total_fares,
                        synced_at = NOW()
                    WHERE (
                        pos_mirror.pos_weekly_fares.medallions_running,
                        pos_mirror.pos_weekly_fares.drivers,
                        pos_mirror.pos_weekly_fares.trips,
                        pos_mirror.pos_weekly_fares.total_amount,
                        pos_mirror.pos_weekly_fares.avg_total_fares
                    ) IS DISTINCT FROM (
                        EXCLUDED.medallions_running,
                        EXCLUDED.drivers,
                        EXCLUDED.trips,
                        EXCLUDED.total_amount,
                        EXCLUDED.avg_total_fares
                    );
                    """,
                    deduped_fares,
                    page_size=PG_UPSERT_PAGE_SIZE,
                )
            cur.execute(
                """
                INSERT INTO pos_mirror.pos_sync_heartbeat (
                    job_name, last_success_at, rows_synced, status, error_message
                )
                VALUES (%s, NOW(), %s, 'OK', NULL)
                ON CONFLICT (job_name) DO UPDATE SET
                    last_success_at = NOW(),
                    rows_synced = EXCLUDED.rows_synced,
                    status = 'OK',
                    error_message = NULL;
                """,
                (WEEKLY_FARES_JOB_NAME, weekly_fares_count),
            )

        if accidents:
            deduped_accidents = _dedupe_by_first_key(accidents)
            accidents_count = len(deduped_accidents)
            accidents_modified = _execute_values_batched(
                cur,
                """
                INSERT INTO pos_mirror.pos_accidents (
                    accident_id, accident_datetime, accident_date,
                    medallion_no, driver_hack, driver_name,
                    status_set, accident_status, incident_type,
                    secondary_note, location, narrative,
                    police_report, injured_count, approved_by, synced_at
                )
                VALUES
                """,
                "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())",
                """
                ON CONFLICT (accident_id) DO UPDATE SET
                    accident_datetime = EXCLUDED.accident_datetime,
                    accident_date = EXCLUDED.accident_date,
                    medallion_no = EXCLUDED.medallion_no,
                    driver_hack = EXCLUDED.driver_hack,
                    driver_name = EXCLUDED.driver_name,
                    status_set = EXCLUDED.status_set,
                    accident_status = EXCLUDED.accident_status,
                    incident_type = EXCLUDED.incident_type,
                    secondary_note = EXCLUDED.secondary_note,
                    location = EXCLUDED.location,
                    narrative = EXCLUDED.narrative,
                    police_report = EXCLUDED.police_report,
                    injured_count = EXCLUDED.injured_count,
                    approved_by = EXCLUDED.approved_by,
                    synced_at = NOW()
                WHERE (
                    pos_mirror.pos_accidents.accident_datetime,
                    pos_mirror.pos_accidents.accident_date,
                    pos_mirror.pos_accidents.medallion_no,
                    pos_mirror.pos_accidents.driver_hack,
                    pos_mirror.pos_accidents.driver_name,
                    pos_mirror.pos_accidents.status_set,
                    pos_mirror.pos_accidents.accident_status,
                    pos_mirror.pos_accidents.incident_type,
                    pos_mirror.pos_accidents.secondary_note,
                    pos_mirror.pos_accidents.location,
                    pos_mirror.pos_accidents.narrative,
                    pos_mirror.pos_accidents.police_report,
                    pos_mirror.pos_accidents.injured_count,
                    pos_mirror.pos_accidents.approved_by
                ) IS DISTINCT FROM (
                    EXCLUDED.accident_datetime,
                    EXCLUDED.accident_date,
                    EXCLUDED.medallion_no,
                    EXCLUDED.driver_hack,
                    EXCLUDED.driver_name,
                    EXCLUDED.status_set,
                    EXCLUDED.accident_status,
                    EXCLUDED.incident_type,
                    EXCLUDED.secondary_note,
                    EXCLUDED.location,
                    EXCLUDED.narrative,
                    EXCLUDED.police_report,
                    EXCLUDED.injured_count,
                    EXCLUDED.approved_by
                );
                """,
                deduped_accidents,
                page_size=PG_UPSERT_PAGE_SIZE,
            )

        if unassigned_tolls is not None:
            incoming_tolls = sorted(_dedupe_by_first_key(unassigned_tolls), key=lambda r: r[0])
            unassigned_tolls_count = len(incoming_tolls)
            cur.execute(
                """
                SELECT toll_key, tag, tag_note, toll_amount, tran_datetime, post_date
                FROM pos_mirror.pos_unassigned_tolls
                ORDER BY toll_key ASC;
                """
            )
            existing_tolls = cur.fetchall()
            if existing_tolls != incoming_tolls:
                cur.execute("DELETE FROM pos_mirror.pos_unassigned_tolls;")
                if incoming_tolls:
                    _execute_values_batched(
                        cur,
                        """
                        INSERT INTO pos_mirror.pos_unassigned_tolls (
                            toll_key, tag, tag_note, toll_amount,
                            tran_datetime, post_date, synced_at
                        )
                        VALUES
                        """,
                        "(%s, %s, %s, %s, %s, %s, NOW())",
                        ";",
                        incoming_tolls,
                        page_size=PG_UPSERT_PAGE_SIZE,
                    )
                unassigned_tolls_modified = max(len(incoming_tolls), len(existing_tolls))

        if parts_order_lines:
            deduped_parts = _dedupe_by_first_key(parts_order_lines)
            parts_order_lines_count = len(deduped_parts)
            parts_order_lines_modified = _execute_values_batched(
                cur,
                """
                INSERT INTO pos_mirror.pos_parts_order_lines (
                    order_detail_id, order_id, inventory_id, inventory_desc,
                    raw_price, net_price, quantity, amount, tax, total, memo,
                    vendor_id, vendor_name, vendor_inv,
                    order_date, close_date, effective_date, order_status_id,
                    vin_id, taxi_id, driver_id, dr_payment_id,
                    vin, make_id, make_year, cab_number, wav_accessible,
                    platform_code, is_internal_qml, is_driver_charged,
                    effective_subtotal, effective_unit_price, synced_at
                )
                VALUES
                """,
                "(" + ", ".join(["%s"] * 32) + ", NOW())",
                """
                ON CONFLICT (order_detail_id) DO UPDATE SET
                    order_id = EXCLUDED.order_id,
                    inventory_id = EXCLUDED.inventory_id,
                    inventory_desc = EXCLUDED.inventory_desc,
                    raw_price = EXCLUDED.raw_price,
                    net_price = EXCLUDED.net_price,
                    quantity = EXCLUDED.quantity,
                    amount = EXCLUDED.amount,
                    tax = EXCLUDED.tax,
                    total = EXCLUDED.total,
                    memo = EXCLUDED.memo,
                    vendor_id = EXCLUDED.vendor_id,
                    vendor_name = EXCLUDED.vendor_name,
                    vendor_inv = EXCLUDED.vendor_inv,
                    order_date = EXCLUDED.order_date,
                    close_date = EXCLUDED.close_date,
                    effective_date = EXCLUDED.effective_date,
                    order_status_id = EXCLUDED.order_status_id,
                    vin_id = EXCLUDED.vin_id,
                    taxi_id = EXCLUDED.taxi_id,
                    driver_id = EXCLUDED.driver_id,
                    dr_payment_id = EXCLUDED.dr_payment_id,
                    vin = EXCLUDED.vin,
                    make_id = EXCLUDED.make_id,
                    make_year = EXCLUDED.make_year,
                    cab_number = EXCLUDED.cab_number,
                    wav_accessible = EXCLUDED.wav_accessible,
                    platform_code = EXCLUDED.platform_code,
                    is_internal_qml = EXCLUDED.is_internal_qml,
                    is_driver_charged = EXCLUDED.is_driver_charged,
                    effective_subtotal = EXCLUDED.effective_subtotal,
                    effective_unit_price = EXCLUDED.effective_unit_price,
                    synced_at = NOW()
                WHERE (
                    pos_mirror.pos_parts_order_lines.order_id,
                    pos_mirror.pos_parts_order_lines.inventory_id,
                    pos_mirror.pos_parts_order_lines.inventory_desc,
                    pos_mirror.pos_parts_order_lines.raw_price,
                    pos_mirror.pos_parts_order_lines.net_price,
                    pos_mirror.pos_parts_order_lines.quantity,
                    pos_mirror.pos_parts_order_lines.amount,
                    pos_mirror.pos_parts_order_lines.tax,
                    pos_mirror.pos_parts_order_lines.total,
                    pos_mirror.pos_parts_order_lines.memo,
                    pos_mirror.pos_parts_order_lines.vendor_id,
                    pos_mirror.pos_parts_order_lines.vendor_name,
                    pos_mirror.pos_parts_order_lines.vendor_inv,
                    pos_mirror.pos_parts_order_lines.order_date,
                    pos_mirror.pos_parts_order_lines.close_date,
                    pos_mirror.pos_parts_order_lines.effective_date,
                    pos_mirror.pos_parts_order_lines.order_status_id,
                    pos_mirror.pos_parts_order_lines.vin_id,
                    pos_mirror.pos_parts_order_lines.taxi_id,
                    pos_mirror.pos_parts_order_lines.driver_id,
                    pos_mirror.pos_parts_order_lines.dr_payment_id,
                    pos_mirror.pos_parts_order_lines.vin,
                    pos_mirror.pos_parts_order_lines.make_id,
                    pos_mirror.pos_parts_order_lines.make_year,
                    pos_mirror.pos_parts_order_lines.cab_number,
                    pos_mirror.pos_parts_order_lines.wav_accessible,
                    pos_mirror.pos_parts_order_lines.platform_code,
                    pos_mirror.pos_parts_order_lines.is_internal_qml,
                    pos_mirror.pos_parts_order_lines.is_driver_charged,
                    pos_mirror.pos_parts_order_lines.effective_subtotal,
                    pos_mirror.pos_parts_order_lines.effective_unit_price
                ) IS DISTINCT FROM (
                    EXCLUDED.order_id,
                    EXCLUDED.inventory_id,
                    EXCLUDED.inventory_desc,
                    EXCLUDED.raw_price,
                    EXCLUDED.net_price,
                    EXCLUDED.quantity,
                    EXCLUDED.amount,
                    EXCLUDED.tax,
                    EXCLUDED.total,
                    EXCLUDED.memo,
                    EXCLUDED.vendor_id,
                    EXCLUDED.vendor_name,
                    EXCLUDED.vendor_inv,
                    EXCLUDED.order_date,
                    EXCLUDED.close_date,
                    EXCLUDED.effective_date,
                    EXCLUDED.order_status_id,
                    EXCLUDED.vin_id,
                    EXCLUDED.taxi_id,
                    EXCLUDED.driver_id,
                    EXCLUDED.dr_payment_id,
                    EXCLUDED.vin,
                    EXCLUDED.make_id,
                    EXCLUDED.make_year,
                    EXCLUDED.cab_number,
                    EXCLUDED.wav_accessible,
                    EXCLUDED.platform_code,
                    EXCLUDED.is_internal_qml,
                    EXCLUDED.is_driver_charged,
                    EXCLUDED.effective_subtotal,
                    EXCLUDED.effective_unit_price
                );
                """,
                deduped_parts,
                page_size=PG_UPSERT_PAGE_SIZE,
            )

        if statement_data is not None:
            st_exptypes = _dedupe_by_first_key(statement_data.get("pos_exptypes") or [])
            st_receipts = _dedupe_by_first_key(statement_data.get("pos_receipts") or [])
            st_details = _dedupe_by_first_key(statement_data.get("pos_receipt_details") or [])
            st_balances = _dedupe_by_first_key(statement_data.get("pos_receipt_balances") or [])
            st_loans = _dedupe_by_first_key(statement_data.get("pos_receipt_loans") or [])
            st_dps = _dedupe_by_first_key(statement_data.get("pos_receipt_driver_payments") or [])
            st_cc = _dedupe_by_first_key(statement_data.get("pos_receipt_cc_trans") or [])
            st_trips = _dedupe_by_first_key(statement_data.get("pos_receipt_trip_summary") or [])
            st_trip_rows = _dedupe_by_first_key(statement_data.get("pos_receipt_trips") or [])
            st_ez = _dedupe_by_first_key(statement_data.get("pos_receipt_ezpass") or [])
            st_tickets = _dedupe_by_first_key(statement_data.get("pos_receipt_tickets") or [])

            statement_rows_count = (
                len(st_exptypes)
                + len(st_receipts)
                + len(st_details)
                + len(st_balances)
                + len(st_loans)
                + len(st_dps)
                + len(st_cc)
                + len(st_trips)
                + len(st_trip_rows)
                + len(st_ez)
                + len(st_tickets)
            )

            if st_exptypes:
                statement_rows_modified += _execute_values_batched(
                    cur,
                    """
                    INSERT INTO pos_mirror.pos_exptypes (
                        expense_type_id, expense_type, ord, pay_order,
                        is_deleted, receipt, ord_med_lease, synced_at
                    ) VALUES
                    """,
                    "(%s, %s, %s, %s, %s, %s, %s, NOW())",
                    """
                    ON CONFLICT (expense_type_id) DO UPDATE SET
                        expense_type = EXCLUDED.expense_type,
                        ord = EXCLUDED.ord,
                        pay_order = EXCLUDED.pay_order,
                        is_deleted = EXCLUDED.is_deleted,
                        receipt = EXCLUDED.receipt,
                        ord_med_lease = EXCLUDED.ord_med_lease,
                        synced_at = NOW()
                    WHERE (
                        pos_mirror.pos_exptypes.expense_type,
                        pos_mirror.pos_exptypes.ord,
                        pos_mirror.pos_exptypes.pay_order,
                        pos_mirror.pos_exptypes.is_deleted,
                        pos_mirror.pos_exptypes.receipt,
                        pos_mirror.pos_exptypes.ord_med_lease
                    ) IS DISTINCT FROM (
                        EXCLUDED.expense_type,
                        EXCLUDED.ord,
                        EXCLUDED.pay_order,
                        EXCLUDED.is_deleted,
                        EXCLUDED.receipt,
                        EXCLUDED.ord_med_lease
                    );
                    """,
                    st_exptypes,
                    page_size=PG_UPSERT_PAGE_SIZE,
                )

            if st_receipts:
                statement_rows_modified += _execute_values_batched(
                    cur,
                    """
                    INSERT INTO pos_mirror.pos_receipts (
                        receipt_id, receipt_date, receipt_day, driver_id, taxi_id,
                        batch, balance, payment, loan_balance, arch, email_date,
                        is_boundary_only, synced_at
                    ) VALUES
                    """,
                    "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())",
                    """
                    ON CONFLICT (receipt_id) DO UPDATE SET
                        receipt_date = EXCLUDED.receipt_date,
                        receipt_day = EXCLUDED.receipt_day,
                        driver_id = EXCLUDED.driver_id,
                        taxi_id = EXCLUDED.taxi_id,
                        batch = EXCLUDED.batch,
                        balance = EXCLUDED.balance,
                        payment = EXCLUDED.payment,
                        loan_balance = EXCLUDED.loan_balance,
                        arch = EXCLUDED.arch,
                        email_date = EXCLUDED.email_date,
                        is_boundary_only = (pos_mirror.pos_receipts.is_boundary_only AND EXCLUDED.is_boundary_only),
                        synced_at = NOW()
                    WHERE (
                        pos_mirror.pos_receipts.receipt_date,
                        pos_mirror.pos_receipts.receipt_day,
                        pos_mirror.pos_receipts.driver_id,
                        pos_mirror.pos_receipts.taxi_id,
                        pos_mirror.pos_receipts.batch,
                        pos_mirror.pos_receipts.balance,
                        pos_mirror.pos_receipts.payment,
                        pos_mirror.pos_receipts.loan_balance,
                        pos_mirror.pos_receipts.arch,
                        pos_mirror.pos_receipts.email_date,
                        pos_mirror.pos_receipts.is_boundary_only
                    ) IS DISTINCT FROM (
                        EXCLUDED.receipt_date,
                        EXCLUDED.receipt_day,
                        EXCLUDED.driver_id,
                        EXCLUDED.taxi_id,
                        EXCLUDED.batch,
                        EXCLUDED.balance,
                        EXCLUDED.payment,
                        EXCLUDED.loan_balance,
                        EXCLUDED.arch,
                        EXCLUDED.email_date,
                        (pos_mirror.pos_receipts.is_boundary_only AND EXCLUDED.is_boundary_only)
                    );
                    """,
                    st_receipts,
                    page_size=PG_UPSERT_PAGE_SIZE,
                )

            if st_details:
                statement_rows_modified += _execute_values_batched(
                    cur,
                    """
                    INSERT INTO pos_mirror.pos_receipt_details (
                        receipt_payment_id, receipt_id, payment_type_id, payment_type_name,
                        amount, check_num, check_date, dc_batch, ach_batch_date,
                        ach_status, driver_id, memo, synced_at
                    ) VALUES
                    """,
                    "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())",
                    """
                    ON CONFLICT (receipt_payment_id) DO UPDATE SET
                        receipt_id = EXCLUDED.receipt_id,
                        payment_type_id = EXCLUDED.payment_type_id,
                        payment_type_name = EXCLUDED.payment_type_name,
                        amount = EXCLUDED.amount,
                        check_num = EXCLUDED.check_num,
                        check_date = EXCLUDED.check_date,
                        dc_batch = EXCLUDED.dc_batch,
                        ach_batch_date = EXCLUDED.ach_batch_date,
                        ach_status = EXCLUDED.ach_status,
                        driver_id = EXCLUDED.driver_id,
                        memo = EXCLUDED.memo,
                        synced_at = NOW()
                    WHERE (
                        pos_mirror.pos_receipt_details.receipt_id,
                        pos_mirror.pos_receipt_details.payment_type_id,
                        pos_mirror.pos_receipt_details.payment_type_name,
                        pos_mirror.pos_receipt_details.amount,
                        pos_mirror.pos_receipt_details.check_num,
                        pos_mirror.pos_receipt_details.check_date,
                        pos_mirror.pos_receipt_details.dc_batch,
                        pos_mirror.pos_receipt_details.ach_batch_date,
                        pos_mirror.pos_receipt_details.ach_status,
                        pos_mirror.pos_receipt_details.driver_id,
                        pos_mirror.pos_receipt_details.memo
                    ) IS DISTINCT FROM (
                        EXCLUDED.receipt_id,
                        EXCLUDED.payment_type_id,
                        EXCLUDED.payment_type_name,
                        EXCLUDED.amount,
                        EXCLUDED.check_num,
                        EXCLUDED.check_date,
                        EXCLUDED.dc_batch,
                        EXCLUDED.ach_batch_date,
                        EXCLUDED.ach_status,
                        EXCLUDED.driver_id,
                        EXCLUDED.memo
                    );
                    """,
                    st_details,
                    page_size=PG_UPSERT_PAGE_SIZE,
                )

            pg_copy_timings: list[str] = []

            if st_balances:
                t0 = time.monotonic()
                mod = _copy_upsert_via_temp_table(
                    cur,
                    "pos_mirror.pos_receipt_balances",
                    columns=("receipt_bal_id", "receipt_id", "exp_type_id", "balance"),
                    pk_columns=("receipt_bal_id",),
                    update_columns=("receipt_id", "exp_type_id", "balance"),
                    rows=st_balances,
                )
                statement_rows_modified += mod
                pg_copy_timings.append(f"balances={time.monotonic() - t0:.2f}s({mod}/{len(st_balances)})")

            if st_loans:
                t0 = time.monotonic()
                mod = _copy_upsert_via_temp_table(
                    cur,
                    "pos_mirror.pos_receipt_loans",
                    columns=(
                        "receipt_loan_id",
                        "receipt_id",
                        "expense_type_id",
                        "amount",
                        "date_from",
                        "date_to",
                        "total_amount",
                        "amount_left",
                        "note",
                    ),
                    pk_columns=("receipt_loan_id",),
                    update_columns=(
                        "receipt_id",
                        "expense_type_id",
                        "amount",
                        "date_from",
                        "date_to",
                        "total_amount",
                        "amount_left",
                        "note",
                    ),
                    rows=st_loans,
                )
                statement_rows_modified += mod
                pg_copy_timings.append(f"loans={time.monotonic() - t0:.2f}s({mod}/{len(st_loans)})")

            if st_dps:
                t0 = time.monotonic()
                mod = _copy_upsert_via_temp_table(
                    cur,
                    "pos_mirror.pos_receipt_driver_payments",
                    columns=(
                        "dr_payment_id",
                        "receipt_id",
                        "driver_id",
                        "dr_payment_date",
                        "exptype",
                        "credit",
                        "debit",
                        "payment",
                        "note",
                    ),
                    pk_columns=("dr_payment_id",),
                    update_columns=(
                        "receipt_id",
                        "driver_id",
                        "dr_payment_date",
                        "exptype",
                        "credit",
                        "debit",
                        "payment",
                        "note",
                    ),
                    rows=st_dps,
                )
                statement_rows_modified += mod
                pg_copy_timings.append(f"dp={time.monotonic() - t0:.2f}s({mod}/{len(st_dps)})")

            if st_cc:
                t0 = time.monotonic()
                mod = _copy_upsert_via_temp_table(
                    cur,
                    "pos_mirror.pos_receipt_cc_trans",
                    columns=(
                        "cc_dr_tran_id",
                        "dr_payment_id",
                        "receipt_id",
                        "tr_date",
                        "cr_number",
                        "cab_num",
                        "note",
                        "amount",
                        "dr_paid_amount",
                        "tolls",
                        "driver_id",
                        "taxi_id",
                        "cctype_id",
                        "dr_prof_lic",
                        "trip_num",
                        "app_code",
                        "ehail",
                        "ehail_name",
                        "tax",
                        "comm",
                    ),
                    pk_columns=("cc_dr_tran_id",),
                    update_columns=(
                        "dr_payment_id",
                        "receipt_id",
                        "tr_date",
                        "cr_number",
                        "cab_num",
                        "note",
                        "amount",
                        "dr_paid_amount",
                        "tolls",
                        "driver_id",
                        "taxi_id",
                        "cctype_id",
                        "dr_prof_lic",
                        "trip_num",
                        "app_code",
                        "ehail",
                        "ehail_name",
                        "tax",
                        "comm",
                    ),
                    rows=st_cc,
                )
                statement_rows_modified += mod
                pg_copy_timings.append(f"cc={time.monotonic() - t0:.2f}s({mod}/{len(st_cc)})")

            if st_trips:
                t0 = time.monotonic()
                mod = _copy_upsert_via_temp_table(
                    cur,
                    "pos_mirror.pos_receipt_trip_summary",
                    columns=(
                        "summary_key",
                        "receipt_id",
                        "dr_payment_id",
                        "driver_id",
                        "driver_lic",
                        "total_trip_count",
                        "cash_trip_count",
                        "cash_total",
                        "mta_tax",
                        "imp_surcharge",
                        "congestion_surcharge",
                        "crz_fee",
                        "airport_fee",
                        "min_pick_time",
                        "max_drop_time",
                    ),
                    pk_columns=("summary_key",),
                    update_columns=(
                        "receipt_id",
                        "dr_payment_id",
                        "driver_id",
                        "driver_lic",
                        "total_trip_count",
                        "cash_trip_count",
                        "cash_total",
                        "mta_tax",
                        "imp_surcharge",
                        "congestion_surcharge",
                        "crz_fee",
                        "airport_fee",
                        "min_pick_time",
                        "max_drop_time",
                    ),
                    rows=st_trips,
                )
                statement_rows_modified += mod
                pg_copy_timings.append(f"trips_sum={time.monotonic() - t0:.2f}s({mod}/{len(st_trips)})")

            if st_trip_rows:
                t0 = time.monotonic()
                mod = _copy_upsert_via_temp_table(
                    cur,
                    "pos_mirror.pos_receipt_trips",
                    columns=(
                        "triplog_id",
                        "receipt_id",
                        "dr_payment_id",
                        "driver_id",
                        "driver_lic",
                        "trip_num",
                        "trip_type",
                        "drop_time",
                        "fare",
                        "tips",
                        "tolls",
                        "mta_tax",
                        "imp_surcharge",
                        "congestion_surcharge",
                        "crz_fee",
                        "airport_fee",
                        "amount",
                    ),
                    pk_columns=("triplog_id",),
                    update_columns=(
                        "receipt_id",
                        "dr_payment_id",
                        "driver_id",
                        "driver_lic",
                        "trip_num",
                        "trip_type",
                        "drop_time",
                        "fare",
                        "tips",
                        "tolls",
                        "mta_tax",
                        "imp_surcharge",
                        "congestion_surcharge",
                        "crz_fee",
                        "airport_fee",
                        "amount",
                    ),
                    rows=st_trip_rows,
                )
                statement_rows_modified += mod
                pg_copy_timings.append(f"trips={time.monotonic() - t0:.2f}s({mod}/{len(st_trip_rows)})")

            if st_ez:
                t0 = time.monotonic()
                mod = _copy_upsert_via_temp_table(
                    cur,
                    "pos_mirror.pos_receipt_ezpass",
                    columns=(
                        "ezpass_tran_id",
                        "dr_payment_id",
                        "receipt_id",
                        "tran_date",
                        "tag",
                        "exit_lane",
                        "exit_plaza",
                        "toll",
                        "driver_id",
                        "taxi_id",
                        "driver_lic",
                        "ezpass_com",
                    ),
                    pk_columns=("ezpass_tran_id",),
                    update_columns=(
                        "dr_payment_id",
                        "receipt_id",
                        "tran_date",
                        "tag",
                        "exit_lane",
                        "exit_plaza",
                        "toll",
                        "driver_id",
                        "taxi_id",
                        "driver_lic",
                        "ezpass_com",
                    ),
                    rows=st_ez,
                )
                statement_rows_modified += mod
                pg_copy_timings.append(f"ez={time.monotonic() - t0:.2f}s({mod}/{len(st_ez)})")

            if st_tickets:
                t0 = time.monotonic()
                mod = _copy_upsert_via_temp_table(
                    cur,
                    "pos_mirror.pos_receipt_tickets",
                    columns=(
                        "ticket_id",
                        "dr_payment_id",
                        "receipt_id",
                        "ticket_date",
                        "ticket_num",
                        "amount",
                        "driver_id",
                        "taxi_id",
                        "driver_lic",
                        "ticket_reason_id",
                        "ticket_reason",
                        "note",
                        "ticket_com",
                    ),
                    pk_columns=("ticket_id",),
                    update_columns=(
                        "dr_payment_id",
                        "receipt_id",
                        "ticket_date",
                        "ticket_num",
                        "amount",
                        "driver_id",
                        "taxi_id",
                        "driver_lic",
                        "ticket_reason_id",
                        "ticket_reason",
                        "note",
                        "ticket_com",
                    ),
                    rows=st_tickets,
                )
                statement_rows_modified += mod
                pg_copy_timings.append(f"tickets={time.monotonic() - t0:.2f}s({mod}/{len(st_tickets)})")

            if pg_copy_timings:
                print(f"[statements:pg_copy] {' '.join(pg_copy_timings)}")

            # Prune non-boundary statement mirror rows older than `statement_prune_days` (default 90d)
            if statement_prune_days and int(statement_prune_days) > 0:
                prune_cutoff = (
                    datetime.now(dt_timezone.utc).astimezone(EASTERN_TZ).date()
                    - timedelta(days=int(statement_prune_days))
                )
                cur.execute(
                    """
                    SELECT receipt_id
                    FROM pos_mirror.pos_receipts
                    WHERE is_boundary_only = FALSE
                      AND receipt_day < %s;
                    """,
                    (prune_cutoff,),
                )
                stale_rids = [r[0] for r in cur.fetchall()]
                if stale_rids:
                    for child_tbl in (
                        "pos_receipt_details",
                        "pos_receipt_balances",
                        "pos_receipt_loans",
                        "pos_receipt_driver_payments",
                        "pos_receipt_cc_trans",
                        "pos_receipt_trip_summary",
                        "pos_receipt_trips",
                        "pos_receipt_ezpass",
                        "pos_receipt_tickets",
                    ):
                        cur.execute(
                            f"DELETE FROM pos_mirror.{child_tbl} WHERE receipt_id = ANY(%s);",
                            (stale_rids,),
                        )
                    cur.execute(
                        "DELETE FROM pos_mirror.pos_receipts WHERE receipt_id = ANY(%s);",
                        (stale_rids,),
                    )

        total_rows = (
            len(owners)
            + len(medallions)
            + len(drivers)
            + len(presets)
            + savings_count
            + balances_count
            + live_metrics_count
            + lease_cards_count
            + receipts_count
            + weekly_fares_count
            + accidents_count
            + unassigned_tolls_count
            + parts_order_lines_count
            + statement_rows_count
        )
        total_modified = (
            owners_modified
            + medallions_modified
            + drivers_modified
            + presets_modified
            + soft_deleted_presets
            + savings_modified
            + balances_modified
            + live_metrics_modified
            + lease_cards_modified
            + receipts_modified
            + weekly_fares_modified
            + accidents_modified
            + unassigned_tolls_modified
            + parts_order_lines_modified
            + statement_rows_modified
        )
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
            (HEARTBEAT_JOB_NAME, total_rows),
        )

    pg_conn.commit()
    return {
        "owners": len(owners),
        "medallions": len(medallions),
        "drivers": len(drivers),
        "presets": len(presets),
        "savings_transactions": savings_count,
        "driver_balances": balances_count,
        "driver_live_metrics": live_metrics_count,
        "driver_lease_cards": lease_cards_count,
        "receipt_summaries": receipts_count,
        "weekly_fares": weekly_fares_count,
        "accidents": accidents_count,
        "unassigned_tolls": unassigned_tolls_count,
        "parts_order_lines": parts_order_lines_count,
        "statement_rows": statement_rows_count,
        "owners_modified": owners_modified,
        "medallions_modified": medallions_modified,
        "drivers_modified": drivers_modified,
        "presets_modified": presets_modified,
        "soft_deleted_presets": soft_deleted_presets,
        "savings_transactions_modified": savings_modified,
        "driver_balances_modified": balances_modified,
        "driver_live_metrics_modified": live_metrics_modified,
        "driver_lease_cards_modified": lease_cards_modified,
        "receipt_summaries_modified": receipts_modified,
        "weekly_fares_modified": weekly_fares_modified,
        "accidents_modified": accidents_modified,
        "unassigned_tolls_modified": unassigned_tolls_modified,
        "parts_order_lines_modified": parts_order_lines_modified,
        "statement_rows_modified": statement_rows_modified,
        "total_rows": total_rows,
        "total_modified": total_modified,
    }


def record_sync_error(pg_conn: psycopg.Connection, error_message: str) -> None:
    """
    Record an ERROR state in pos_sync_heartbeat WITHOUT overwriting last_success_at
    so the UI 15-minute stale-sync warning banner still triggers.
    """
    pg_conn.rollback()
    truncated = (error_message or "Unknown sync error")[:2000]
    with pg_conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO pos_mirror.pos_sync_heartbeat (
                job_name,
                last_success_at,
                rows_synced,
                status,
                error_message
            )
            VALUES (%s, NULL, 0, 'ERROR', %s)
            ON CONFLICT (job_name) DO UPDATE SET
                status = 'ERROR',
                error_message = EXCLUDED.error_message;
            """,
            (HEARTBEAT_JOB_NAME, truncated),
        )
    pg_conn.commit()


def run_sync(
    *,
    dry_run: bool = False,
    dbname: str | None = None,
    receipt_days: int = DEFAULT_RECEIPT_DAYS,
    fares_days: int = DEFAULT_FARES_DAYS,
    accident_days: int = DEFAULT_ACCIDENT_DAYS,
    toll_days: int = DEFAULT_TOLL_DAYS,
    parts_days: int = DEFAULT_PARTS_DAYS,
    statement_days: int = DEFAULT_STATEMENT_DAYS,
    statement_prune_days: int = DEFAULT_STATEMENT_PRUNE_DAYS,
    full_parts: bool = False,
    full_statement_backfill: bool = False,
    force_weekly_fares: bool = True,
) -> int:
    started_at = time.monotonic()
    pg_conn = None
    sql_conn = None
    try:
        include_weekly_fares = force_weekly_fares
        do_full_parts = bool(full_parts)
        existing_complete_statement_rids: set[int] | None = None
        if not dry_run:
            pg_conn = get_postgres_sync_connection(dbname=dbname)
            if not force_weekly_fares:
                include_weekly_fares = should_sync_weekly_fares(pg_conn, force=False)
            if not do_full_parts:
                do_full_parts = is_pos_parts_table_empty(pg_conn)
            if not full_statement_backfill:
                existing_complete_statement_rids = get_completed_statement_receipt_ids(
                    pg_conn,
                    statement_days=statement_days,
                )

        sql_conn = get_sqlserver_connection()
        data = fetch_pos_data(
            sql_conn,
            receipt_days=receipt_days,
            fares_days=fares_days,
            accident_days=accident_days,
            toll_days=toll_days,
            parts_days=parts_days,
            statement_days=statement_days,
            full_parts=do_full_parts,
            full_statement_backfill=bool(full_statement_backfill),
            existing_complete_statement_receipt_ids=existing_complete_statement_rids,
            include_weekly_fares=include_weekly_fares,
        )
        fetch_elapsed = time.monotonic() - started_at

        if dry_run:
            wf_count = len(data["weekly_fares"]) if data["weekly_fares"] is not None else 0
            acc_count = len(data["accidents"]) if data["accidents"] is not None else 0
            tolls_count = len(data["unassigned_tolls"]) if data["unassigned_tolls"] is not None else 0
            parts_count = len(data["parts_order_lines"]) if data["parts_order_lines"] is not None else 0
            total = (
                len(data["owners"])
                + len(data["medallions"])
                + len(data["drivers"])
                + len(data["presets"])
                + len(data["savings_transactions"])
                + len(data["driver_balances"])
                + len(data["driver_live_metrics"])
                + len(data["driver_lease_cards"])
                + len(data["receipt_summaries"])
                + wf_count
                + acc_count
                + tolls_count
                + parts_count
            )
            print(
                f"[DRY-RUN] Fetched from SQL Server in {fetch_elapsed:.2f}s: "
                f"owners={len(data['owners'])}, "
                f"medallions={len(data['medallions'])}, "
                f"drivers={len(data['drivers'])}, "
                f"presets={len(data['presets'])}, "
                f"savings_transactions={len(data['savings_transactions'])}, "
                f"driver_balances={len(data['driver_balances'])}, "
                f"driver_live_metrics={len(data['driver_live_metrics'])}, "
                f"driver_lease_cards={len(data['driver_lease_cards'])}, "
                f"receipt_summaries={len(data['receipt_summaries'])}, "
                f"weekly_fares={wf_count}, "
                f"accidents={acc_count}, "
                f"unassigned_tolls={tolls_count}, "
                f"parts_order_lines={parts_count} (total={total}). "
                f"No PostgreSQL writes performed."
            )
            return 0

        upsert_started_at = time.monotonic()
        if pg_conn is None or pg_conn.closed:
            pg_conn = get_postgres_sync_connection(dbname=dbname)
        counts = upsert_pos_mirror(
            pg_conn,
            owners=data["owners"],
            medallions=data["medallions"],
            drivers=data["drivers"],
            presets=data["presets"],
            savings_transactions=data["savings_transactions"],
            driver_balances=data["driver_balances"],
            driver_live_metrics=data["driver_live_metrics"],
            driver_lease_cards=data["driver_lease_cards"],
            receipt_summaries=data["receipt_summaries"],
            weekly_fares=data["weekly_fares"],
            accidents=data["accidents"],
            unassigned_tolls=data["unassigned_tolls"],
            parts_order_lines=data["parts_order_lines"],
            statement_data=data.get("statement_data"),
            statement_prune_days=statement_prune_days,
        )
        upsert_elapsed = time.monotonic() - upsert_started_at
        total_elapsed = time.monotonic() - started_at

        print(
            f"[OK] [{_eastern_now_label()}] POS sync complete in {total_elapsed:.2f}s "
            f"(fetch={fetch_elapsed:.2f}s, upsert={upsert_elapsed:.2f}s): "
            f"fetched={counts['total_rows']} "
            f"[owners={counts['owners']}, medallions={counts['medallions']}, "
            f"drivers={counts['drivers']}, presets={counts['presets']}, "
            f"savings_transactions={counts['savings_transactions']}, "
            f"driver_balances={counts['driver_balances']}, "
            f"driver_live_metrics={counts['driver_live_metrics']}, "
            f"driver_lease_cards={counts['driver_lease_cards']}, "
            f"receipt_summaries={counts['receipt_summaries']}, "
            f"weekly_fares={counts['weekly_fares']}, "
            f"accidents={counts['accidents']}, "
            f"unassigned_tolls={counts['unassigned_tolls']}, "
            f"parts_order_lines={counts['parts_order_lines']}], "
            f"modified={counts['total_modified']} "
            f"[owners={counts['owners_modified']}, medallions={counts['medallions_modified']}, "
            f"drivers={counts['drivers_modified']}, presets={counts['presets_modified']}, "
            f"soft_deleted_presets={counts['soft_deleted_presets']}, "
            f"savings_transactions={counts['savings_transactions_modified']}, "
            f"driver_balances={counts['driver_balances_modified']}, "
            f"driver_live_metrics={counts['driver_live_metrics_modified']}, "
            f"driver_lease_cards={counts['driver_lease_cards_modified']}, "
            f"receipt_summaries={counts['receipt_summaries_modified']}, "
            f"weekly_fares={counts['weekly_fares_modified']}, "
            f"accidents={counts['accidents_modified']}, "
            f"unassigned_tolls={counts['unassigned_tolls_modified']}, "
            f"parts_order_lines={counts['parts_order_lines_modified']}]."
        )
        return 0

    except Exception as exc:  # noqa: BLE001
        total_elapsed = time.monotonic() - started_at
        print(
            f"[ERROR] [{_eastern_now_label()}] POS sync failed after {total_elapsed:.2f}s: {exc}",
            file=sys.stderr,
        )
        if not dry_run:
            try:
                if pg_conn is None or pg_conn.closed:
                    pg_conn = get_postgres_sync_connection(dbname=dbname)
                record_sync_error(pg_conn, str(exc))
            except Exception as hb_exc:  # noqa: BLE001
                print(
                    f"[ERROR] Failed to record error heartbeat in Postgres: {hb_exc}",
                    file=sys.stderr,
                )
        return 1
    finally:
        if sql_conn is not None:
            try:
                sql_conn.close()
            except Exception:  # noqa: BLE001
                pass
        if pg_conn is not None and not pg_conn.closed:
            pg_conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Read-only SQL Server -> Postgres pos_mirror sync worker."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        default=True,
        help="Run a single sync cycle and exit (default behavior for scheduled tasks).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read and normalize SQL Server views without writing to Postgres.",
    )
    parser.add_argument(
        "--database",
        default=None,
        help="Optional target Postgres database override (defaults to POSTGRES_DB).",
    )
    parser.add_argument(
        "--receipt-days",
        type=int,
        default=DEFAULT_RECEIPT_DAYS,
        help=f"Rolling day window for pos_receipt_summaries (default: {DEFAULT_RECEIPT_DAYS}).",
    )
    parser.add_argument(
        "--fares-days",
        type=int,
        default=DEFAULT_FARES_DAYS,
        help=f"Trailing day window for pos_weekly_fares V_triplog query (default: {DEFAULT_FARES_DAYS}).",
    )
    parser.add_argument(
        "--accident-days",
        type=int,
        default=DEFAULT_ACCIDENT_DAYS,
        help=f"Trailing day window for pos_accidents dbo.ACCIDENTS query (default: {DEFAULT_ACCIDENT_DAYS}).",
    )
    parser.add_argument(
        "--toll-days",
        type=int,
        default=DEFAULT_TOLL_DAYS,
        help=f"Trailing post-date day window for pos_unassigned_tolls dbo.v_ez_tran10 query (default: {DEFAULT_TOLL_DAYS}).",
    )
    parser.add_argument(
        "--parts-days",
        type=int,
        default=DEFAULT_PARTS_DAYS,
        help=f"Rolling day window for pos_parts_order_lines incremental sync (default: {DEFAULT_PARTS_DAYS}).",
    )
    parser.add_argument(
        "--statement-days",
        type=int,
        default=DEFAULT_STATEMENT_DAYS,
        help=f"Rolling day window for Weekly Statement mirror tables (default: {DEFAULT_STATEMENT_DAYS}).",
    )
    parser.add_argument(
        "--statement-prune-days",
        type=int,
        default=DEFAULT_STATEMENT_PRUNE_DAYS,
        help=f"Retain non-boundary statement mirror rows in Postgres for N days (default: {DEFAULT_STATEMENT_PRUNE_DAYS}).",
    )
    parser.add_argument(
        "--full-parts",
        action="store_true",
        help="Force full chunked backfill of pos_parts_order_lines (~29k rows).",
    )
    parser.add_argument(
        "--full-statement-backfill",
        action="store_true",
        default=False,
        help="Force fetching heavy statement child tables for all receipts in the rolling window.",
    )
    parser.add_argument(
        "--throttle-weekly-fares",
        action="store_true",
        help="Skip V_triplog weekly fares query when synced within the last 60 minutes.",
    )
    args = parser.parse_args()
    sys.exit(
        run_sync(
            dry_run=args.dry_run,
            dbname=args.database,
            receipt_days=args.receipt_days,
            fares_days=args.fares_days,
            accident_days=args.accident_days,
            toll_days=args.toll_days,
            parts_days=args.parts_days,
            statement_days=args.statement_days,
            statement_prune_days=args.statement_prune_days,
            full_parts=args.full_parts,
            full_statement_backfill=args.full_statement_backfill,
            force_weekly_fares=not args.throttle_weekly_fares,
        )
    )


if __name__ == "__main__":
    main()
