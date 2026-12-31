#let data = json(bytes(sys.inputs.at("data")))
#let company_name = data.at("company_name", default: "Queens Medallion Leasing")
#let short_name = data.at("short_name", default: "QML")
#let logo_typst_path = data.at("logo_typst_path", default: "")
#let raw_accent_hex = data.at("accent_hex", default: "#0F172A")
#let accent_hex = if raw_accent_hex != none and raw_accent_hex != "" { raw_accent_hex } else { "#0F172A" }
#let accent_color = rgb(accent_hex)

// Tailwind Slate + Emerald / Amber / Red palette
#let slate900 = rgb("#0F172A")
#let slate700 = rgb("#334155")
#let slate600 = rgb("#475569")
#let slate500 = rgb("#64748B")
#let slate200 = rgb("#E2E8F0")
#let slate100 = rgb("#F1F5F9")
#let slate50  = rgb("#F8FAFC")

#let emerald700 = rgb("#047857")
#let emerald600 = rgb("#059669")
#let emerald50  = rgb("#ECFDF5")

#let amber700 = rgb("#B45309")
#let amber600 = rgb("#D97706")
#let amber100 = rgb("#FEF3C7")
#let amber50  = rgb("#FFFBEB")

#let red700 = rgb("#B91C1C")
#let red600 = rgb("#DC2626")
#let red100 = rgb("#FEE2E2")
#let red50  = rgb("#FEF2F2")

#set page(
  paper: "us-letter",
  margin: (top: 0.45in, bottom: 0.80in, left: 0.45in, right: 0.45in),
  footer-descent: 0.18in,
  footer: context [
    #line(length: 100%, stroke: 0.5pt + slate200)
    #v(3pt)
    #grid(
      columns: (1fr, auto),
      gutter: 8pt,
      [
        #text(size: 6.4pt, weight: "semibold", fill: slate700)[
          Questions? #company_name · #data.support_contact
        ] \
        #text(size: 6.0pt, fill: slate500)[
          Secondary Driver Copy (NYC TLC § 58-21 & NY Tax Law Arts. 28/28-A) · Strictly your own trips, CC earnings, statutory fees & matched tolls/tickets.
        ]
      ],
      align(right + bottom, box(text(size: 6.6pt, weight: "semibold", fill: slate600)[
        Page #counter(page).display("1 of 1", both: true)
      ]))
    )
  ]
)

#set text(font: "Inter", size: 8.5pt, fill: slate900)
#set par(leading: 0.52em)

#let pill(label, bg: slate100, fg: slate700) = box(
  fill: bg,
  inset: (x: 5pt, y: 2pt),
  radius: 3.5pt,
  text(size: 6.3pt, weight: "bold", fill: fg)[#label]
)

#let tone_color(tone) = if tone == "emerald" { emerald700 } else if tone == "red" { red700 } else if tone == "amber" { amber700 } else { slate900 }

#let amt_cell(val, tone: "slate", weight: "regular", size: 8pt) = box(
  text(size: size, weight: weight, fill: tone_color(tone))[#val]
)

#let compliance_cell(label, date_str, status, badge) = [
  #text(size: 6.3pt, weight: "semibold", fill: slate500)[#label] \
  #text(
    size: 7.6pt,
    weight: "semibold",
    fill: if status == "EXPIRED" { red700 } else if status == "DUE_SOON" { amber700 } else { slate900 }
  )[#date_str]
  #if badge != "" [
    #h(4pt)
    #if status == "EXPIRED" {
      pill(badge, bg: red100, fg: red700)
    } else {
      pill(badge, bg: amber100, fg: amber700)
    }
  ]
]

#let section_title(title, right_text: none) = block(
  sticky: true,
  above: 9pt,
  below: 4pt,
  width: 100%,
  [
    #grid(
      columns: (1fr, auto),
      align: (left + bottom, right + bottom),
      text(size: 8.4pt, weight: "bold", fill: slate900, tracking: 0.3pt)[#upper(title)],
      if right_text != none { box(text(size: 8pt, weight: "semibold", fill: slate600)[#right_text]) } else { [] }
    )
    #v(3pt)
    #line(length: 100%, stroke: 0.75pt + slate200)
  ]
)

// Header
#if accent_hex != "#0F172A" [
  #rect(width: 100%, height: 2.5pt, fill: accent_color, radius: 1pt)
  #v(5pt)
]
#grid(
  columns: (1fr, auto),
  gutter: 12pt,
  align: (left + top, right + top),
  [
    #if logo_typst_path != "" [
      #grid(
        columns: (auto, 1fr),
        gutter: 8pt,
        align: left + horizon,
        [#image(logo_typst_path, height: 22pt)],
        [#text(size: 14pt, weight: "bold", fill: accent_color)[#company_name]],
      )
    ] else [
      #text(size: 14pt, weight: "bold", fill: accent_color)[#company_name]
    ]
    #v(2pt)
    #text(size: 8.5pt, fill: slate600)[Weekly Driver Credit Card Earnings Statement · Secondary Driver Copy]
    #v(1.5pt)
    #text(size: 7.2pt, fill: slate500)[#data.support_contact]
    #v(5pt)
    #text(size: 9.5pt, weight: "semibold", fill: slate900)[#data.driver.name]
    #if data.driver.hack_license != "" [
      #h(6pt)
      #pill("Hack " + data.driver.hack_license, bg: slate100, fg: slate700)
    ]
  ],
  block(
    fill: slate50,
    stroke: 0.75pt + slate200,
    radius: 6pt,
    inset: 8pt,
    [
      #grid(
        columns: (auto, auto),
        column-gutter: 10pt,
        row-gutter: 3pt,
        text(size: 7pt, fill: slate500)[STATEMENT \#],
        align(right, text(size: 8pt, weight: "bold", fill: slate900)[\##data.statement_number]),
        text(size: 7pt, fill: slate500)[MEDALLION],
        align(right, text(size: 8.5pt, weight: "bold", fill: slate900)[#data.medallion_no #if data.plate != "" [(#data.plate)]]),
        text(size: 7pt, fill: slate500)[STATEMENT DATE],
        align(right, text(size: 7.5pt, weight: "medium", fill: slate700)[#data.receipt_date_display]),
        text(size: 7pt, fill: slate500)[TRIP PERIOD],
        align(right, text(size: 7.5pt, weight: "medium", fill: slate700)[#data.period_label]),
      )
    ]
  )
)

#v(6pt)

// Cab Compliance Strip (Strictly the 3 vehicle inspection dates: EXPIRED / DUE SOON / clean slate)
#block(
  width: 100%,
  fill: slate50,
  stroke: 0.6pt + slate200,
  radius: 5pt,
  inset: (x: 8pt, y: 5pt),
  grid(
    columns: (1fr, 1fr, 1fr),
    gutter: 8pt,
    compliance_cell("TLC INSPECTION", data.compliance.med_tlc_insp, data.compliance.med_tlc_insp_status, data.compliance.med_tlc_insp_badge),
    compliance_cell("MILE RUN DUE", data.compliance.med_mile_run, data.compliance.med_mile_run_status, data.compliance.med_mile_run_badge),
    compliance_cell("NY STATE INSP", data.compliance.med_state_insp, data.compliance.med_state_insp_status, data.compliance.med_state_insp_badge),
  )
)

#v(7pt)

// Hero Net Driver Earnings Card
#let hero_bg = if data.hero.tone == "emerald" { emerald50 } else { red50 }
#let hero_border = if data.hero.tone == "emerald" { emerald600 } else { red600 }
#let hero_fg = if data.hero.tone == "emerald" { emerald700 } else { red700 }

#block(
  width: 100%,
  fill: hero_bg,
  stroke: 1pt + hero_border,
  radius: 7pt,
  inset: 10pt,
  [
    #grid(
      columns: (1fr, auto),
      align: (left + horizon, right + horizon),
      [
        #text(size: 8pt, weight: "bold", fill: hero_fg)[#upper(data.hero.label)]
        #v(2pt)
        #text(size: 7.5pt, fill: slate600)[#data.hero.subtitle]
      ],
      box(text(size: 18pt, weight: "bold", fill: hero_fg)[#data.hero.amount_display])
    )
    #v(7pt)
    #line(length: 100%, stroke: 0.5pt + slate200)
    #v(6pt)
    #grid(
      columns: (1fr, 1fr, 1fr, 1fr),
      gutter: 8pt,
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[YOUR CC EARNINGS] \
        #box(text(size: 9.5pt, weight: "bold", fill: slate900)[#data.summary.cc_earnings_total_display])
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[TAXES & SURCHARGES] \
        #box(text(size: 9.5pt, weight: "bold", fill: tone_color(data.summary.taxes_bridge_tone))[#data.summary.taxes_bridge_display])
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[MATCHED TOLLS & TKTS] \
        #box(text(size: 9.5pt, weight: "bold", fill: tone_color(data.summary.tolls_tickets_bridge_tone))[#data.summary.tolls_tickets_bridge_display])
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[CASH\* (INFO ONLY)] \
        #box(text(size: 9.5pt, weight: "bold", fill: slate700)[#data.summary.cash_total_display]) \
        #text(size: 6pt, fill: slate500)[Kept by driver]
      ],
    )
  ]
)

// Earnings Breakdown (No hardcoded "-" prefixes; hides $0.00 deductions)
#section_title("Your Earnings Summary")
#table(
  columns: (1fr, auto),
  stroke: (x: none, y: 0.4pt + slate200),
  inset: (x: 4pt, y: 4pt),
  align: (left, right),
  ..if data.summary.cc_trips_count > 0 {
    ([Credit Card Transactions (#data.summary.cc_header_count)], box(text(size: 8pt)[#data.summary.cc_trips_total_display]))
  } else { () },
  ..if data.summary.cc_adjs_count > 0 {
    ([Credit Card Adjustments (#data.summary.cc_adjs_count item#if data.summary.cc_adjs_count != 1 [s])], box(text(size: 8pt)[#data.summary.cc_adjs_total_display]))
  } else { () },
  table.cell(fill: slate50)[*Total Driver Credit Card Earnings*], table.cell(fill: slate50)[#box(text(weight: "bold")[#data.summary.cc_earnings_total_display])],
  ..if data.summary.taxes_is_nonzero {
    ([Statutory Taxes & Surcharges], amt_cell(data.summary.taxes_bridge_display, tone: data.summary.taxes_bridge_tone))
  } else { () },
  ..if data.summary.ezpass_is_nonzero {
    ([Matched E-ZPass Tolls], amt_cell(data.summary.ezpass_bridge_display, tone: data.summary.ezpass_bridge_tone))
  } else { () },
  ..if data.summary.tickets_is_nonzero {
    ([Matched Tickets & Violations], amt_cell(data.summary.tickets_bridge_display, tone: data.summary.tickets_bridge_tone))
  } else { () },
  table.cell(fill: hero_bg)[*Net Driver Credit Card Earnings*],
  table.cell(fill: hero_bg)[#box(text(weight: "bold", fill: hero_fg)[#data.summary.net_driver_cc_earnings_display])],
)
#v(3pt)
#text(size: 6.6pt, style: "italic", fill: slate500)[#data.summary.unassigned_note]

// Unified Single-Driver Trip & Statutory Fee Breakdown Summary
#if data.trip_fee_row.has_activity [
  #section_title("Your Trip & Statutory Fee Breakdown", right_text: "Total Fees: " + data.trip_fee_row.total_fees_display)
  #let th(lbl) = box(text(size: 6.5pt, weight: "bold", fill: slate500)[#lbl])
  #let td_num(val, weight: "regular", fill: slate900) = box(text(size: 7.4pt, weight: weight, fill: fill)[#val])
  #table(
    columns: (auto, 1fr, 1fr, 1fr, 1fr, 1fr, 1fr, 1fr, 1fr),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 3pt, y: 3.5pt),
    align: (right, right, right, right, right, right, right, right, right),
    table.header(
      repeat: true,
      th("TRIPS"),
      th("CC AMT"),
      th("CASH*"),
      th("MTA"),
      th("IMP"),
      th("CONG"),
      th("CRZ"),
      th("AIR"),
      th("TOTAL FEES"),
    ),
    td_num(str(data.trip_fee_row.trips), weight: "semibold"),
    td_num(data.trip_fee_row.cc_amt_display, weight: "semibold"),
    td_num(data.trip_fee_row.cash_display, fill: slate600),
    td_num(data.trip_fee_row.mta_display),
    td_num(data.trip_fee_row.imp_display),
    td_num(data.trip_fee_row.cong_display),
    td_num(data.trip_fee_row.crz_display),
    td_num(data.trip_fee_row.air_display),
    td_num(data.trip_fee_row.total_fees_display, weight: "bold"),
  )
  #v(2pt)
  #text(size: 6.4pt, style: "italic", fill: slate500)[
    \*#data.summary.cash_note. Statutory fees: MTA = MTA State Surcharge, IMP = Taxi Improvement Fund (TIF), CONG = NYS Congestion Surcharge, CRZ = Congestion Relief Zone (CBDT), AIR = Airport Access Fee.
  ]
]

// Matched E-ZPass Tolls (Always renders exit_lane · exit_plaza)
#if data.ezpass.len() > 0 [
  #section_title("Your Matched E-ZPass Tolls", right_text: data.summary.ezpass_bridge_display)
  #table(
    columns: (auto, 1.5fr, auto, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, left, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DATE / TIME],
      text(size: 7pt, weight: "bold", fill: slate500)[AGENCY · PLAZA],
      text(size: 7pt, weight: "bold", fill: slate500)[TAG],
      text(size: 7pt, weight: "bold", fill: slate500)[TOLL],
    ),
    ..data.ezpass.map(ez => (
      box(text(size: 7.2pt, fill: slate600)[#ez.date_display]),
      text(size: 7.2pt)[#ez.location],
      box(text(size: 7.2pt, fill: slate600)[#ez.tag]),
      box(text(size: 7.3pt, weight: "semibold")[#ez.amount_display]),
    )).flatten()
  )
]

// Matched Tickets (Strictly billed pos_receipt_tickets; displays Fine, Fee, Total)
#if data.tickets.len() > 0 [
  #section_title("Your Matched Tickets & Violations", right_text: data.summary.tickets_bridge_display)
  #table(
    columns: (auto, auto, 1.4fr, auto, auto, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 3.5pt, y: 3pt),
    align: (left, left, left, right, right, right),
    table.header(
      repeat: true,
      text(size: 6.8pt, weight: "bold", fill: slate500)[DATE],
      text(size: 6.8pt, weight: "bold", fill: slate500)[TICKET \#],
      text(size: 6.8pt, weight: "bold", fill: slate500)[REASON / NOTE],
      box(text(size: 6.8pt, weight: "bold", fill: slate500)[FINE]),
      box(text(size: 6.8pt, weight: "bold", fill: slate500)[FEE]),
      box(text(size: 6.8pt, weight: "bold", fill: slate500)[TOTAL]),
    ),
    ..data.tickets.map(tk => (
      box(text(size: 7.2pt, fill: slate600)[#tk.date_display]),
      box(text(size: 7.2pt, weight: "semibold")[#tk.ticket_num]),
      text(size: 7.2pt)[#tk.reason],
      box(text(size: 7.2pt, fill: slate700)[#tk.fine_display]),
      box(text(size: 7.2pt, fill: slate600)[#tk.fee_display]),
      box(text(size: 7.3pt, weight: "semibold")[#tk.amount_display]),
    )).flatten()
  )
]

// Full-Width 11-Column Trip & Fee Detail Table (Strictly Driver's Own Trips, Sorted by Drop-Off Time)
#if data.trip_detail_rows.len() > 0 [
  #section_title("Your Trip & Fee Detail (" + str(data.trip_detail_totals.count) + " Entries · Sorted by Drop-Off)", right_text: "CC: " + data.trip_detail_totals.cc_amt_display + " · Fees: " + data.trip_detail_totals.fees_display)
  #let rows = data.trip_detail_rows
  #let totals = data.trip_detail_totals
  #let th(lbl) = box(text(size: 6.1pt, weight: "bold", fill: slate500)[#lbl])
  #let td_num(val, weight: "regular", fill: slate900) = box(text(size: 6.7pt, weight: weight, fill: fill)[#val])
  #table(
    columns: (auto, 1fr, auto, auto, auto, auto, auto, auto, auto, auto, auto),
    stroke: (x: none, y: 0.3pt + slate200),
    inset: (x: 2pt, y: 2.2pt),
    align: (left, left, left, right, right, right, right, right, right, right, right),
    fill: (_, y) => if y > 0 and y <= rows.len() and calc.even(y) { slate50 } else { none },
    table.header(
      repeat: true,
      th("DROP-OFF"),
      th("TRIP #"),
      th("TYPE"),
      th("CC AMT"),
      th("CASH*"),
      th("MTA"),
      th("IMP"),
      th("CONG"),
      th("CRZ"),
      th("AIR"),
      th("FEES"),
    ),
    ..rows.map(r => (
      box(text(size: 6.5pt, fill: slate600)[#r.drop_time_display]),
      box(text(size: 6.6pt, fill: slate900)[#r.trip_num]),
      box(text(
        size: 6.2pt,
        weight: "semibold",
        fill: if r.type.starts-with("Curb") { emerald700 }
              else if r.type == "CC (Pend)" or r.type == "CC Adj" { amber700 }
              else if r.type == "Cash" { slate600 }
              else { slate700 }
      )[#r.type]),
      td_num(r.cc_amt_display, weight: if r.cc_amt_display == "—" { "regular" } else { "semibold" }, fill: if r.cc_amt_display == "—" { slate500 } else { slate900 }),
      td_num(r.cash_display, fill: if r.cash_display == "—" { slate500 } else { slate600 }),
      td_num(r.mta_display, fill: if r.mta_display == "—" { slate500 } else { slate700 }),
      td_num(r.imp_display, fill: if r.imp_display == "—" { slate500 } else { slate700 }),
      td_num(r.cong_display, fill: if r.cong_display == "—" { slate500 } else { slate700 }),
      td_num(r.crz_display, fill: if r.crz_display == "—" { slate500 } else { slate700 }),
      td_num(r.air_display, fill: if r.air_display == "—" { slate500 } else { slate700 }),
      td_num(r.fees_display, weight: if r.fees_display == "—" { "regular" } else { "semibold" }, fill: if r.fees_display == "—" { slate500 } else { slate900 }),
    )).flatten(),
    table.cell(colspan: 3, fill: slate100)[#text(size: 6.8pt, weight: "bold", fill: slate900)[Your Total (#totals.count)]],
    table.cell(fill: slate100)[#td_num(totals.cc_amt_display, weight: "bold")],
    table.cell(fill: slate100)[#td_num(totals.cash_display, weight: "bold", fill: slate700)],
    table.cell(fill: slate100)[#td_num(totals.mta_display, weight: "bold")],
    table.cell(fill: slate100)[#td_num(totals.imp_display, weight: "bold")],
    table.cell(fill: slate100)[#td_num(totals.cong_display, weight: "bold")],
    table.cell(fill: slate100)[#td_num(totals.crz_display, weight: "bold")],
    table.cell(fill: slate100)[#td_num(totals.air_display, weight: "bold")],
    table.cell(fill: slate100)[#td_num(totals.fees_display, weight: "bold")],
  )
  #v(2.5pt)
  #text(size: 6.3pt, style: "italic", fill: slate500)[
    \*#data.summary.cash_note. Credit card trips appear in CC Amt on the statement in which they settle#if data.trip_detail_has_pending_cc [ (unsettled rows show CC (Pend) with their statutory fees)].
  ]
]
