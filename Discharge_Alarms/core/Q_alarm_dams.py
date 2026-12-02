"""
StAGE Dam Discharge Report Script
==================================
Queries AQUARIUS for instantaneous discharge at monitored dam gages and sends
a daily email report. Unlike the stream-gage alarm script, EVERY site with
Publish = True is reported, whether or not an alarm condition exists:

  - Current discharge (cfs)
  - 24-hour change in discharge (cfs, signed)

Any site whose current discharge is outside its configured limits is
highlighted in red in the email so it stands out:

  - Current discharge below LowAlarm   -> flagged LOW
  - Current discharge above HighAlarm  -> flagged HIGH
  - No data reported (null timestamp/value, or negative) -> flagged NO DATA

A discharge of exactly 0 is treated as a valid reading (some sites are
normally dry). It is only flagged LOW if that site's LowAlarm is set to 0.
Leave LowAlarm blank to skip the low check for a site entirely.

Inputs
------
creds.txt: Aquarius login credentials
    AQUARIUS_USER=''
    AQUARIUS_PASSWORD=''

Dam list workbook (DAM_LIST) with columns:
    index     - AQUARIUS TimeSeriesUniqueId
    SiteName  - Human-readable station name
    LowAlarm  - Low-flow threshold (cfs)
    HighAlarm - High-flow threshold (cfs)
    DeltaAlarm- (unused for flagging; kept so the sheet format matches the
                 stream-gage list)
    Publish   - Boolean; True = include in the report

Outputs
-------
Dam_Discharge.csv - Full snapshot of all published sites, with Status and
                    Delta_Day columns. Attached to the email.

Notes
-----
- Timestamps are pulled from the AQUARIUS Publish API at 15-minute intervals;
  indices -1, -4, and -96 correspond to ~current, ~1-hour ago, ~24-hours ago.
- Timestamps are adjusted from UTC to Mountain Time (MST: UTC-7, MDT: UTC-6).
- A site that cannot be fetched from AQUARIUS is still listed in the report
  (as NO DATA) and is also mentioned in the warning email to the failure
  recipients.
"""

import datetime as dt
import html as html_lib
import shutil
import smtplib
import traceback
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Optional

import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from tqdm import tqdm
from urllib3.util.retry import Retry

# =============================================================================
# CONFIG
# =============================================================================
SERVER_NAME = 'dnrc-mt-prod.aquaticinformatics.net'

CRED_FILE = Path(r'\\entbackenc.mt.gov\DNRC_AquariusArchive\AQMetadata\Aquarius_Alarms\creds.txt')

DIRECTORY   = Path(r'\\entbackenc.mt.gov\DNRC_AquariusArchive\AQMetadata\Aquarius_Alarms\Discharge_Alarms')
SITE_LIST   = DIRECTORY / 'Qlist_SWP.xlsx'
SITE_SHEET  = 'q_list'
OUTPUT_ALL  = DIRECTORY / 'outputs' / 'Dam_Discharge.csv'

SMTP_HOST   = 'mail.mt.gov'
SMTP_PORT   = 25
EMAIL_FROM = 'StAGE_Alarm@dnrc.mt.gov'
FAILURE_EMAIL_FROM = 'StAGE_Alarm_Failure@dnrc.mt.gov'

RECIPIENTS  = [
    'David.Saba@mt.gov',
    'Peri.Turk@mt.gov'
]

FAILURE_RECIPIENTS = ['David.Saba@mt.gov']
# RECIPIENTS = ['David.Saba@mt.gov']


LOOKBACK_MINUTES = 1680
REQUEST_TIMEOUT  = 60

IDX_NOW  = -1
IDX_1HR  = -4
IDX_DAY  = -96

REQUIRED_COLS = ['SiteName', 'LowAlarm', 'HighAlarm', 'DeltaAlarm', 'Publish']

# Status values written to the CSV / used for highlighting
STATUS_OK     = 'OK'
STATUS_LOW    = 'LowAlarm'
STATUS_HIGH   = 'HighAlarm'
STATUS_NODATA = 'NoData'
STATUS_LABELS = {STATUS_LOW: 'LOW', STATUS_HIGH: 'HIGH', STATUS_NODATA: 'NO DATA'}

# HTML layout
HTML_MAX_WIDTH    = 640   # px; the table is 100% wide up to this
HTML_ID_COL_PX    = 80    # ID column width
HTML_VALUE_COL_PX = 100   # discharge column width
HTML_DELTA_COL_PX = 96    # 24-hr change column width; Site Name gets the rest

HEADER_COLOR = '#175cd3'
BAND_COLOR   = '#eff4fb'   # light zebra banding for normal rows
ALARM_BG     = '#fecdca'   # red highlight background for out-of-range rows
ALARM_TEXT   = '#b42318'   # red highlight text

_CELL = ('padding:6px 8px;border-bottom:1px solid #e4e7ec;font-size:14px;'
         'font-family:Arial,Helvetica,sans-serif;vertical-align:top;')
_NAME_CELL = _CELL + 'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;'


# =============================================================================
# SITE LIST
# =============================================================================
def get_site_list_copy(source: Path, cache_dir: Path) -> tuple[Path, Optional[str]]:
    """
    Copy the site list into cache_dir and return the path to read from.

    If the copy fails (e.g. the workbook is open and locked), fall back to
    the copy from the last successful run. Raises only if no cached copy
    exists.

    Returns:
        (path to read, warning message or None)
    """
    if not source.exists():
        raise FileNotFoundError(f'Site list not found: {source}')

    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / source.name

    try:
        shutil.copy2(source, cached)
        return cached, None
    except (PermissionError, OSError) as exc:
        if cached.exists():
            age_hours = (dt.datetime.now().timestamp() - cached.stat().st_mtime) / 3600
            warning = (
                f'Could not copy {source.name} ({exc}); using cached copy '
                f'last updated {age_hours:.1f} hours ago. The file may be open in Excel.'
            )
            print(f'  [WARN] {warning}')
            return cached, warning
        raise PermissionError(
            f'Could not copy {source.name} and no cached copy exists: {exc}'
        ) from exc


def load_site_list(path: Path, sheet: str) -> tuple[pd.DataFrame, list[str]]:
    """
    Read the dam site list from Excel.

    Structural problems (missing file or columns) raise an error. Row-level
    problems (blank/non-numeric thresholds, duplicate IDs) do not stop the
    run; they are returned as warnings and the bad check is skipped.

    Returns:
        (site DataFrame indexed by UniqueId, list of warning messages)
    """
    warnings: list[str] = []

    read_path, copy_warning = get_site_list_copy(path, path.parent / "cache")
    if copy_warning:
        warnings.append(copy_warning)

    df = pd.read_excel(read_path, sheet_name=sheet, index_col=0, engine="openpyxl")
    df = df.dropna(how="all")
    df.index = df.index.astype(str).str.strip()

    missing = [c for c in REQUIRED_COLS if c not in df.columns]
    if missing:
        raise ValueError(f"Site list is missing columns: {missing}")

    df['Publish'] = df['Publish'].fillna(False).astype(bool)

    dupes = df.index[df.index.duplicated()]
    if len(dupes):
        warnings.append(f'Duplicate UniqueIds (first row kept): {sorted(set(dupes))}')
        df = df[~df.index.duplicated(keep='first')]

    # DeltaAlarm is not used for flagging in this report, so it is not checked.
    for col in ["LowAlarm", "HighAlarm"]:
        raw = df[col]
        df[col] = pd.to_numeric(raw, errors="coerce")
        # A blank threshold is intentional (e.g. normally dry sites): that
        # check is simply skipped. Only warn when something non-numeric was typed.
        bad = df[df["Publish"] & df[col].isna() & raw.notna()]
        for uid, row in bad.iterrows():
            warnings.append(
                f"{row['SiteName']} ({uid}): {col} is not a number "
                f"({raw[uid]!r}); {col} check skipped"
            )
    df['DeltaAlarm'] = pd.to_numeric(df['DeltaAlarm'], errors='coerce')

    return df, warnings


# =============================================================================
# AQUARIUS ACCESS
# =============================================================================
def load_credentials(path: Path) -> dict:
    """Read key=value lines from a text file; skip blanks and # comments."""
    if not path.exists():
        raise FileNotFoundError(f'Credentials file not found: {path}')
    creds = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        creds[key.strip()] = value.strip()
    return creds


def build_session() -> requests.Session:
    """HTTP session with automatic retry on transient server errors."""
    creds = load_credentials(CRED_FILE)

    retry = Retry(
        total=5,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=['GET'],
    )
    session = requests.Session()
    session.mount('http://', HTTPAdapter(max_retries=retry))
    session.mount('https://', HTTPAdapter(max_retries=retry))
    session.auth = (creds['AQUARIUS_USER'], creds['AQUARIUS_PASSWORD'])
    return session


def format_timestamp(ts: str) -> str:
    """
    Convert an AQUARIUS ISO-8601 timestamp string to 'Mon-DD HH:MM' in
    Mountain Time. Returns 'null' if the input is 'null'.
    """
    if ts == 'null':
        return 'null'
    try:
        fmt = dt.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%f0%z")
        return (fmt - dt.timedelta(hours=6)).strftime("%b-%d %H:%M")
    except ValueError:
        ts_fixed = ts[:12] + '3' + ts[13:]
        fmt = dt.datetime.strptime(ts_fixed, "%Y-%m-%dT%H:%M:%S.%f0%z")
        return (fmt - dt.timedelta(hours=5)).strftime("%b-%d %H:%M")


def safe_value(points: list, idx: int):
    """Return discharge value (float) at list index, or 'null' on IndexError."""
    try:
        return float(points[idx]['Value']['Numeric'])
    except (IndexError, KeyError, TypeError, ValueError):
        return 'null'


def safe_timestamp(points: list, idx: int) -> str:
    """Return formatted timestamp at list index, or 'null' on IndexError."""
    try:
        return format_timestamp(points[idx]['Timestamp'])
    except (IndexError, KeyError):
        return 'null'


def delta_24hr(now, day_ago) -> Optional[int]:
    """Return the 24-hour discharge change (rounded to 0.1 cfs), or None if
    either value is missing."""
    if now == 'null' or day_ago == 'null':
        return None
    return round(float(now) - float(day_ago), 1) + 0.0   # + 0.0 turns -0.0 into 0.0


def fetch_site_data(session: requests.Session, ts_uid: str, site_meta: pd.Series,
                    query_from: str, query_to: str) -> dict:
    """
    Query AQUARIUS for corrected discharge data at a single time series and
    return a dictionary of current, 1-hour, and 24-hour values.
    """
    resp = session.get(
        url=f'http://{SERVER_NAME}/AQUARIUS/Publish/v2/GetTimeSeriesCorrectedData',
        params={'TimeSeriesUniqueId': ts_uid, 'QueryFrom': query_from, 'QueryTo': query_to},
        timeout=REQUEST_TIMEOUT,
    )
    resp.raise_for_status()
    payload = resp.json()
    points = payload.get('Points', [])

    return {
        'UniqueId':            payload['UniqueId'],
        'LocationIdentifier':  payload['LocationIdentifier'],
        'SiteName':            site_meta['SiteName'],
        'Parameter':           payload['Parameter'],
        'Unit':                payload['Unit'],
        'Timestamp':           safe_timestamp(points, IDX_NOW),
        'Value':               safe_value(points, IDX_NOW),
        'Timestamp_1hr':       safe_timestamp(points, IDX_1HR),
        'Value_1hr':           safe_value(points, IDX_1HR),
        'Timestamp_day':       safe_timestamp(points, IDX_DAY),
        'Value_day':           safe_value(points, IDX_DAY),
        'Delta_Day':           None,
        'Status':              '',
        'LowAlarm':            site_meta['LowAlarm'],
        'HighAlarm':           site_meta['HighAlarm'],
        'DeltaAlarm':          site_meta['DeltaAlarm'],
        'Publish':             site_meta['Publish'],
    }


def failed_record(ts_uid: str, site_meta: pd.Series) -> dict:
    """Placeholder record for a site whose AQUARIUS query failed, so it still
    appears in the report (as NO DATA) instead of silently disappearing."""
    return {
        'UniqueId':            ts_uid,
        'LocationIdentifier':  ts_uid[:8],
        'SiteName':            site_meta['SiteName'],
        'Parameter':           'Discharge',
        'Unit':                'cfs',
        'Timestamp':           'null',
        'Value':               'null',
        'Timestamp_1hr':       'null',
        'Value_1hr':           'null',
        'Timestamp_day':       'null',
        'Value_day':           'null',
        'Delta_Day':           None,
        'Status':              '',
        'LowAlarm':            site_meta['LowAlarm'],
        'HighAlarm':           site_meta['HighAlarm'],
        'DeltaAlarm':          site_meta['DeltaAlarm'],
        'Publish':             site_meta['Publish'],
    }


# =============================================================================
# STATUS EVALUATION
# =============================================================================
def evaluate_status(row: pd.Series) -> str:
    """Classify a site as NoData, LowAlarm, HighAlarm, or OK.

    Zero is a valid reading (some sites are normally dry). It is only flagged
    (as LOW) when the site's LowAlarm is explicitly set to 0. Negative values
    are treated as bad data.
    """
    value = row['Value']
    low = row['LowAlarm']

    if row['Timestamp'] == 'null' or value == 'null':
        return STATUS_NODATA
    if value < 0:
        return STATUS_NODATA

    if pd.notna(low) and (value < low or (value == 0 and low == 0)):
        return STATUS_LOW
    if pd.notna(row['HighAlarm']) and value > row['HighAlarm']:
        return STATUS_HIGH
    return STATUS_OK



# =============================================================================
# EMAIL FORMATTING
# =============================================================================
def format_discharge(value) -> str:
    """'1,250.3 cfs' or 'no data' (nearest 0.1 cfs)."""
    if value == 'null' or value is None:
        return 'no data'
    return f'{float(value):,.1f} cfs'


def format_delta(delta) -> str:
    """'+520.4 cfs', '-35.0 cfs', or 'n/a' (nearest 0.1 cfs)."""
    if delta is None or pd.isna(delta):
        return 'n/a'
    return f'{float(delta) + 0.0:+,.1f} cfs'


def format_report_lines(report: list) -> str:
    """Plain-text version of the report (also the fallback for text-only clients)."""
    if not report:
        return '  None'
    lines = []
    for e in report:
        flag = f'  <-- {STATUS_LABELS[e["status"]]}' if e['status'] != STATUS_OK else ''
        lines.append(
            f'  {"**" if flag else "  "} {e["location_id"]}  {e["site_name"]}  '
            f'{format_discharge(e["value"])}  (24-hr: {format_delta(e["delta"])}){flag}'
        )
    return '\n'.join(lines)


def build_report_table(report: list) -> str:
    """
    One table with every published site: ID | Site Name | Discharge | 24-hr Change.

    Normal rows alternate between a light tint and white. Any row that is
    outside its limits (LOW / HIGH / NO DATA) is shown in red, bold, with the
    reason written under the discharge value.
    """
    if not report:
        return ('<p style="margin:12px 0;font-family:Arial,Helvetica,sans-serif;'
                'font-size:14px;color:#667085;">No sites are set to Publish.</p>')

    th = (
        f"padding:6px 8px;background:{HEADER_COLOR};color:#ffffff;font-size:13px;"
        "border-bottom:1px solid #e4e7ec;font-family:Arial,Helvetica,sans-serif;"
        "text-align:left;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;"
    )
    rows = [
        '<tr>'
        f'<th bgcolor="{HEADER_COLOR}" style="{th}width:{HTML_ID_COL_PX}px;">ID</th>'
        f'<th bgcolor="{HEADER_COLOR}" style="{th}">Site Name</th>'
        f'<th bgcolor="{HEADER_COLOR}" style="{th}width:{HTML_VALUE_COL_PX}px;text-align:right;">Discharge</th>'
        f'<th bgcolor="{HEADER_COLOR}" style="{th}width:{HTML_DELTA_COL_PX}px;text-align:right;">24-hr Change</th>'
        '</tr>'
    ]

    normal_idx = 0
    for e in report:
        loc = html_lib.escape(str(e['location_id']))
        name = html_lib.escape(str(e['site_name']))
        value = format_discharge(e['value'])
        delta = format_delta(e['delta'])
        is_alarm = e['status'] != STATUS_OK

        if is_alarm:
            bg_attr = f' bgcolor="{ALARM_BG}"'
            bg_css = f'background-color:{ALARM_BG};color:{ALARM_TEXT};font-weight:bold;'
            tag = (f'<br><span style="font-size:11px;letter-spacing:0.5px;">'
                   f'{STATUS_LABELS[e["status"]]}</span>')
        else:
            banded = normal_idx % 2 == 0
            bg_attr = f' bgcolor="{BAND_COLOR}"' if banded else ''
            bg_css = f'background-color:{BAND_COLOR};' if banded else ''
            tag = ''
            normal_idx += 1

        rows.append(
            '<tr>'
            f'<td{bg_attr} style="{_CELL}{bg_css}white-space:nowrap;">{loc}</td>'
            f'<td{bg_attr} style="{_NAME_CELL}{bg_css}" title="{name}">{name}</td>'
            f'<td{bg_attr} style="{_CELL}{bg_css}text-align:right;white-space:nowrap;">{value}{tag}</td>'
            f'<td{bg_attr} style="{_CELL}{bg_css}text-align:right;white-space:nowrap;">{delta}</td>'
            '</tr>'
        )

    return (
        f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
        f'width="100%" style="table-layout:fixed;width:100%;max-width:{HTML_MAX_WIDTH}px;'
        f'border-collapse:collapse;">' + ''.join(rows) + '</table>'
    )


def build_html_body(date_label: str, report: list) -> str:
    """Full HTML email body."""
    n_alarm = sum(1 for e in report if e['status'] != STATUS_OK)
    if n_alarm:
        summary = (f'<p style="margin:6px 0 10px 0;font-family:Arial,Helvetica,sans-serif;'
                   f'font-size:14px;font-weight:bold;color:{ALARM_TEXT};">'
                   f'{n_alarm} of {len(report)} site(s) outside limits (highlighted in red).</p>')
    else:
        summary = ('<p style="margin:6px 0 10px 0;font-family:Arial,Helvetica,sans-serif;'
                   f'font-size:14px;color:#667085;">All {len(report)} site(s) within limits.</p>')

    return (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '</head><body style="margin:0;padding:12px;">'
        f'<div style="max-width:{HTML_MAX_WIDTH}px;">'
        '<p style="margin:0 0 4px 0;font-family:Arial,Helvetica,sans-serif;'
        f'font-size:20px;font-weight:bold;">Dam Discharge Report &mdash; {html_lib.escape(date_label)}</p>'
        + summary
        + build_report_table(report)
        + '<p style="margin:18px 0 0 0;font-family:Arial,Helvetica,sans-serif;'
        'font-size:13px;color:#667085;">See attached CSV for full details.</p>'
        '</div></body></html>'
    )


def send_email(subject, body, recipients, from_addr,
               attachment_path=None, html_body=None):
    """Send an email via SMTP; optional HTML alternative and attachment."""
    msg = MIMEMultipart('mixed')
    msg['Subject'] = subject
    msg['From'] = from_addr
    msg['To'] = ', '.join(recipients)

    alt = MIMEMultipart('alternative')
    alt.attach(MIMEText(body, 'plain'))
    if html_body:
        alt.attach(MIMEText(html_body, 'html'))   # last part is preferred by clients
    msg.attach(alt)

    if attachment_path and attachment_path.exists():
        attachment = MIMEBase('application', 'octet-stream')
        attachment.set_payload(attachment_path.read_bytes())
        encoders.encode_base64(attachment)
        attachment.add_header('Content-Disposition', 'attachment',
                              filename=attachment_path.name)
        msg.attach(attachment)

    with smtplib.SMTP(SMTP_HOST, SMTP_PORT) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.send_message(msg)


def send_failure_email() -> None:
    """Send a failure notification email with the full traceback."""
    timestamp = dt.datetime.now().strftime('%b %d, %Y %H:%M')
    error_text = traceback.format_exc()

    subject = f'StAGE Dam Discharge Report FAILED — {timestamp}'
    body = (
        'The StAGE Dam Discharge Report script failed to execute.\n\n'
        f'Time: {timestamp}\n'
        f'Server: {SERVER_NAME}\n'
        f'Site list: {SITE_LIST}\n\n'
        'Traceback:\n'
        f'{"=" * 80}\n'
        f'{error_text}'
    )

    send_email(subject=subject, body=body, recipients=FAILURE_RECIPIENTS,
               from_addr=FAILURE_EMAIL_FROM)


# =============================================================================
# MAIN
# =============================================================================
def main():
    utc_now = dt.datetime.utcnow()
    query_to = utc_now.strftime('%Y-%m-%dT%H:%M:%SZ')
    query_from = (utc_now - dt.timedelta(minutes=LOOKBACK_MINUTES)).strftime('%Y-%m-%dT%H:%M:%SZ')
    date_label = dt.datetime.now().strftime('%b %d, %Y')

    sl_df, list_warnings = load_site_list(SITE_LIST, SITE_SHEET)
    sl_df = sl_df[sl_df["Publish"]]
    session = build_session()

    print('Acquiring discharge data...')
    records = []
    for ts_uid in tqdm(sl_df.index, desc="Sites", unit="site"):
        ts_uid = str(ts_uid).strip()
        meta = sl_df.loc[ts_uid]
        try:
            records.append(fetch_site_data(session, ts_uid, meta, query_from, query_to))
        except Exception as exc:
            tqdm.write(f"  [FAIL] {ts_uid}: {exc}")
            list_warnings.append(f'{meta["SiteName"]} ({ts_uid}): AQUARIUS query failed ({exc}); '
                                 f'reported as NO DATA')
            records.append(failed_record(ts_uid, meta))

    today_df = pd.DataFrame(records)

    # Evaluate every published site; nothing is filtered out by alarm state.
    report = []
    for i, row in today_df.iterrows():
        delta = delta_24hr(row['Value'], row['Value_day'])
        status = evaluate_status(row)
        today_df.at[i, 'Delta_Day'] = delta
        today_df.at[i, 'Status'] = status
        report.append({
            'location_id': row['LocationIdentifier'],
            'site_name':   row['SiteName'],
            'value':       row['Value'],
            'delta':       delta,
            'status':      status,
        })

    OUTPUT_ALL.parent.mkdir(parents=True, exist_ok=True)
    today_df.to_csv(OUTPUT_ALL, index=False)

    n_low    = sum(e['status'] == STATUS_LOW for e in report)
    n_high   = sum(e['status'] == STATUS_HIGH for e in report)
    n_nodata = sum(e['status'] == STATUS_NODATA for e in report)
    n_alarm  = n_low + n_high + n_nodata
    print(f'  {len(report)} site(s) reported')
    print(f'  {n_high} high, {n_low} low, {n_nodata} missing data')

    body_text = (
        f"Dam Discharge Report — {date_label}\n"
        f'{"=" * 50}\n'
        f"{n_alarm} of {len(report)} site(s) outside limits (marked **)\n\n"
        f"{format_report_lines(report)}\n\n"
        "See attached CSV for full details.\n"
    )
    html_text = build_html_body(date_label, report)

    subject = f'StAGE Dam Discharge Report — {date_label}'
    if n_alarm:
        subject += f' ({n_alarm} outside limits)'

    send_email(
        subject=subject,
        body=body_text,
        recipients=RECIPIENTS,
        from_addr=EMAIL_FROM,
        attachment_path=OUTPUT_ALL,
        html_body=html_text,
    )

    if list_warnings:
        print(f'  {len(list_warnings)} warning(s)')
        send_email(
            subject=f'StAGE Dam Discharge Report warnings — {date_label}',
            body=(
                'The report ran, but these items need attention:\n\n'
                + '\n'.join(f'  - {w}' for w in list_warnings)
            ),
            recipients=FAILURE_RECIPIENTS,
            from_addr=FAILURE_EMAIL_FROM,
        )

    print('Email sent.')


if __name__ == '__main__':
    try:
        main()
    except Exception:
        try:
            send_failure_email()
        except Exception:
            pass
        raise
