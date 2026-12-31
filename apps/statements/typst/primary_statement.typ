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
          NYC TLC § 58-21 & NY Tax Law Arts. 28/28-A · MTA, TIF (IMP), Congestion, CRZ (CBDT) & Airport Fees are statutory pass-through remittances.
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
  #text(size: 6.2pt, weight: "semibold", fill: slate500)[#label] \
  #text(
    size: 7.3pt,
    weight: "semibold",
    fill: if status == "EXPIRED" { red700 } else if status == "DUE_SOON" { amber700 } else { slate900 }
  )[#date_str]
  #if badge != "" [
    #h(3pt)
    #if status == "EXPIRED" {
      pill(badge, bg: red100, fg: red700)
    } else {
      pill(badge, bg: amber100, fg: amber700)
    }
  ]
]

// Sticky block guarantees section headers are NEVER orphaned at the bottom of a page
#let section_title(title, right_text: none, right_tone: "slate") = block(
  sticky: true,
  above: 9pt,
  below: 4pt,
  width: 100%,
  [
    #grid(
      columns: (1fr, auto),
      align: (left + bottom, right + bottom),
      text(size: 8.4pt, weight: "bold", fill: slate900, tracking: 0.3pt)[#upper(title)],
      if right_text != none {
        box(text(size: 8pt, weight: "semibold", fill: if right_tone == "emerald" { emerald700 } else if right_tone == "red" { red700 } else { slate600 })[#right_text])
      } else { [] }
    )
    #v(3pt)
    #line(length: 100%, stroke: 0.75pt + slate200)
  ]
)

// ============================================================================
// Header & Statement Metadata Pill
// ============================================================================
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
    #text(size: 8.5pt, fill: slate600)[Weekly Medallion Settlement Statement · Primary Driver Copy]
    #v(1.5pt)
    #text(size: 7.2pt, fill: slate500)[#data.support_contact]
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
      box(text(size: 18pt, weight: "bold", fill: hero_fg)[#data.hero.amount_display])
    )
    #v(7pt)
    #line(length: 100%, stroke: 0.5pt + slate200)
    #v(6pt)
    #grid(
      columns: (1fr, 1fr, 1fr, 1fr),
      gutter: 8pt,
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[TOTAL CC EARNINGS] \
        #box(text(size: 9.5pt, weight: "bold", fill: slate900)[#data.bridge.cc_earnings_total_display])
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[#upper(data.bridge.total_charges_label)] \
        #box(text(size: 9.5pt, weight: "bold", fill: tone_color(data.bridge.total_charges_tone))[#data.bridge.total_charges_display])
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[PREVIOUS BALANCE] \
        #box(text(size: 9.5pt, weight: "bold", fill: tone_color(data.bridge.previous_balance_tone))[#data.bridge.previous_balance_display])
      ],
      [
        #text(size: 6.8pt, weight: "semibold", fill: slate500)[ENDING BALANCE] \
        #box(text(size: 9.5pt, weight: "bold", fill: tone_color(data.bridge.ending_balance_tone))[#data.bridge.ending_balance_display])
      ],
    )
  ]
)

// ============================================================================
// Settlement Bridge Summary (Strict DRIVERPAYMENT partition; hides $0.00 rows)
// ============================================================================
#section_title("Settlement Bridge")

#table(
  columns: (1fr, auto),
  stroke: (x: none, y: 0.4pt + slate200),
  inset: (x: 4pt, y: 4pt),
  align: (left, right),
  ..if data.bridge.cc_trips_count > 0 {
    ([Credit Card Transactions (#data.bridge.cc_header_count)], box(text(size: 8pt)[#data.bridge.cc_trips_total_display]))
  } else { () },
  ..if data.bridge.cc_adjs_count > 0 {
    ([Credit Card Adjustments (#data.bridge.cc_adjs_count item#if data.bridge.cc_adjs_count != 1 [s])], box(text(size: 8pt)[#data.bridge.cc_adjs_total_display]))
  } else { () },
  table.cell(fill: slate50)[*Total Credit Card Earnings*], table.cell(fill: slate50)[#box(text(weight: "bold")[#data.bridge.cc_earnings_total_display])],
  ..if data.bridge.taxes_is_nonzero {
    ([Taxes & Statutory Surcharges], amt_cell(data.bridge.taxes_total_display, tone: data.bridge.taxes_tone))
  } else { () },
  ..if data.bridge.leasing_is_nonzero {
    ([Leasing & TLC Fees], amt_cell(data.bridge.leasing_total_display, tone: data.bridge.leasing_tone))
  } else { () },
  ..if data.bridge.garage_is_nonzero {
    ([Garage & Repairs], amt_cell(data.bridge.garage_total_display, tone: data.bridge.garage_tone))
  } else { () },
  ..if data.bridge.loans_is_nonzero {
    ([Loans, Deposits & Savings], amt_cell(data.bridge.loans_total_display, tone: data.bridge.loans_tone))
  } else { () },
  ..if data.bridge.other_is_nonzero {
    ([Other Charges & Adjustments], amt_cell(data.bridge.other_total_display, tone: data.bridge.other_tone))
  } else { () },
  ..if data.bridge.ezpass_is_nonzero {
    ([E-ZPass Tolls], amt_cell(data.bridge.ezpass_total_display, tone: data.bridge.ezpass_tone))
  } else { () },
  ..if data.bridge.tickets_is_nonzero {
    ([Tickets & Violations], amt_cell(data.bridge.tickets_total_display, tone: data.bridge.tickets_tone))
  } else { () },
  ..if data.bridge.total_charges_is_nonzero {
    (
      table.cell(fill: slate50)[*#data.bridge.total_charges_label*],
      table.cell(fill: slate50)[#amt_cell(data.bridge.total_charges_display, tone: data.bridge.total_charges_tone, weight: "bold")]
    )
  } else { () },
  ..if data.bridge.previous_balance_is_nonzero {
    (
      [
        Previous Balance Carried Forward
        #if data.bridge.previous_balance_ref != "" [
          \ #text(size: 6.8pt, fill: slate500)[#data.bridge.previous_balance_ref]
        ]
      ],
      amt_cell(data.bridge.previous_balance_display, tone: data.bridge.previous_balance_tone, weight: "semibold")
    )
  } else { () },
  ..if data.bridge.show_payment_row {
    (
      [#data.bridge.payment_row_label],
      amt_cell(data.bridge.payment_row_display, tone: data.bridge.payment_row_tone, weight: "semibold")
    )
  } else { () },
  table.cell(fill: hero_bg)[*#data.hero.label*],
  table.cell(fill: hero_bg)[#box(text(weight: "bold", fill: hero_fg)[#data.hero.amount_display])],
)

// ============================================================================
// Shift Drivers Summary & Contact (Shown whenever >= 1 Secondary shift driver)
// ============================================================================
#if data.shift_drivers_summary.len() > 0 [
  #section_title("Shift Drivers Summary & Contact")
  #let th(lbl) = box(text(size: 6.5pt, weight: "bold", fill: slate500)[#lbl])
  #table(
    columns: (1fr, auto, auto, auto, auto, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 3.5pt, y: 3.2pt),
    align: (left, right, right, right, right, right),
    table.header(
      repeat: true,
      text(size: 6.5pt, weight: "bold", fill: slate500)[DRIVER & CONTACT],
      th("CC EARNINGS"),
      th("TAXES"),
      th("E-ZPASS"),
      th("TICKETS"),
      th("NET EARNINGS"),
    ),
    ..data.shift_drivers_summary.map(d => (
      if d.is_unknown [
        #pill("UNKNOWN", bg: amber100, fg: amber700)
        #h(4pt)
        #text(size: 7pt, fill: slate600)[Unassigned cab tolls/tickets]
      ] else [
        #text(size: 7.5pt, weight: "semibold", fill: slate900)[#d.driver_name]
        #if d.hack_license != "" [
          #h(4pt)
          #text(size: 6.5pt, fill: slate500)[Hack #d.hack_license]
        ]
        #if d.contact_line != "" [
          \ #text(size: 6.4pt, fill: slate500)[#d.contact_line]
        ]
      ],
      box(text(size: 7.5pt, weight: "medium")[#d.cc_earnings_display]),
      box(text(size: 7.5pt, fill: slate700)[#d.taxes_display]),
      box(text(size: 7.5pt, fill: slate700)[#d.ezpass_display]),
      box(text(size: 7.5pt, fill: slate700)[#d.tickets_display]),
      amt_cell(d.net_earnings_display, tone: d.net_tone, weight: "bold", size: 7.6pt),
    )).flatten()
  )
]

// Leasing & TLC Fees
#if data.leasing_items.len() > 0 [
  #section_title("Leasing & TLC Fees", right_text: data.leasing_total_display, right_tone: data.leasing_total_tone)
  #table(
    columns: (auto, 1.5fr, 1.5fr, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3.2pt),
    align: (left, left, left, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DATE],
      text(size: 7pt, weight: "bold", fill: slate500)[CHARGE],
      text(size: 7pt, weight: "bold", fill: slate500)[NOTE],
      text(size: 7pt, weight: "bold", fill: slate500)[AMOUNT],
    ),
    ..data.leasing_items.map(it => (
      box(text(size: 7.4pt, fill: slate600)[#it.date_display]),
      text(size: 7.4pt, weight: "medium")[#it.label],
      text(size: 7.4pt, fill: slate600)[#it.note],
      amt_cell(it.amount_display, tone: it.amount_tone, weight: "semibold", size: 7.5pt),
    )).flatten()
  )
]

// Garage & Repairs
#if data.garage_items.len() > 0 [
  #section_title("Garage & Repairs", right_text: data.garage_total_display, right_tone: data.garage_total_tone)
  #table(
    columns: (auto, 1.4fr, 1.6fr, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, left, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DATE],
      text(size: 7pt, weight: "bold", fill: slate500)[ITEM],
      text(size: 7pt, weight: "bold", fill: slate500)[NOTE],
      text(size: 7pt, weight: "bold", fill: slate500)[AMOUNT],
    ),
    ..data.garage_items.map(it => (
      box(text(size: 7.4pt, fill: slate600)[#it.date_display]),
      text(size: 7.4pt, weight: "medium")[#it.label],
      text(size: 7.4pt, fill: slate600)[#it.note],
      amt_cell(it.amount_display, tone: it.amount_tone, weight: "semibold", size: 7.5pt),
    )).flatten()
  )
]

// Loans, Deposits & Savings (STRICTLY actual DRIVERPAYMENT activity rows for this statement)
#if data.loan_deposit_items.len() > 0 [
  #section_title("Loans, Deposits & Savings", right_text: data.loans_total_display, right_tone: data.loans_total_tone)
  #table(
    columns: (auto, 1.4fr, 1.6fr, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, left, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DATE],
      text(size: 7pt, weight: "bold", fill: slate500)[ITEM],
      text(size: 7pt, weight: "bold", fill: slate500)[NOTE],
      text(size: 7pt, weight: "bold", fill: slate500)[THIS WEEK],
    ),
    ..data.loan_deposit_items.map(it => (
      box(text(size: 7.4pt, fill: slate600)[#it.date_display]),
      text(size: 7.4pt, weight: "medium")[#it.label],
      text(size: 7.4pt, fill: slate600)[#it.note],
      amt_cell(it.amount_display, tone: it.amount_tone, weight: "semibold", size: 7.5pt),
    )).flatten()
  )
]

// Other Charges & Adjustments
#if data.other_items.len() > 0 [
  #section_title("Other Charges & Adjustments", right_text: data.other_total_display, right_tone: data.other_total_tone)
  #table(
    columns: (auto, 1.4fr, 1.6fr, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 4pt, y: 3pt),
    align: (left, left, left, right),
    table.header(
      repeat: true,
      text(size: 7pt, weight: "bold", fill: slate500)[DATE],
      text(size: 7pt, weight: "bold", fill: slate500)[ITEM],
      text(size: 7pt, weight: "bold", fill: slate500)[NOTE],
      text(size: 7pt, weight: "bold", fill: slate500)[AMOUNT],
    ),
    ..data.other_items.map(it => (
      box(text(size: 7.4pt, fill: slate600)[#it.date_display]),
      text(size: 7.4pt, weight: "medium")[#it.label],
      text(size: 7.4pt, fill: slate600)[#it.note],
      amt_cell(it.amount_display, tone: it.amount_tone, weight: "semibold", size: 7.5pt),
    )).flatten()
  )
]

// E-ZPass Tolls (Matched + UNKNOWN amber badge; always renders exit_lane · exit_plaza)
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
      text(size: 7pt, weight: "bold", fill: slate500)[AGENCY · PLAZA],
      text(size: 7pt, weight: "bold", fill: slate500)[TAG],
      text(size: 7pt, weight: "bold", fill: slate500)[TOLL],
    ),
    ..data.ezpass.map(ez => (
      box(text(size: 7.2pt, fill: slate600)[#ez.date_display]),
      if ez.is_unknown { pill("UNKNOWN", bg: amber100, fg: amber700) } else { text(size: 7.2pt)[#ez.driver_name] },
      text(size: 7.2pt)[#ez.location],
      box(text(size: 7.2pt, fill: slate600)[#ez.tag]),
      amt_cell(ez.amount_display, tone: ez.amount_tone, weight: "semibold", size: 7.3pt),
    )).flatten()
  )
]

// Tickets & Violations (Strictly billed pos_receipt_tickets; displays Fine, Fee, Total)
#if data.tickets.len() > 0 [
  #section_title("Tickets & Violations", right_text: data.tickets_total_display)
  #table(
    columns: (auto, 1fr, auto, 1.2fr, auto, auto, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 3.5pt, y: 3pt),
    align: (left, left, left, left, right, right, right),
    table.header(
      repeat: true,
      text(size: 6.8pt, weight: "bold", fill: slate500)[DATE],
      text(size: 6.8pt, weight: "bold", fill: slate500)[DRIVER],
      text(size: 6.8pt, weight: "bold", fill: slate500)[TICKET \#],
      text(size: 6.8pt, weight: "bold", fill: slate500)[REASON / NOTE],
      box(text(size: 6.8pt, weight: "bold", fill: slate500)[FINE]),
      box(text(size: 6.8pt, weight: "bold", fill: slate500)[FEE]),
      box(text(size: 6.8pt, weight: "bold", fill: slate500)[TOTAL]),
    ),
    ..data.tickets.map(tk => (
      box(text(size: 7.2pt, fill: slate600)[#tk.date_display]),
      if tk.is_unknown { pill("UNKNOWN", bg: amber100, fg: amber700) } else { text(size: 7.2pt)[#tk.driver_name] },
      box(text(size: 7.2pt, weight: "semibold")[#tk.ticket_num]),
      text(size: 7.2pt)[#tk.reason],
      box(text(size: 7.2pt, fill: slate700)[#tk.fine_display]),
      box(text(size: 7.2pt, fill: slate600)[#tk.fee_display]),
      amt_cell(tk.amount_display, tone: tk.amount_tone, weight: "semibold", size: 7.3pt),
    )).flatten()
  )
]

// ============================================================================
// Savings Account Summary (Primary Only — Historically Accurate As Of Statement Date)
// ============================================================================
#if data.savings_summary != none [
  #let sav = data.savings_summary
  #v(8pt)
  #block(
    breakable: false,
    width: 100%,
    fill: slate50,
    stroke: 0.75pt + slate200,
    radius: 6pt,
    inset: 8pt,
    [
      #grid(
        columns: (1fr, auto),
        align: (left + horizon, right + horizon),
        [
          #text(size: 8pt, weight: "bold", fill: slate900, tracking: 0.3pt)[SAVINGS ACCOUNT SUMMARY]
          #if sav.weekly_preset_display != "" [
            #h(6pt)
            #pill("Auto-Save " + sav.weekly_preset_display, bg: emerald100, fg: emerald700)
          ]
        ],
        text(size: 7.2pt, weight: "semibold", fill: slate600)[As of #sav.as_of_date_display]
      )
      #v(5pt)
      #grid(
        columns: (1.3fr, 1fr, 1fr),
        gutter: 8pt,
        [
          #text(size: 6.4pt, weight: "semibold", fill: slate500)[BALANCE AS OF #upper(sav.as_of_date_display)] \
          #box(text(size: 10pt, weight: "bold", fill: tone_color(sav.as_of_balance_tone))[#sav.as_of_balance_display])
          #if sav.has_post_receipt_activity [
            #h(4pt)
            #text(size: 6.5pt, fill: slate500)[(Current: #sav.current_balance_display)]
          ]
        ],
        [
          #text(size: 6.4pt, weight: "semibold", fill: slate500)[PERIOD DEPOSITS] \
          #box(text(size: 9pt, weight: "semibold", fill: emerald700)[#sav.period_deposits_display])
        ],
        [
          #text(size: 6.4pt, weight: "semibold", fill: slate500)[PERIOD WITHDRAWALS] \
          #box(text(size: 9pt, weight: "semibold", fill: slate700)[#sav.period_withdrawals_display])
        ],
      )
      #if sav.recent_entries.len() > 0 [
        #v(5pt)
        #line(length: 100%, stroke: 0.4pt + slate200)
        #v(4pt)
        #table(
          columns: (auto, auto, 1fr, auto, auto),
          stroke: (x: none, y: 0.3pt + slate200),
          inset: (x: 3.5pt, y: 2.5pt),
          align: (left, left, left, right, right),
          table.header(
            repeat: true,
            text(size: 6.5pt, weight: "bold", fill: slate500)[DATE],
            text(size: 6.5pt, weight: "bold", fill: slate500)[TYPE],
            text(size: 6.5pt, weight: "bold", fill: slate500)[REFERENCE],
            text(size: 6.5pt, weight: "bold", fill: slate500)[AMOUNT],
            text(size: 6.5pt, weight: "bold", fill: slate500)[RUNNING BAL],
          ),
          ..sav.recent_entries.map(e => (
            box(text(size: 7.2pt, fill: slate600)[#e.date_display]),
            text(size: 7.2pt, weight: "medium")[#e.type_label],
            text(size: 7.2pt, fill: slate600)[#e.note],
            amt_cell(e.amount_display, tone: e.amount_tone, weight: "semibold", size: 7.2pt),
            box(text(size: 7.2pt, weight: "semibold", fill: slate900)[#e.running_balance_display]),
          )).flatten()
        )
      ]
    ]
  )
]

// ============================================================================
// Active Installment & Loan Balances (INFO ONLY — Separated from Weekly Charges)
// ============================================================================
#if data.active_loans.len() > 0 [
  #v(8pt)
  #block(
    breakable: false,
    width: 100%,
    fill: slate50,
    stroke: 0.65pt + slate200,
    radius: 6pt,
    inset: 8pt,
    [
      #text(size: 7.8pt, weight: "bold", fill: slate700, tracking: 0.3pt)[ACTIVE INSTALLMENT & LOAN BALANCES (INFO ONLY)]
      #v(4pt)
      #table(
        columns: (1.4fr, 1.4fr, auto, auto),
        stroke: (x: none, y: 0.35pt + slate200),
        inset: (x: 4pt, y: 3pt),
        align: (left, left, right, right),
        table.header(
          repeat: true,
          text(size: 6.8pt, weight: "bold", fill: slate500)[ITEM],
          text(size: 6.8pt, weight: "bold", fill: slate500)[NOTE],
          text(size: 6.8pt, weight: "bold", fill: slate500)[WEEKLY SCHEDULE],
          text(size: 6.8pt, weight: "bold", fill: slate500)[REMAINING BALANCE],
        ),
        ..data.active_loans.map(ln => (
          text(size: 7.4pt, weight: "medium", fill: slate700)[#ln.label],
          text(size: 7.4pt, fill: slate600)[#ln.note],
          box(text(size: 7.4pt, fill: slate600)[#ln.weekly_schedule_display]),
          box(text(size: 7.4pt, weight: "semibold", fill: slate900)[#ln.remaining_balance_display]),
        )).flatten()
      )
      #v(3pt)
      #text(size: 6.5pt, style: "italic", fill: slate500)[
        Informational balance snapshot. Weekly installments are only deducted when listed in the weekly charges above.
      ]
    ]
  )
]

// ============================================================================
// Section 1 — Settled Credit Card Payouts (Bank-Statement Split Layout)
// ============================================================================
#let source_color(src) = if src.starts-with("Curb") { emerald700 } else if src == "CC Adj" { amber700 } else if src == "E-Hail" { slate700 } else { slate600 }

#let render_cc_payouts_table(rows, total_display, total_label: "Total Settled CC Payouts") = {
  let n = rows.len()
  if n <= 24 {
    let th(lbl) = box(text(size: 6.5pt, weight: "bold", fill: slate500)[#lbl])
    table(
      columns: (auto, 1fr, auto, auto),
      stroke: (x: none, y: 0.35pt + slate200),
      inset: (x: 4pt, y: 2.8pt),
      align: (left, left, left, right),
      fill: (_, y) => if y > 0 and y <= n and calc.even(y) { slate50 } else { none },
      table.header(
        repeat: true,
        th("DATE / TIME"),
        th("TRIP #"),
        th("SOURCE"),
        th("CC PAYOUT"),
      ),
      ..rows.map(r => (
        box(text(size: 7.2pt, fill: slate600)[#r.date_display]),
        box(text(size: 7.2pt, fill: slate900)[#r.trip_num]),
        box(text(size: 6.9pt, weight: "semibold", fill: source_color(r.source))[#r.source]),
        box(text(size: 7.3pt, weight: "semibold", fill: slate900)[#r.amount_display]),
      )).flatten(),
      table.cell(colspan: 3, fill: slate100)[#text(size: 7.3pt, weight: "bold", fill: slate900)[#total_label (#n)]],
      table.cell(fill: slate100)[#box(text(size: 7.4pt, weight: "bold", fill: slate900)[#total_display])],
    )
  } else {
    // 2-column side-by-side paired grid (chunked in 60-row blocks: 30 left / 30 right)
    // Native Typst table pagination guarantees repeating headers and zero footer collisions.
    let paired = ()
    let chunk_size = 60
    let offset = 0
    while offset < n {
      let end = calc.min(offset + chunk_size, n)
      let chunk = rows.slice(offset, end)
      let cn = chunk.len()
      let half = calc.ceil(cn / 2)
      for i in range(half) {
        let left_item = chunk.at(i)
        let right_item = if i + half < cn { chunk.at(i + half) } else { none }
        paired.push((left_item, right_item))
      }
      offset = end
    }
    let p_len = paired.len()
    let th(lbl) = box(text(size: 5.9pt, weight: "bold", fill: slate500)[#lbl])
    let body_cells = ()
    for idx in range(p_len) {
      let pair = paired.at(idx)
      let l = pair.at(0)
      let r = pair.at(1)
      let row_bg = if calc.odd(idx) { slate50 } else { none }
      body_cells.push(table.cell(fill: row_bg)[#box(text(size: 6.3pt, fill: slate600)[#l.date_display])])
      body_cells.push(table.cell(fill: row_bg)[#box(text(size: 6.4pt, fill: slate900)[#l.trip_num])])
      body_cells.push(table.cell(fill: row_bg)[#box(text(size: 6.1pt, weight: "semibold", fill: source_color(l.source))[#l.source])])
      body_cells.push(table.cell(fill: row_bg)[#box(text(size: 6.5pt, weight: "semibold", fill: slate900)[#l.amount_display])])
      body_cells.push(table.cell(stroke: none, fill: none)[])
      if r != none {
        body_cells.push(table.cell(fill: row_bg)[#box(text(size: 6.3pt, fill: slate600)[#r.date_display])])
        body_cells.push(table.cell(fill: row_bg)[#box(text(size: 6.4pt, fill: slate900)[#r.trip_num])])
        body_cells.push(table.cell(fill: row_bg)[#box(text(size: 6.1pt, weight: "semibold", fill: source_color(r.source))[#r.source])])
        body_cells.push(table.cell(fill: row_bg)[#box(text(size: 6.5pt, weight: "semibold", fill: slate900)[#r.amount_display])])
      } else {
        body_cells.push(table.cell(stroke: none, fill: none)[])
        body_cells.push(table.cell(stroke: none, fill: none)[])
        body_cells.push(table.cell(stroke: none, fill: none)[])
        body_cells.push(table.cell(stroke: none, fill: none)[])
      }
    }
    table(
      columns: (auto, 1fr, auto, auto, 10pt, auto, 1fr, auto, auto),
      stroke: (x, y) => if x == 4 { none } else { (top: none, left: none, right: none, bottom: 0.3pt + slate200) },
      inset: (x: 2.2pt, y: 2.1pt),
      align: (left, left, left, right, center, left, left, left, right),
      table.header(
        repeat: true,
        th("DATE / TIME"),
        th("TRIP #"),
        th("SOURCE"),
        th("CC PAYOUT"),
        table.cell(stroke: none)[],
        th("DATE / TIME"),
        th("TRIP #"),
        th("SOURCE"),
        th("CC PAYOUT"),
      ),
      ..body_cells,
      table.cell(colspan: 8, fill: slate100, stroke: (top: 0.6pt + slate200, bottom: 0.6pt + slate200))[
        #text(size: 7pt, weight: "bold", fill: slate900)[#total_label (#n)]
      ],
      table.cell(fill: slate100, stroke: (top: 0.6pt + slate200, bottom: 0.6pt + slate200))[
        #box(text(size: 7.1pt, weight: "bold", fill: slate900)[#total_display])
      ],
    )
  }
}

#let cc_trips_list = data.at("cc_trips", default: ())
#let cc_trips_groups = data.at("cc_trips_by_driver", default: ())
#section_title(
  "Section 1 · Settled Credit Card Payouts" + if cc_trips_list.len() > 0 { " (" + str(data.bridge.cc_header_count) + ")" } else { "" },
  right_text: "Total: " + data.bridge.cc_earnings_total_display,
)
#if cc_trips_list.len() == 0 [
  #block(
    width: 100%,
    fill: slate50,
    stroke: 0.5pt + slate200,
    radius: 4pt,
    inset: (x: 8pt, y: 5pt),
    text(size: 7.5pt, style: "italic", fill: slate600)[
      No credit card payouts settled on this statement.
    ]
  )
] else if cc_trips_groups.len() >= 2 [
  #for grp in cc_trips_groups [
    #block(
      sticky: true,
      above: 6pt,
      below: 3pt,
      width: 100%,
      fill: slate100,
      radius: 4pt,
      inset: (x: 6pt, y: 3.2pt),
      grid(
        columns: (1fr, auto),
        align: (left + horizon, right + horizon),
        text(size: 7.3pt, weight: "bold", fill: slate900)[
          #upper(grp.driver_name)#if grp.hack_license != "" [ (#grp.hack_license)] · #grp.count_label
        ],
        box(text(size: 7.3pt, weight: "bold", fill: slate900)[Subtotal #grp.subtotal_display])
      )
    )
    #render_cc_payouts_table(grp.trips, grp.subtotal_display, total_label: grp.driver_name + " Subtotal")
  ]
  #v(4pt)
  #block(
    width: 100%,
    fill: slate100,
    stroke: (top: 0.75pt + slate700, bottom: 0.75pt + slate700),
    inset: (x: 6pt, y: 4pt),
    grid(
      columns: (1fr, auto),
      align: (left + horizon, right + horizon),
      text(size: 7.5pt, weight: "bold", fill: slate900)[Medallion Total Settled CC Payouts (#cc_trips_list.len())],
      box(text(size: 7.6pt, weight: "bold", fill: slate900)[#data.bridge.cc_earnings_total_display])
    )
  )
] else [
  #render_cc_payouts_table(cc_trips_list, data.bridge.cc_earnings_total_display, total_label: "Total Settled CC Payouts")
]

// ============================================================================
// Section 2 — Statutory Taxes & Surcharges Summary (NY Tax Law Arts. 28/28-A)
// ============================================================================
#let stx_raw = data.at("statutory_tax_summary", default: none)
#if stx_raw != none and stx_raw.at("has_activity", default: false) [
  #let stx = stx_raw
  #section_title(
    "Section 2 · Statutory Taxes & Surcharges Summary",
    right_text: "Total: " + stx.total_display,
  )
  #let th(lbl) = box(text(size: 6.6pt, weight: "bold", fill: slate500)[#lbl])
  #table(
    columns: (1fr, auto, auto),
    stroke: (x: none, y: 0.4pt + slate200),
    inset: (x: 5pt, y: 3.4pt),
    align: (left, right, right),
    table.header(
      repeat: true,
      th("STATUTORY TAX / SURCHARGE (NY TAX LAW ARTS. 28/28-A)"),
      th("NET TRIPS"),
      th("AMOUNT"),
    ),
    ..stx.rows.map(r => (
      text(
        size: 7.5pt,
        weight: if r.is_adjustment { "medium" } else { "medium" },
        style: if r.is_adjustment { "italic" } else { "normal" },
        fill: if r.is_adjustment { amber700 } else { slate900 },
      )[#r.label],
      box(text(size: 7.4pt, fill: slate600)[#r.net_trips_display]),
      box(text(size: 7.5pt, weight: "semibold", fill: if r.is_adjustment { amber700 } else { slate900 })[#r.amount_display]),
    )).flatten(),
    table.cell(colspan: 2, fill: slate100)[
      #text(size: 7.5pt, weight: "bold", fill: slate900)[Total Statutory Taxes & Surcharges]
    ],
    table.cell(fill: slate100)[
      #box(text(size: 7.6pt, weight: "bold", fill: slate900)[#stx.total_display])
    ],
  )
  #v(3pt)
  #block(
    width: 100%,
    fill: slate50,
    stroke: 0.45pt + slate200,
    radius: 4pt,
    inset: (x: 7pt, y: 4.5pt),
    [
      #if stx.activity_note != "" [
        #text(size: 6.7pt, weight: "medium", fill: slate700)[#stx.activity_note] \
      ]
      #text(size: 6.4pt, style: "italic", fill: slate500)[#stx.timing_note]
    ]
  )
]
