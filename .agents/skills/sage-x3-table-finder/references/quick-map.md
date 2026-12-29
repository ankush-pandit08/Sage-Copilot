# Quick map: core Sage X3 tables by business area

Verified against the X3 help file (every table below exists there). Use it to orient,
then confirm details with `python scripts/x3_lookup.py table <NAME>`.
Format: TABLE [abbrev] description - primary key.

## Business partners, products, sites
- BPARTNER [BPR] Business Partner - BPRNUM (parent of customer/supplier roles)
- BPCUSTOMER [BPC] Customers - BPCNUM; BPSUPPLIER [BPS] Suppliers - BPSNUM
- BPADDRESS [BPA] Addresses - BPATYP+BPANUM+BPAADD; BPDLVCUST [BPD] Ship-to customer - BPCNUM+BPAADD
- CONTACT [CNT] Contacts; BPCARRIER [BPT] Carriers; SALESREP [REP] Sales rep
- ITMMASTER [ITM] Products - ITMREF; ITMSALES [ITS] Products-sales; ITMFACILIT [ITF] Products-sites (ITMREF+STOFCY)
- ITMBPC [ITU] Customer product; ITMBPS [ITP] Supplier product; ITMCOST [ITC] Product costs; ITMCATEG [ITG] Product category
- BOM [BOH] BOM header; BOMD [BOD] BOM detail
- FACILITY [FCY] Sites; COMPANY [CPY] Company; WAREHOUSE [WRH]
- Lookups: TABUNIT (units), TABCUR (currencies), TABCOUNTRY, TABVAT (tax codes), TABVAC (tax determination), TABPAYTERM (payment terms), TABMODELIV (shipment methods), ATABDIV (miscellaneous numbered tables: see `sql "select * from misc_tables"`)

## Sales (header / detail pattern)
- Quotes: SQUOTE [SQH] header, SQUOTED [SQD] detail
- Orders: SORDER [SOH] header (SOHNUM); SORDERP [SOP] price lines; SORDERQ [SOQ] quantity lines (shipment schedule); SORDERC [SOC] early/late; history copies VSORDER, VSORDERP, VSORDERQ, VSORDERC
- Deliveries: SDELIVERY [SDH] header; SDELIVERYD [SDD] detail
- Returns: SRETURN [SRH], SRETURND [SRD]
- Invoices: SINVOICE [SIH] (key NUM), SINVOICED [SID] detail, SINVOICEP [SIP] prepayments, SINVOICEV [SIV] costing; SFOOTINV [SFI] invoicing elements; SVCRFOOT footer elements
- Prices: SPRICLIST [SPL] customer prices; SPRICLINK [SPK] price search

## Purchasing
- Requests: PREQUIS [PSH], PREQUISD [PSD]
- Orders: PORDER [POH] header (POHNUM); PORDERP [POP] price; PORDERQ [POQ] quantities; PORDERC [POC] cumulative
- Receipts: PRECEIPT [PTH], PRECEIPTD [PTD]
- Invoices: PINVOICE [PIH], PINVOICED [PID], PINVOICEV [PIV]; PFOOTINV [PFI]

## Inventory
- STOCK [STO] Inventory (STOFCY+STOCOU) - on-hand by site/stock record
- STOJOU [STJ] Stock journal (movements); STOJOUVAL [SJV] movement values; SMVTD [SMD] movement detail
- STOLOT [STL] Lot numbers; STOLOC [STC] Locations; STOALL [STA] Allocations
- CUNSESSION [CUN] Stock count session

## Manufacturing
- MFGHEAD [MFG] work order header; MFGITM [MFI] products; MFGMAT [MFM] materials; MFGOPE [MFO] operations
- MFGMATTRK [MKM] material tracking; ROUTING [ROH] routing header; WORKSTATIO [MWS] work centers

## Accounting / AR-AP
- GACCENTRY [HAE] entries (TYP+NUM); GACCENTRYD [DAE] entry lines; GACCENTRYA [DAA] analytic lines
- GACCOUNT [GAC] accounts (COA+ACC); GACCCODE [CAC] accounting codes; GACCDUDATE [DUD] open items
- BPCINVLIG [SIL] customer invoice lines; BPSINVLIG [PIL] supplier invoice lines
- PAYMENTH [PYH] payment header; PAYMENTD [PYD] payment lines

## Service / system
- CONTSERV [CON] service contracts; INTERVEN [ITN] service response; SERREQUEST [SRE] service requests
- AUTILIS [AUS] users; ATEXTRA [AXX] texts to translate
