from dwg_sheets.sheets import Rect, Sheet, duplicates, find_sheets, labels, rectangles, safe_filename


def pline(points, closed=True, bulge=0.0):
    return {
        "type": "Polyline",
        "geometry": {
            "closed": closed,
            "vertices": [{"p": {"x": x, "y": y}, "bulge": bulge} for x, y in points],
        },
    }


def box(x0, y0, x1, y1, **kw):
    return pline([(x0, y0), (x1, y0), (x1, y1), (x0, y1)], **kw)


def text(s, x, y):
    return {"text": s, "at": [x, y]}


def test_rectangles_keeps_only_closed_axis_aligned_boxes():
    entities = [
        box(0, 0, 10, 5),
        box(0, 0, 10, 5, closed=False),  # open
        box(0, 0, 10, 5, bulge=0.5),  # arcs
        pline([(0, 0), (10, 1), (10, 5), (0, 5)]),  # skewed
        pline([(0, 0), (10, 0), (10, 5), (0, 5), (0, 0)], closed=False),  # closed by repeating the first point
        pline([(0, 0), (10, 0), (5, 5)]),  # triangle
    ]
    assert rectangles(entities) == [Rect(0, 0, 10, 5), Rect(0, 0, 10, 5)]


def test_find_sheets_matches_frame_and_nearest_scale():
    rects = [
        Rect(0, 0, 42, 29.7),  # outer frame of A13
        Rect(2, 1, 41, 28.7),  # inner frame of A13
        Rect(30, 1, 41, 6),  # title block box of A13
        Rect(50, 0, 176, 59.4),  # frame of A16
        Rect(-10, -10, 200, 100),  # border around everything: holds two title blocks
    ]
    texts = [
        text("PL. NR.\nA13", 40, 2),
        text("SCARA:\n\n1:100", 38, 3),
        text("detail 1:20", 5, 25),  # another scale inside A13, farther from its title block
        text("PL. NR.\nA16", 170, 2),
        text("SCARA 1:200", 168, 3),
        text("unrelated", 100, 50),
    ]
    sheets, skipped = find_sheets(rects, texts)
    assert skipped == []
    assert sheets == [
        Sheet("A13", Rect(0, 0, 42, 29.7), 100.0, double=True),  # outer + inner frame
        Sheet("A16", Rect(50, 0, 176, 59.4), 200.0),  # single frame
    ]


def test_find_sheets_reports_missing_frame_and_scale():
    rects = [Rect(0, 0, 10, 10)]
    texts = [text("PL. NR. A01", 5, 5), text("PL. NR. A02", 50, 50)]
    sheets, skipped = find_sheets(rects, texts)
    assert sheets == []
    assert [(s.name, s.reason) for s in skipped] == [
        ("A01", "no 1:N scale inside its frame"),
        ("A02", "no frame around its title block"),
    ]


def test_sheets_sorted_naturally():
    rects = [Rect(i * 10, 0, i * 10 + 9, 9) for i in range(3)]
    texts = []
    for i, name in enumerate(["A10", "A2", "A1"]):
        texts += [text(f"PL. NR. {name}", i * 10 + 5, 5), text("1:100", i * 10 + 4, 4)]
    sheets, _ = find_sheets(rects, texts)
    assert [s.name for s in sheets] == ["A1", "A2", "A10"]


def test_custom_title_pattern():
    rects = [Rect(0, 0, 10, 10)]
    texts = [text("Sheet no: S-01", 5, 5), text("Scale 1:50", 4, 4)]
    sheets, _ = find_sheets(rects, texts, title_pattern=r"Sheet no:\s*(\S+)")
    assert [(s.name, s.scale) for s in sheets] == [("S-01", 50.0)]


def test_double_frame_is_the_page_and_its_outer_line_is_hidden():
    rects = [
        Rect(0, 0, 270, 118.8, "OUT"),  # outer trimming line
        Rect(0, 0, 270, 118.8, "OUT2"),  # the same line drawn twice
        Rect(4, 2, 268, 116.8, "IN"),  # drawn border
    ]
    texts = [text("PL. NR. A07", 260, 5), text("1:200", 250, 5)]
    (sheet,), _ = find_sheets(rects, texts)
    assert sheet.double
    assert sheet.outer_handles == ("OUT", "OUT2")
    plot = sheet.plot(unit_mm=1000)
    assert plot.window == Rect(0, 0, 270, 118.8)
    assert plot.page_mm == (1350.0, 594.0)
    assert plot.hide == ("OUT", "OUT2")


def test_single_frame_gets_margins_and_nothing_hidden():
    rects = [Rect(0, 0, 63, 29.7, "F")]
    texts = [text("PL. NR. A14", 60, 2), text("1:100", 58, 2)]
    (sheet,), _ = find_sheets(rects, texts)
    assert not sheet.double
    plot = sheet.plot(unit_mm=1000)  # 1:100 in metres: 1 unit = 10 mm, so 20 mm = 2 units
    assert plot.window == Rect(-2, -1, 64, 30.7)
    assert plot.page_mm == (660.0, 317.0)
    assert plot.hide == ()
    assert sheet.plot(unit_mm=1000, margins_mm=(0, 0, 0, 0)).page_mm == (630.0, 297.0)


def test_a_box_far_inside_the_frame_is_not_a_second_border():
    rects = [Rect(0, 0, 42, 29.7, "F"), Rect(30, 1, 41, 6, "TITLE")]  # title block box, not a border
    texts = [text("PL. NR. A13", 40, 2), text("1:100", 38, 3)]
    (sheet,), _ = find_sheets(rects, texts)
    assert not sheet.double


def test_page_size_in_millimetre_drawings():
    sheet = Sheet("x", Rect(0, 0, 4200, 2970), 10, double=True)
    assert sheet.plot(unit_mm=1).page_mm == (420.0, 297.0)


def test_safe_filename():
    assert safe_filename("A07") == "A07"
    assert safe_filename("A/7: plan") == "A_7_plan"
    assert safe_filename("...") == "sheet"


def test_sheets_sharing_a_number_get_labels_in_reading_order():
    # Three title blocks say A15 (copied without renumbering), placed out of order on the drawing.
    rects = [Rect(x, 0, x + 9, 9) for x in (0, 20, 40, 60)]
    texts = []
    for x, name in ((40, "A15"), (0, "A15"), (20, "A04"), (60, "A15")):
        texts += [text(f"PL. NR. {name}", x + 5, 5), text("1:100", x + 4, 4)]
    sheets, _ = find_sheets(rects, texts)
    assert [(s.name, s.frame.x0) for s in sheets] == [("A04", 20), ("A15", 0), ("A15", 40), ("A15", 60)]
    assert labels(sheets) == ["A04", "A15-1", "A15-2", "A15-3"]
    assert duplicates(sheets) == {"A15": 3}
    assert labels(sheets[:2]) == ["A04", "A15"]  # a number used once keeps its plain name


def test_custom_scale_pattern():
    rects = [Rect(0, 0, 42, 29.7)]
    texts = [text("PL. NR. A01", 40, 2), text("M 1/50", 39, 1), text("1:200 detail", 10, 10)]
    (sheet,), _ = find_sheets(rects, texts, scale_pattern=r"M\s*1\s*/\s*(\d+)")
    assert sheet.scale == 50


def test_a_scale_pattern_that_matches_no_number_is_ignored():
    rects = [Rect(0, 0, 42, 29.7)]
    texts = [text("PL. NR. A01", 40, 2), text("Scale: NTS", 39, 1)]
    sheets, skipped = find_sheets(rects, texts, scale_pattern=r"Scale:\s*(\S+)")
    assert not sheets and skipped[0].code == "no_scale"


def test_a_scale_beside_the_frame_is_used_when_none_is_inside():
    rects = [Rect(0, 0, 42, 29.7), Rect(44, 0, 86, 29.7), Rect(100, 0, 142, 29.7)]
    texts = [
        text("PL. NR. A01", 40, 2),
        text("A1 1:50", 38, -0.5),  # under A01
        text("PL. NR. A02", 84, 2),
        text("A1 1:25", 43.6, -0.5),  # between the frames, nearer A02
        text("PL. NR. A03", 140, 2),
        text("1:200", 120, -20),  # too far from A03 to be its label
    ]
    sheets, skipped = find_sheets(rects, texts)
    assert [(s.name, s.scale) for s in sheets] == [("A01", 50.0), ("A02", 25.0)]
    assert [(s.name, s.code) for s in skipped] == [("A03", "no_scale")]


def test_a_scale_inside_the_frame_wins_over_one_beside_it():
    rects = [Rect(0, 0, 42, 29.7)]
    texts = [text("PL. NR. A01", 40, 2), text("1:100", 39, 1), text("1:50", 38, -0.5)]
    (sheet,), _ = find_sheets(rects, texts)
    assert sheet.scale == 100


def test_a_scale_that_gives_a_paper_size_wins_once_units_are_known():
    rects = [Rect(0, 0, 42, 14.85)]  # 840 x 297 mm at 1:50 in metres
    texts = [text("PL. NR. A01", 40, 2), text("Sc.1:10", 39, 3), text("A3+ 1:50", 38, -0.5)]
    (nearest,), _ = find_sheets(rects, texts)
    assert nearest.scale == 10  # units unknown: the nearest one, as before
    (sheet,), _ = find_sheets(rects, texts, unit_mm=1000.0)
    assert sheet.scale == 50
    # No scale gives a paper size: the nearest one stays.
    (sheet,), _ = find_sheets(
        rects, [text("PL. NR. A01", 40, 2), text("1:5", 39, 3), text("1:2", 30, 3)], unit_mm=1000.0
    )
    assert sheet.scale == 5


def test_a_label_shared_by_every_sheet_names_them_by_the_text_beside_it():
    def labelled(s, x, y):
        return {"text": s, "at": [x, y], "height": 0.1}

    rects = [Rect(0, 0, 42, 29.7), Rect(50, 0, 92, 29.7), Rect(100, 0, 142, 29.7)]
    texts = [
        labelled("Drawing title", 38, 2),
        text("Foundation\nplan", 38.2, 1.78),  # right below the label
        text("Designer", 38, 1.5),  # the next label: too far below
        text("35", 37.5, 2),  # a dimension left of the label
        text("1:50", 40, 1),
        labelled("Drawing title", 88, 2),
        text("Stair details", 89, 2),  # on the label's line, right of it
        text("1:20", 90, 1),
        labelled("Drawing title", 138, 2),  # nothing beside it: the label stays
        text("1:10", 140, 1),
    ]
    sheets, _ = find_sheets(rects, texts, title_pattern=r"^(Drawing title)$")
    assert [s.name for s in sheets] == ["Drawing title", "Foundation plan", "Stair details"]
    # One sheet alone, or titles that differ, are names already.
    (one,), _ = find_sheets(rects[:1], texts[:5], title_pattern=r"^(Drawing title)$")
    assert one.name == "Drawing title"
