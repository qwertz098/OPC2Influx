"""The Y axis end fields hide via the hidden attribute; their CSS must not override it."""
from pathlib import Path


def test_hidden_y_axis_fields_are_not_displayed():
    css = Path("static/css/app.css").read_text(encoding="utf-8")
    assert ".y-axis-ctl[hidden] { display: none; }" in css
