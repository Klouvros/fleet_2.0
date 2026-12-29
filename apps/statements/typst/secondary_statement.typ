#let data = json(bytes(sys.inputs.at("data")))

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
  margin: (top: 0.45in, bottom: 0.68in, left: 0.45in, right: 0.45in),
  footer: context [
    #line(length: 100%, stroke: 0.5pt + slate200)
    #v(4pt)
    #grid(
      columns: (1fr, auto),
      gutter: 8pt,
      [
        #text(size: 6.5pt, weight: "semibold", fill: slate700)[
          Questions? Queens Medallion Leasing · #data.support_contact
        ] \
        #text(size: 6.2pt, fill: slate500)[
          Secondary Driver Earnings Summary (NYC TLC § 58-21 & NY Tax Law Arts. 28/28-A).
          Shows strictly your own trips, credit card earnings, statutory taxes/surcharges, and matched tolls/tickets.
        ]
      ],
      align(right + bottom, text(size: 6.8pt, weight: "semibold", fill: slate600)[
        Page #counter(page).display("1 of 1", both: true)
      ])
    )
  ]
)

#set text(font: "Inter", size: 8.5pt, fill: slate900)
#set par(leading: 0.55em)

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

#let section_title(title, right_text: none) = {
  v(8pt)
  grid(
    columns: (1fr, auto),
    align: (left + bottom, right + bottom),
    text(size: 8.5pt, weight: "bold", fill: slate900, tracking: 0.3pt)[#upper(title)],
    if right_text != none { text(size: 8pt, weight: "semibold", fill: slate600)[#right_text] } else { [] }
  )
  v(3pt)
  line(length: 100%, stroke: 0.75pt + slate200)
  v(4pt)
}

// Header
#grid(
  columns: (1fr, auto),
  gutter: 12pt,
  align: (left + top, right + top),
  [
    #text(size: 14pt, weight: "bold", fill: slate900)[Queens Medallion Leasing]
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

// Driver Compliance Strip (Strictly Driver's Own License Dates)
#block(
  width: 100%,
  fill: slate50,
  stroke: 0.6pt + slate200,
  radius: 5pt,
  inset: (x: 8pt, y: 5pt),
  grid(
    columns: (1fr, 1fr),
    gutter: 8pt,
    compliance_cell("YOUR TLC LICENSE EXP", data.driver.tlc_exp, data.driver.tlc_exp_status, data.driver.tlc_exp_badge),
    compliance_cell("YOUR DMV LICENSE EXP", data.driver.dmv_exp, data.driver.dmv_exp_status, data.driver.dmv_exp_badge),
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
      text(size: 18pt, weight: "bold", fill: hero_fg)[#data.hero.amount_display]
    )
    #v(7pt)
    #line(length: 100%, stroke: 0.5pt + slate200)
    #v(6pt)
    #grid(
      columns: (1fr, 1fr, 1fr, 1fr),
      gutter: 8pt,
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[YOUR CC EARNINGS] \
        #text(size: 9.5pt, weight: "bold", fill: slate900)[#data.summary.cc_earnings_total_display]
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[TAXES & SURCHARGES] \
        #text(size: 9.5pt, weight: "bold", fill: tone_color(data.summary.taxes_bridge_tone))[#data.summary.taxes_bridge_display]
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[MATCHED TOLLS & TKTS] \
        #text(size: 9.5pt, weight: "bold", fill: tone_color(data.summary.tolls_tickets_bridge_tone))[#data.summary.tolls_tickets_bridge_display]
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[CASH\* (INFO ONLY)] \
        #text(size: 9.5pt, weight: "bold", fill: slate700)[#data.summary.cash_total_display] \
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
    ([Credit Card Trips (#data.summary.cc_trips_count trip#if data.summary.cc_trips_count != 1 [s])], [#data.summary.cc_trips_total_display])
  } else { () },
  ..if data.summary.cc_adjs_count > 0 {
    ([Credit Card Adjustments (#data.summary.cc_adjs_count item#if data.summary.cc_adjs_count != 1 [s])], [#data.summary.cc_adjs_total_display])
  } else { () },
  table.cell(fill: slate50)[*Total Driver Credit Card Earnings*], table.cell(fill: slate50)[*#data.summary.cc_earnings_total_display*],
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
  table.cell(fill: hero_bg)[#text(weight: "bold", fill: hero_fg)[#data.summary.net_driver_cc_earnings_display]],
)

// Unified Single-Driver Trip & Statutory Fee Breakdown Summary
#if data.trip_fee_row.has_activity [
  #section_title("Your Trip & Statutory Fee Breakdown", right_text: "Total Fees: " + data.trip_fee_row.total_fees_display)
  #let th(lbl) = box(text(size: 6.5pt, weight: "bold", fill: slate500)[#lbl])
  #let td_num(val, weight: "regular", fill: slate900) = box(text(size: 7.5pt, weight: weight, fill: fill)[#val])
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
  #text(size: 6.5pt, style: "italic", fill: slate500)[
    \*#data.summary.cash_note. Statutory fees: MTA = MTA State Surcharge, IMP = Taxi Improvement Fund (TIF), CONG = NYS Congestion Surcharge, CRZ = Congestion Relief Zone (CBDT), AIR = Airport Access Fee.
  ]
]

// Matched E-ZPass Tolls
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
      text(size: 7pt, weight: "bold", fill: slate500)[PLAZA / LANE],
      text(size: 7pt, weight: "bold", fill: slate500)[TAG],
      text(size: 7pt, weight: "bold", fill: slate500)[TOLL],
    ),
    ..data.ezpass.map(ez => (
      text(size: 7.3pt, fill: slate600)[#ez.date_display],
      text(size: 7.3pt)[#ez.plaza],
      text(size: 7.3pt, fill: slate600)[#ez.tag],
      box(text(size: 7.3pt, weight: "semibold")[#ez.amount_display]),
    )).flatten()
  )
]

// Matched Tickets (Strictly billed pos_receipt_tickets only)
#if data.tickets.len() > 0 [
  #section_title("Your Matched Tickets & Violations", right_text: data.summary.tickets_bridge_display)
  #table(
    columns: (auto, auto, 1.5fr, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, left, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DATE],
      text(size: 7pt, weight: "bold", fill: slate500)[TICKET \#],
      text(size: 7pt, weight: "bold", fill: slate500)[REASON / NOTE],
      text(size: 7pt, weight: "bold", fill: slate500)[AMOUNT],
    ),
    ..data.tickets.map(tk => (
      text(size: 7.3pt, fill: slate600)[#tk.date_display],
      text(size: 7.3pt, weight: "semibold")[#tk.ticket_num],
      text(size: 7.3pt)[#tk.reason],
      box(text(size: 7.3pt, weight: "semibold")[#tk.amount_display]),
    )).flatten()
  )
]

// Unified Chronological Credit Card Trips Table (Meter + Curb)
#if data.cc_trips.len() > 0 [
  #section_title("Your Credit Card Trips (" + str(data.cc_trips.len()) + " Trips)", right_text: data.summary.cc_earnings_total_display)
  #let trips = data.cc_trips
  #let half = calc.ceil(trips.len() / 2)
  #let left_trips = trips.slice(0, half)
  #let right_trips = trips.slice(half)
  #let trip_table(items) = table(
    columns: (auto, 1fr, auto, auto),
    stroke: (x: none, y: 0.3pt + slate200),
    inset: (x: 2.5pt, y: 2.2pt),
    align: (left, left, left, right),
    table.header(
      repeat: true,
      text(size: 6.4pt, weight: "bold", fill: slate500)[DATE / TIME],
      text(size: 6.4pt, weight: "bold", fill: slate500)[TRIP \#],
      text(size: 6.4pt, weight: "bold", fill: slate500)[SOURCE],
      text(size: 6.4pt, weight: "bold", fill: slate500)[AMOUNT],
    ),
    ..items.map(t => (
      box(text(size: 6.7pt, fill: slate600)[#t.date_display]),
      text(size: 6.7pt)[#t.trip_num],
      box(text(size: 6.4pt, weight: "semibold", fill: if t.source == "Curb" { emerald700 } else if t.source == "CC Adj" { amber700 } else { slate500 })[#t.source]),
      box(text(size: 6.8pt, weight: "semibold")[#t.amount_display]),
    )).flatten()
  )
  #grid(
    columns: (1fr, 1fr),
    gutter: 8pt,
    trip_table(left_trips),
    if right_trips.len() > 0 { trip_table(right_trips) } else { [] }
  )
]
