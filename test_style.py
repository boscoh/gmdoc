from gmdoc import doc_style_requests


def para(start, end, named="NORMAL_TEXT", bullet=False):
    p = {"paragraphStyle": {"namedStyleType": named}}
    if bullet:
        p["bullet"] = {}
    return {"startIndex": start, "endIndex": end, "paragraph": p}


def table(start, rows, cols):
    i = start + 1
    trs = []
    for _ in range(rows):
        cells = []
        for _ in range(cols):
            cells.append({"content": [para(i + 1, i + 4)]})
            i += 4
        trs.append({"tableCells": cells})
    return {
        "startIndex": start, "endIndex": i + 1,
        "table": {"rows": rows, "columns": cols, "tableRows": trs},
    }


def doc(*content):
    return {"body": {"content": list(content)}}


def sample():
    t1 = table(30, 3, 2)
    t2 = table(t1["endIndex"], 2, 2)
    last = t2["endIndex"]
    return doc(
        para(1, 5, "HEADING_1"), para(5, 9, "HEADING_2"), para(9, 13, "HEADING_3"),
        para(13, 20, bullet=True), para(20, 30), t1, t2, para(last, last + 5),
    )


def kinds(reqs):
    return [next(iter(r)) for r in reqs]


def test_counts_and_values():
    reqs = doc_style_requests(sample())
    k = kinds(reqs)
    assert k.count("updateTableCellStyle") == 5  # 3 + 2 rows
    assert k.count("updateTextStyle") == 4  # 2 header cells per table
    first = reqs[0]["updateParagraphStyle"]
    assert first["paragraphStyle"]["lineSpacing"] == 150
    cell = next(r for r in reqs if "updateTableCellStyle" in r)["updateTableCellStyle"]
    st = cell["tableCellStyle"]
    assert st["paddingTop"]["magnitude"] == 4.5
    assert st["borderBottom"]["width"]["magnitude"] == 0.75
    assert st["borderLeft"]["width"]["magnitude"] == 0.75
    assert st["contentAlignment"] == "TOP"
    assert "red" in st["backgroundColor"]["color"]["rgbColor"]
    assert st["backgroundColor"]["color"]["rgbColor"]["red"] == 1.0  # header is white


def test_no_tables():
    k = kinds(doc_style_requests(sample(), tables=False))
    assert "updateTableCellStyle" not in k and "updateTextStyle" not in k


def test_no_spacing():
    k = kinds(doc_style_requests(sample(), spacing=False))
    assert "updateParagraphStyle" not in k and "updateTableCellStyle" in k


def test_no_tables_in_doc():
    d = doc(para(1, 5, "HEADING_1"), para(5, 12))
    assert "updateTableCellStyle" not in kinds(doc_style_requests(d))


def test_empty_doc():
    assert doc_style_requests(doc(para(1, 2))) == []
