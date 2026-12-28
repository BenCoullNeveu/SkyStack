from PIL import Image

from skystack.filters import band, canonical, sort_filters
from skystack.target_summary import preview_sheet


def test_broadband_lrgb_then_narrowband_hso():
    assert sort_filters(["O", "B", "Ha", "R", "SII", "L", "G", "UV", "H"]) == \
        ["L", "R", "G", "B", "H", "Ha", "SII", "O", "UV"]
    assert [band(f) for f in ("Lum", "OIII", "?")] == ["Broadband", "Narrowband", "Other"]
    assert canonical("Ha") == "H" and canonical("oiii") == "O" and canonical("X") is None


def test_preview_sheet_lays_out_sections(tmp_path):
    files = []
    for i, colour in enumerate(("red", "green", "blue")):
        f = tmp_path / f"{i}.jpg"
        Image.new("RGB", (300, 200), colour).save(f)
        files.append(f)
    jpg = preview_sheet([("Broadband", [(files[0], "R"), (files[1], "G")]), ("Narrowband", [(files[2], "H")])],
                        title="T", tile=100)
    assert jpg[:2] == bytes([0xFF, 0xD8])
    im = Image.open(__import__("io").BytesIO(jpg))
    assert im.width == 16 + 2 * (100 + 16)   # two columns: the most any section has


def test_integration_label():
    from skystack.target_summary import hours_minutes, integration_label
    assert hours_minutes(9.5) == "09h30m" and hours_minutes(0.25) == "00h15m" and hours_minutes(12.999) == "13h00m"
    assert integration_label("H", 54, 600.0, 9.0) == "H · 54 × 600 s · 09h00m"
    assert integration_label("O", 0, 300.0, None) == "O · 300 s"
