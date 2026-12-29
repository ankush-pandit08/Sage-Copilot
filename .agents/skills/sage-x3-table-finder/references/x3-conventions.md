# Sage X3 data-model conventions (as observed in the help file)

These explain *why* the finder infers joins the way it does. They are patterns seen across
the 1,193 documented tables, not guarantees; always confirm with `table <NAME>`.

1. **Every table has a 3-character abbreviation** (SORDER = SOH). Link expressions use it:
   `[BPC]BPC0=[SOQ]BPCORD` means "SOQ.BPCORD joins table BPC through key BPC0".
2. **Key names are `<ABBREV><digit>`**; `…0` is normally the unique primary key. Segments are
   joined with `+` (e.g. `SOHNUM+SOPLIN+SOQSEQ`).
3. **Header/detail families share a key prefix.** A child's primary key starts with the
   parent's primary key (SORDER `SOHNUM` -> SORDERQ `SOHNUM+SOPLIN+SOQSEQ`). The help file
   does not print these as links, so `build_index.py` infers them (`inferred_links`, confidence
   high = key prefix + name prefix; medium = key prefix only).
4. **Name suffix/prefix patterns** (SOH family): `P` price, `Q` quantity, `C` cumul/early-late,
   `D` detail, `V` costing; prefix `V` on SORDER* = history copies; prefix `U` seen on PORDER*.
5. **Typed fields point to parents.** A field's *Type* is often another table's data-type code
   (BPC = customer number, ITM = product reference). Link expression column documents the join.
   Use `type <CODE>` to see the table a data type links to.
6. **Document-number fields typed `VCR`** (e.g. SOHNUM inside child tables) are not documented
   as links; they carry a document number. Use inferred links or the function's *Tables used*.
7. **Menu-typed fields (`M`)** hold a number whose labels are in *local menus*: `menu <N>`.
8. **ATABDIV** is a shared table of small numbered lookup tables (miscellaneous tables):
   links look like `[ADI]CODE=201;CCLREN` where 201 is the sub-table number.
9. **Modules in the dictionary**: Supervisor, Development, Help-Desk, CRM activities, Fixed Assets,
   Accounting, A/P-A/R Accounting, Sales, Purchasing, Inventory, Manufacturing, Common Data.
   Module is the *dictionary* module, not always the business area: SINVOICE and PINVOICE sit in Common Data.
10. **Version flags**: `V145`/`V5.3` = "Modification" means the table differs from V6.5
    documentation; read it with `diff <TABLE>`.

## Limits of this help file
- It documents the dictionary (tables, keys, fields, links) and functions/screens, not row-level
  data or SQL column types. Column names in the database equal the *Field* codes.
- 74 tables appear in the master dictionary list without a detail page; they are stored as
  stubs (`NO DETAIL PAGE`).
- Join paths between distant tables are hints. Business joins through document numbers
  (VCRNUM/VCRTYP) are not in the dictionary: confirm with the relevant function's page.
