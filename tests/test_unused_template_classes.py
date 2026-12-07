"""#412 item 17: class names that had no CSS and no script were removed from the templates.

A class on an element is a promise of a style or a hook; one with neither is noise. Keep these out."""
import re
import re
from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"

REMOVED = ("act-by", "bell-dismiss-form", "bin-icon", "msp-offer", "job-action", "tp-card-error", "tp-compose-email",
           "tp-delivery-text", "tp-status-buttons", "tp-fsize", "tp-declined", "up-close", "nr-field", "admin-group")


def test_the_unstyled_class_names_are_gone_from_the_templates():
    source = "\n".join(path.read_text(encoding="utf-8") for path in TEMPLATES.rglob("*.html"))
    assert [name for name in REMOVED if re.search(rf'class="[^"]*(?<![\w-]){name}(?![\w-])', source)] == []
