# Reading and checking lab data

## Warehouse results

`warehouse_query(sql, max_rows=100, max_cell=300)` returns tab-separated ClickHouse
rows. `max_cell` accepts integers from 1 to 8192 Unicode characters; an ellipsis
marks each cut cell. Zero and false are values, not empty cells. The 30,000-character
response cap includes the header and notices. Row truncation leaves whole rows, and
the cell notice counts only cells actually shown. An over-budget header omits the
rows and keeps only complete column names that fit. For more data, narrow the
query, aggregate, or use an explicit `ORDER BY` and `LIMIT`/`OFFSET` in SQL.
