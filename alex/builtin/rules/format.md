# Table Format

- When outputting tables, always use a **fully bordered** style: a closed outer border, separators between every row and column, and a divider between the header and data rows.
- For plain-text / terminal replies, always output a **standard Markdown pipe table** (header row + `---` separator row). Let the renderer add the borders; do not hand-draw `┌ ┬ ┐` box tables or use space-aligned pseudo-tables.
- When generating HTML / Word / Excel / PDF, explicitly set table borders (`border: 1px solid #999` or an equivalent table-border style); do not use a borderless minimal style.
- For alignment, pad spaces using the rule that a CJK character counts as 2 columns, so vertical bars line up.
