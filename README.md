# Database-Visualizer
Help to visualize the database relationship from coding or words.

## SQL parser (step 1)

`sql_parser.py` scans any code or text file, finds the SQL in it, and lists the
tables, their columns, and the relationships between them.

It reads:
- `.sql` / `.txt` files, and SQL inside string literals in code (Python, Java,
  C#, PHP, JavaScript, ...), including queries split over concatenated strings.
- `CREATE TABLE` / `ALTER TABLE` foreign keys, `JOIN ... ON`, `JOIN ... USING`,
  and implicit joins in `WHERE` (`FROM a, b WHERE a.x = b.y`).
- Table aliases, `[dbo].[Table]` style names, and CTEs (skipped, not real tables).

Standard library only, no installs needed.

```
python sql_parser.py yourfile.py              # readable report
python sql_parser.py yourfile.py --json       # JSON for the diagram step
python sql_parser.py a.py b.sql -o out.txt    # several files, saved to a file
```

See `examples/` for a sample input and its output.
