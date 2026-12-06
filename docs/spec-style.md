# Spec: `gmdoc style`

## Summary

Add a `gmdoc style` command. It applies clean table and spacing styles to a doc. It uses the Docs API `batchUpdate` call. gmdoc already has this call (`Drive.batch`).

Google Docs gives imported markdown a plain look. Tables have black borders and no row shading. Paragraphs have tight spacing. The command fixes this in one step. A prototype script proved the approach. It ran 57 requests in one batch on a real doc.

## Goals

- Make tables and spacing readable with one command.
- Run on any linked `.md` file, a doc id, or a doc URL.
- Run again without harm (idempotent).
- Offer the same styling on `new` and `push` through a flag.

## Non-goals

- Fonts, colors, and themes. Add them later.
- Images, page size, margins.
- Styles that the user sets by hand. The command must not change them unless the user asks.

## Before you start

The local repo is behind `origin/main`. Run `git pull` first. Version 0.3.0 adds a `pageless` command. Put `style` next to it.

## Usage

```sh
gmdoc style notes.md                 # style a linked file's doc
gmdoc style <doc-url|id>             # style any doc
gmdoc style notes.md --no-tables     # spacing only
gmdoc style notes.md --no-spacing    # tables only
gmdoc new draft.md --no-style        # create, skip styling
gmdoc push notes.md --no-style       # push, skip styling
```

## Behavior

Read the doc with `Drive.document`. Build a list of requests. Send them with `Drive.batch`. Do not change indexes. Style requests never move text.

### Spacing (default on)

| Target                   | Setting                                                 |
| ------------------------ | ------------------------------------------------------- |
| Body paragraphs          | Line spacing 150%, space below 12 pt                    |
| Headings 1 to 6          | Line spacing 125%, space above 18 pt, space below 12 pt |
| Headings 1 and 2         | Add a 0.75 pt bottom rule (`#d1d9e0`)                   |
| List items               | Space below 3 pt; last item of a list 12 pt             |
| Paragraphs inside tables | Line spacing 150%, space below 0 pt                     |

Apply the body setting to the whole body first. Then apply the heading, list, and table settings. The later request wins.

### Tables (default on)

The default table style matches GitHub's markdown CSS (`github-markdown-css`, light theme). GitHub sizes are in px. Docs uses pt (1 px = 0.75 pt).

For each table:

- Cell padding: 4.5 pt top and bottom, 9.75 pt left and right (6 px, 13 px).
- Borders: 0.75 pt solid line (`#d1d9e0`) on all four sides of every cell.
- Header row: bold text and a white background. No header color.
- Body rows: white background. Every second body row (2nd, 4th, ...) is light grey (`#f6f8fa`).
- Vertical alignment: top.

### Options

| Option                     | Default                   | Meaning        |
| -------------------------- | ------------------------- | -------------- |
| `--tables / --no-tables`   | on                        | Style tables   |
| `--spacing / --no-spacing` | on                        | Style spacing  |
| `--account -a`             | file account, else active | Google account |

## Design

- **Where:** Add a `style_requests(doc: dict) -> list[dict]` function. It is pure. It takes the doc JSON and returns requests. This makes it easy to test.
- **Command:** Add `style` with `@app.command`. Use the `connect`, `doc_id_from`, and `Account` helpers, as `pageless` does.
- **Scope:** The command does not need markdown. It must not rewrite the local file. It must not change the `gmdoc_hash` front matter. Style changes do not change the markdown export. Check this in a test.
- **Large docs:** Send the requests in batches of 500 or fewer.
- **Scope of auth:** The existing `drive` scope covers `batchUpdate`. No new login is needed.

## Interaction with `push`

The README says `push` edits in place. It keeps formatting on parts that the user did not change. So styles stay after a normal push. Two cases lose the styles:

- A push that adds, removes, or reshapes a table.
- A push that replaces the whole body (`--replace`).

In these cases, gmdoc should print a hint: "Run `gmdoc style` to restyle". Styling runs after the push by default. `--no-style` skips it, and then the hint shows.

## Edge cases

- A doc with no tables: skip the table requests.
- An empty doc: do nothing and print a message.
- A table inside a list or a nested table: style the top-level tables only. Style nested tables if the API gives their location. Otherwise skip them.
- A doc the user cannot edit: show the API error with a hint.
- Run twice: the second run sends the same values. The doc does not change.

## Tasks

| Task                                  | Output                                      | Depends on |
| ------------------------------------- | ------------------------------------------- | ---------- |
| 1. Pull `origin/main`                 | Local repo has `pageless`                   | none       |
| 2. Add `style_requests`               | Pure function, tested with a saved doc JSON | 1          |
| 3. Add the `style` command            | CLI works on a file, id, and URL            | 2          |
| 4. Add `--no-style` to `new`, `push`  | Styling runs by default; flag skips it      | 3          |
| 5. Add the push hint                  | Message after table changes or `--replace`  | 3          |
| 6. Update README and bump the version | Docs and 0.4.0                              | 3, 4, 5    |

## Tests

- **Unit:** Give `style_requests` a doc JSON with two tables, three headings, and a list. Check the request count and the key values.
- **Unit:** Check `--no-tables` and `--no-spacing` remove the right requests.
- **Unit:** A doc with no tables gives no table requests.
- **Manual:** Create a doc with `new`. Run `style`. Check that `gmdoc status` shows "in sync".
- **Manual:** Run `style` twice. Check that the doc does not change.
- **Manual:** Edit a paragraph. Run `push`. Check that the styles stay.

## Open questions

- Should the style values be configurable? Options: a `--theme` flag or a config file. Start with fixed values.
- Should the header row repeat on each page? The API supports `pinnedHeaderRowsCount`. Pageless docs do not need it.
- Decided: `new` and `push` style by default. Use `--no-style` to skip.
