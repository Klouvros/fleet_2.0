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
#let emerald100 = rgb("#D1FAE5")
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
  margin: (top: 0.48in, bottom: 0.65in, left: 0.48in, right: 0.48in),
  footer: context [
    #line(length: 100%, stroke: 0.5pt + slate200)
    #v(4pt)
    #grid(
      columns: (1fr, auto),
      gutter: 8pt,
      text(size: 6.5pt, fill: slate500)[
        Queens Medallion Leasing · Weekly Medallion Settlement Statement (NYC TLC § 58-21 & NY Tax Law Arts. 28/28-A).
        MTA State Surcharge, TIF, NYS Congestion Surcharge, CBDT, and Airport Access Fees are pass-through statutory remittances.
      ],
      align(right, text(size: 6.8pt, weight: "semibold", fill: slate600)[
        Page #counter(page).display("1 of 1", both: true)
      ])
    )
  ]
)

#set text(font: "Inter", size: 8.5pt, fill: slate900)
#set par(leading: 0.55em)

#let pill(label, bg: slate100, fg: slate700) = box(
  fill: bg,
  inset: (x: 6pt, y: 2.5pt),
  radius: 4pt,
  text(size: 7pt, weight: "semibold", fill: fg)[#label]
)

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

// ============================================================================
// Header & Statement Metadata Pill
// ============================================================================
#grid(
  columns: (1fr, auto),
  gutter: 12pt,
  align: (left + top, right + top),
  [
    #text(size: 14pt, weight: "bold", fill: slate900)[Queens Medallion Leasing]
    #v(2pt)
    #text(size: 8.5pt, fill: slate600)[Weekly Medallion Settlement Statement · Primary Driver Copy]
    #v(5pt)
    #text(size: 9pt, weight: "semibold", fill: slate900)[#data.driver.name]
    #if data.driver.hack_license != "" [
      #h(6pt)
      #pill("Hack " + data.driver.hack_license, bg: slate100, fg: slate700)
    ]
    #if data.driver.lease_type != "" [
      #h(4pt)
      #pill(data.driver.lease_type, bg: slate100, fg: slate700)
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

// Compliance Strip
#block(
  width: 100%,
  fill: slate50,
  stroke: 0.6pt + slate200,
  radius: 5pt,
  inset: (x: 8pt, y: 5pt),
  grid(
    columns: (1fr, 1fr, 1fr, 1fr, 1fr),
    gutter: 6pt,
    [
      #text(size: 6.5pt, weight: "semibold", fill: slate500)[DRIVER TLC EXP] \
      #text(size: 7.5pt, weight: "semibold", fill: slate900)[#data.compliance.driver_tlc_exp]
    ],
    [
      #text(size: 6.5pt, weight: "semibold", fill: slate500)[DRIVER DMV EXP] \
      #text(size: 7.5pt, weight: "semibold", fill: slate900)[#data.compliance.driver_dmv_exp]
    ],
    [
      #text(size: 6.5pt, weight: "semibold", fill: slate500)[TLC INSPECTION] \
      #text(size: 7.5pt, weight: "semibold", fill: slate900)[#data.compliance.med_tlc_insp]
    ],
    [
      #text(size: 6.5pt, weight: "semibold", fill: slate500)[MILE RUN DUE] \
      #text(size: 7.5pt, weight: "semibold", fill: slate900)[#data.compliance.med_mile_run]
    ],
    [
      #text(size: 6.5pt, weight: "semibold", fill: slate500)[NY STATE INSP] \
      #text(size: 7.5pt, weight: "semibold", fill: slate900)[#data.compliance.med_state_insp]
    ],
  )
)

#v(7pt)

// ============================================================================
// Hero Settlement Card
// ============================================================================
#let hero_bg = if data.hero.tone == "emerald" { emerald50 } else if data.hero.tone == "red" { red50 } else { slate50 }
#let hero_border = if data.hero.tone == "emerald" { emerald600 } else if data.hero.tone == "red" { red600 } else { slate200 }
#let hero_fg = if data.hero.tone == "emerald" { emerald700 } else if data.hero.tone == "red" { red700 } else { slate900 }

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
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[TOTAL CC EARNINGS] \
        #text(size: 9.5pt, weight: "bold", fill: slate900)[#data.bridge.cc_earnings_total_display]
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[TOTAL CHARGES] \
        #text(size: 9.5pt, weight: "bold", fill: slate900)[#data.bridge.total_charges_display]
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[PREVIOUS BALANCE] \
        #text(size: 9.5pt, weight: "bold", fill: slate900)[#data.bridge.previous_balance_display]
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[ENDING BALANCE] \
        #text(size: 9.5pt, weight: "bold", fill: slate900)[#data.bridge.ending_balance_display]
      ],
    )
  ]
)

// ============================================================================
// Settlement Bridge Summary & All-Drivers Rollup
// ============================================================================
#section_title("Settlement Bridge")

#table(
  columns: (1fr, auto),
  stroke: (x: none, y: 0.4pt + slate200),
  inset: (x: 4pt, y: 4pt),
  align: (left, right),
  [Credit Card Trips (#data.bridge.cc_trips_count trips)], [#data.bridge.cc_trips_total_display],
  ..if data.bridge.curb_credits_count > 0 {
    ([Curb Credits & Adjustments (#data.bridge.curb_credits_count item#if data.bridge.curb_credits_count != 1 [s])], [#data.bridge.curb_credits_total_display])
  } else { () },
  table.cell(fill: slate50)[*Total Credit Card Earnings*], table.cell(fill: slate50)[*#data.bridge.cc_earnings_total_display*],
  [Taxes & Statutory Surcharges], [-#data.bridge.taxes_total_display],
  [Leasing & TLC Fees], [-#data.bridge.leasing_total_display],
  ..if data.garage_items.len() > 0 { ([Garage & Repairs], [-#data.bridge.garage_total_display]) } else { () },
  ..if data.loan_deposit_items.len() > 0 { ([Loans, Deposits & Savings], [-#data.bridge.loans_total_display]) } else { () },
  ..if data.other_items.len() > 0 { ([Other Charges / Adjustments], [-#data.bridge.other_total_display]) } else { () },
  ..if data.ezpass.len() > 0 or data.bridge.ezpass_total_display != "$0.00" { ([E-ZPass Tolls], [-#data.bridge.ezpass_total_display]) } else { () },
  ..if data.tickets.len() > 0 or data.bridge.tickets_total_display != "$0.00" { ([Tickets & Violations], [-#data.bridge.tickets_total_display]) } else { () },
  table.cell(fill: slate50)[*Total Charges & Deductions*], table.cell(fill: slate50)[*-#data.bridge.total_charges_display*],
  [Previous Balance Carried Forward], [#data.bridge.previous_balance_display],
  table.cell(fill: hero_bg)[*#data.hero.label*], table.cell(fill: hero_bg)[*#data.hero.amount_display*],
)

// Highlighted Curb Credits & Adjustments Callout
#if data.curb_credits.len() > 0 [
  #v(7pt)
  #block(
    width: 100%,
    fill: amber50,
    stroke: 0.75pt + amber600,
    radius: 6pt,
    inset: 8pt,
    [
      #grid(
        columns: (1fr, auto),
        align: (left + horizon, right + horizon),
        [#pill("Curb Credit", bg: amber100, fg: amber700) #h(5pt) #text(size: 8.5pt, weight: "bold", fill: amber700)[Curb Credits & Adjustments]],
        text(size: 8.5pt, weight: "bold", fill: amber700)[#data.bridge.curb_credits_total_display]
      )
      #v(4pt)
      #table(
        columns: (auto, auto, auto, 1fr, auto),
        stroke: (x: none, y: 0.35pt + amber100),
        inset: (x: 4pt, y: 3.5pt),
        align: (left, left, left, left, right),
        table.header(
          repeat: true,
          text(size: 7pt, weight: "bold", fill: amber700)[DATE],
          text(size: 7pt, weight: "bold", fill: amber700)[DRIVER],
          text(size: 7pt, weight: "bold", fill: amber700)[TRIP / REF \#],
          text(size: 7pt, weight: "bold", fill: amber700)[DESCRIPTION],
          text(size: 7pt, weight: "bold", fill: amber700)[AMOUNT],
        ),
        ..data.curb_credits.map(c => (
          text(size: 7.5pt)[#c.date_display],
          text(size: 7.5pt)[#c.driver_name],
          text(size: 7.5pt, weight: "semibold")[#c.ref_num],
          text(size: 7.5pt, fill: slate700)[#c.note],
          text(size: 7.5pt, weight: "bold", fill: amber700)[#c.amount_display],
        )).flatten()
      )
    ]
  )
]

// All-Drivers Rollup
#if data.driver_rollup.len() > 0 [
  #section_title("All-Drivers Activity Rollup")
  #table(
    columns: (1.5fr, auto, auto, auto, auto, auto, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3.5pt),
    align: (left, left, right, right, right, right, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DRIVER],
      text(size: 7pt, weight: "bold", fill: slate500)[ROLE],
      text(size: 7pt, weight: "bold", fill: slate500)[CC TRIPS],
      text(size: 7pt, weight: "bold", fill: slate500)[CC EARNINGS],
      text(size: 7pt, weight: "bold", fill: slate500)[TAXES],
      text(size: 7pt, weight: "bold", fill: slate500)[TOLLS/TKTS],
      text(size: 7pt, weight: "bold", fill: slate500)[CASH (INFO)],
    ),
    ..data.driver_rollup.map(d => (
      text(size: 7.5pt, weight: "semibold")[#d.name #if d.hack_license != "" [ (#d.hack_license)]],
      text(size: 7pt, fill: slate600)[#d.role],
      text(size: 7.5pt)[#d.cc_trips_count],
      text(size: 7.5pt, weight: "semibold")[#d.cc_total_display],
      text(size: 7.5pt)[#d.taxes_display],
      text(size: 7.5pt)[#d.tolls_tickets_display],
      text(size: 7.5pt, fill: slate600)[#d.cash_total_display (#d.cash_trips)],
    )).flatten()
  )
]

// Leasing & TLC Fees
#if data.leasing_items.len() > 0 [
  #section_title("Leasing & TLC Fees", right_text: data.leasing_total_display)
  #table(
    columns: (auto, 1.5fr, 1.5fr, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3.5pt),
    align: (left, left, left, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DATE],
      text(size: 7pt, weight: "bold", fill: slate500)[CHARGE],
      text(size: 7pt, weight: "bold", fill: slate500)[NOTE],
      text(size: 7pt, weight: "bold", fill: slate500)[AMOUNT],
    ),
    ..data.leasing_items.map(it => (
      text(size: 7.5pt, fill: slate600)[#it.date_display],
      text(size: 7.5pt, weight: "medium")[#it.label],
      text(size: 7.5pt, fill: slate600)[#it.note],
      text(size: 7.5pt, weight: "semibold")[#it.amount_display],
    )).flatten()
  )
]

// Taxes & Statutory Surcharges by Driver
#if data.taxes_by_driver.len() > 0 [
  #section_title("Taxes & Statutory Surcharges", right_text: data.taxes_total_display)
  #for grp in data.taxes_by_driver [
    #text(size: 7.8pt, weight: "bold", fill: slate700)[#grp.driver_name (#grp.role) · Subtotal: #grp.subtotal_display]
    #v(2pt)
    #table(
      columns: (1fr, auto),
      stroke: (x: none, y: 0.35pt + slate200),
      inset: (x: 4pt, y: 2.8pt),
      align: (left, right),
      ..grp.items.map(tx => (
        text(size: 7.5pt)[#tx.label],
        text(size: 7.5pt, weight: "medium")[#tx.amount_display],
      )).flatten()
    )
    #v(3pt)
  ]
]

// Garage & Repairs
#if data.garage_items.len() > 0 [
  #section_title("Garage & Repairs", right_text: data.garage_total_display)
  #table(
    columns: (auto, 1.4fr, 1.6fr, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, left, right),
    ..data.garage_items.map(it => (
      text(size: 7.5pt, fill: slate600)[#it.date_display],
      text(size: 7.5pt, weight: "medium")[#it.label],
      text(size: 7.5pt, fill: slate600)[#it.note],
      text(size: 7.5pt, weight: "semibold")[#it.amount_display],
    )).flatten()
  )
]

// Loans, Deposits & Savings
#if data.loan_deposit_items.len() > 0 [
  #section_title("Loans, Deposits & Savings", right_text: data.loans_total_display)
  #table(
    columns: (1.4fr, 1.4fr, auto, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, right, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[ITEM],
      text(size: 7pt, weight: "bold", fill: slate500)[NOTE],
      text(size: 7pt, weight: "bold", fill: slate500)[REMAINING],
      text(size: 7pt, weight: "bold", fill: slate500)[THIS WEEK],
    ),
    ..data.loan_deposit_items.map(it => (
      text(size: 7.5pt, weight: "medium")[#it.label],
      text(size: 7.5pt, fill: slate600)[#it.note],
      text(size: 7.5pt, fill: slate600)[#it.at("amount_left_display", default: "—")],
      text(size: 7.5pt, weight: "semibold")[#it.amount_display],
    )).flatten()
  )
]

// Other Charges
#if data.other_items.len() > 0 [
  #section_title("Other Charges & Adjustments", right_text: data.other_total_display)
  #table(
    columns: (auto, 1.4fr, 1.6fr, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, left, right),
    ..data.other_items.map(it => (
      text(size: 7.5pt, fill: slate600)[#it.date_display],
      text(size: 7.5pt, weight: "medium")[#it.label],
      text(size: 7.5pt, fill: slate600)[#it.note],
      text(size: 7.5pt, weight: "semibold")[#it.amount_display],
    )).flatten()
  )
]

// E-ZPass Tolls (Matched + UNASSIGNED inline)
#if data.ezpass.len() > 0 [
  #section_title("E-ZPass Tolls", right_text: data.ezpass_total_display)
  #table(
    columns: (auto, 1.1fr, 1.4fr, auto, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, left, left, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DATE / TIME],
      text(size: 7pt, weight: "bold", fill: slate500)[DRIVER],
      text(size: 7pt, weight: "bold", fill: slate500)[PLAZA / LANE],
      text(size: 7pt, weight: "bold", fill: slate500)[TAG],
      text(size: 7pt, weight: "bold", fill: slate500)[TOLL],
    ),
    ..data.ezpass.map(ez => (
      text(size: 7.3pt, fill: slate600)[#ez.date_display],
      if ez.is_unassigned { pill("UNASSIGNED", bg: amber100, fg: amber700) } else { text(size: 7.3pt)[#ez.driver_name] },
      text(size: 7.3pt)[#ez.plaza],
      text(size: 7.3pt, fill: slate600)[#ez.tag],
      text(size: 7.3pt, weight: "semibold")[#ez.amount_display],
    )).flatten()
  )
]

// Tickets & Violations
#if data.tickets.len() > 0 [
  #section_title("Tickets & Violations", right_text: data.tickets_total_display)
  #table(
    columns: (auto, 1fr, auto, 1.4fr, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, left, left, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DATE],
      text(size: 7pt, weight: "bold", fill: slate500)[DRIVER],
      text(size: 7pt, weight: "bold", fill: slate500)[TICKET \#],
      text(size: 7pt, weight: "bold", fill: slate500)[REASON / NOTE],
      text(size: 7pt, weight: "bold", fill: slate500)[AMOUNT],
    ),
    ..data.tickets.map(tk => (
      text(size: 7.3pt, fill: slate600)[#tk.date_display],
      if tk.is_unassigned { pill("UNASSIGNED", bg: amber100, fg: amber700) } else { text(size: 7.3pt)[#tk.driver_name] },
      text(size: 7.3pt, weight: "semibold")[#tk.ticket_num],
      text(size: 7.3pt)[#tk.reason],
      text(size: 7.3pt, weight: "semibold")[#tk.amount_display],
    )).flatten()
  )
]

// Compact 2-Column Credit Card Trip Log (60+ trips fit cleanly in 2-3 total pages)
#if data.cc_trips.len() > 0 [
  #section_title("Credit Card Trip Log (" + str(data.cc_trips.len()) + " Trips)", right_text: data.bridge.cc_trips_total_display)
  #let trips = data.cc_trips
  #let half = calc.ceil(trips.len() / 2)
  #let left_trips = trips.slice(0, half)
  #let right_trips = trips.slice(half)
  #let trip_table(items) = table(
    columns: (auto, 1fr, auto),
    stroke: (x: none, y: 0.3pt + slate200),
    inset: (x: 3pt, y: 2.2pt),
    align: (left, left, right),
    table.header(
      repeat: true,
      text(size: 6.5pt, weight: "bold", fill: slate500)[DATE],
      text(size: 6.5pt, weight: "bold", fill: slate500)[TRIP \# / DRIVER],
      text(size: 6.5pt, weight: "bold", fill: slate500)[NET],
    ),
    ..items.map(t => (
      text(size: 6.8pt, fill: slate600)[#t.date_display],
      text(size: 6.8pt)[#t.trip_num],
      text(size: 6.8pt, weight: "semibold")[#t.amount_display],
    )).flatten()
  )
  #grid(
    columns: (1fr, 1fr),
    gutter: 10pt,
    trip_table(left_trips),
    if right_trips.len() > 0 { trip_table(right_trips) } else { [] }
  )
]
