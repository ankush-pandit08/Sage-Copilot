---
name: sage-x3-table-finder
description: Find which Sage X3 database tables, fields, keys and joins answer a business or reporting question, using the full X3 help dictionary (1,193 tables, 30,000 fields, 6,400 documented links, 1,600 functions/screens). Use this skill whenever the user asks which table holds something in Sage X3, how to join two X3 tables, what a field/abbreviation/menu code means, which screen or function writes to which tables, or wants SQL/report/ETL/BI queries built on X3 data (sales orders, invoices, purchasing, stock, customers, suppliers, products, accounting entries, manufacturing, fixed assets, tax). Trigger even if they only mention X3 table names like SORDER, SINVOICE, STOCK, ITMMASTER, BPCUSTOMER, GACCENTRY, or three-letter abbreviations such as SOH, SIH, BPC, or ask "where is X stored in X3" without saying "table".
---

# Sage X3 table finder

Answers "which tables do I need for this question?" from the complete Sage X3 help
dictionary, so you do not guess table or column names. The knowledge lives in two SQLite
databases queried through one script. Never invent X3 table or field names: look them up.

## Quick start

All commands: `python scripts/x3_lookup.py <command>` (run from this skill's folder or give the full path).

| Need | Command |
|---|---|
| Rank candidate tables for a plain-language question | `find "sales order customer" [--module Sales] [--limit 15]` |
| Everything about one table (keys, fields, joins, screens) | `table SORDER` (name or abbreviation, e.g. `table SOH`) |
| Only the fields, optionally filtered | `fields SORDERQ --grep price` |
| Which tables contain a field + its help text | `field BPCNUM` |
| Screens/functions (GESxxx...) and the tables they manage | `func "customer"` or `func GESBPC` |
| How two tables connect | `join SORDERQ BPCUSTOMER` |
| List a module's tables | `module Sales` (no argument lists modules) |
| Decode a menu-typed field (status, type...) | `menu 412` or `menu "exchange rate"` |
| Data type to linked table | `type BPC` |
| V5.3 / V145 vs V6.5 differences | `diff SORDER` |
| Full text search of all 22,000 help pages | `text "tax determination" [--section FCT]` |
| Custom read-only query | `sql "SELECT ... FROM tables ..."` |

## Workflow for a "which tables?" question

1. **Translate the question into business objects**, not column names: "open sales orders
   by customer with product" -> sales order, customer, product.
2. **`find`** with 2-5 meaningful words. Read the "why" line: matches on the table title are
   stronger than matches on field names. Try synonyms if results look off (purchase/supplier,
   invoice/bill, stock/inventory/lot, delivery/shipment).
3. **Open the best candidate with `table`.** In the output:
   - KEYS: the primary key is usually `<ABBREV>0`; its segments are the join columns.
   - JOINS OUT: documented links to lookup/parent tables (customer, product, site...).
   - CHILD / PARENT TABLES: header/detail family inferred from the key convention
     (SORDER -> SORDERP price lines, SORDERQ quantity lines, SORDERC early/late).
   - CO-MANAGED WITH: tables the same screens maintain together, a good signal of a data family.
4. **Check the family.** Most transactions are split: header + several detail tables. Report
   all the ones needed for the question (e.g. amounts are in the price table, shipped
   quantities in the quantity table), not just the header.
5. **Confirm joins with `join A B`** and read the `[documented link]` / `[inferred ...]` tag
   on each hop. Prefer documented links. For document-number joins (fields of type `VCR`)
   say that the dictionary does not document them and point to the function page
   (`func <CODE>`, `text`).
6. **Decode coded fields** (status, type, category) with `menu <N>` using the number in the
   `menu` column of `table`/`fields`; present the code -> label list in the answer.
7. **Answer** with: the tables (name, abbreviation, why), the join columns, the key fields,
   caveats (history tables `V*`, version differences, tables with no detail page), and
   optionally a SQL sketch. Column names in the database equal the field codes.

## Reading the output correctly

- `[SOH]` in a link expression is a table abbreviation. `[BPC]BPC0=[SOQ]BPCORD` reads
  "SOQ.BPCORD joins BPC via key BPC0" (BPC0's segments are shown by `table BPCUSTOMER`).
- Link expressions like `[ADI]CODE=201;CCLREN` refer to the shared miscellaneous-table
  ATABDIV with sub-table number 201 (`sql "select * from misc_tables where no='201'"`).
- `dim` = array size of the field; `type` = data-type code (see `type`), `M` = local menu.
- Confidence tags on inferred links: `high` (key prefix and table-name prefix) or `medium`
  (key prefix only). `low` ones are hidden because generic keys such as `NUM` match too much;
  show them with `table <NAME> --all-inferred` only if the user asks.
- Join paths that need shared lookup tables (units, sites, currencies) are flagged weak.
  Do not present those as business relationships.

## Choosing the right tables, by area (details in references/quick-map.md)

Sales SORDER*/SDELIVERY*/SINVOICE*/SRETURN* · Purchasing PORDER*/PRECEIPT*/PINVOICE* ·
Stock STOCK, STOJOU, STOLOT, STOLOC · Products ITMMASTER (+ITMSALES, ITMFACILIT) ·
Partners BPARTNER, BPCUSTOMER, BPSUPPLIER, BPADDRESS · Accounting GACCENTRY(D/A), GACCOUNT,
GACCDUDATE · Manufacturing MFG* · Open `references/quick-map.md` for the verified list with
keys, and `references/x3-conventions.md` when you need to explain naming or join logic.

## Other bundled files

- `references/table-catalog.tsv`: every table (name, abbrev, module, description, primary key,
  field count); `grep -i` it when you need a fast scan.
- `references/quick-map.md`, `references/x3-conventions.md`, `references/coverage.md`
  (which pages were read and how many rows extracted).
- `data/x3_core.db` (structured data + FTS), `data/x3_fulltext.db` (text of all pages
  except field helps, which are in the core DB).
- `scripts/build_index.py`: rebuilds both databases from an extracted help file
  (`7z x X3_help.chm -oextracted`, then `python scripts/build_index.py extracted data`).

## Honest limits

- The source is the X3 help (V5.3 / V145 / V6.5 documentation), not a live database: it has no
  row data, SQL column types or custom tables or fields added in the user's own folder.
- Folder-specific customisations may add fields/tables the help does not list.
  Say so when the answer is for a customised install.
- Inferred header/detail joins follow a strong naming/key convention but are inferences;
  label them as such.
