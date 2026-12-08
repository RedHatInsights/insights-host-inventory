import csv
import io
import json


def _tags_to_string(tags_arr):
    tags_str = ""
    for tag in tags_arr:
        tags_str += f"{tag['namespace']}/{tag['key']}:{tag['value']};"

    tags_str = tags_str[:-1]
    return f"{tags_str}"


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def neutralize_formula(value):
    """Prefix a leading spreadsheet formula marker with ``'`` so Excel/Sheets treat it as text.

    Only strings are affected; use for untrusted values (e.g. host tags) written to CSV.
    """
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return f"'{value}"
    return value


def _csv_cell(value):
    if isinstance(value, dict):
        return json.dumps(value)
    return value


def export_csv_header(fieldnames):
    output = io.StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_NONNUMERIC)
    writer.writerow(fieldnames)
    return output.getvalue()


def export_host_to_csv_row(host, fieldnames):
    output = io.StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_NONNUMERIC)
    row = {**host, "tags": _tags_to_string(host.get("tags") or [])}
    writer.writerow([_csv_cell(row.get(field, "")) for field in fieldnames])
    return output.getvalue()
